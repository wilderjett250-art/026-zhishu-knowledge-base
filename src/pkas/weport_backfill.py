"""One explicitly bounded catch-up; no login, model or remote media requests."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import shutil
import time
from collections import Counter
from datetime import datetime
from types import SimpleNamespace

import httpx

from pkas import weport_local as local
from pkas.config import Settings
from pkas.customer_repository import CustomerRepository
from pkas.db import Database
from pkas.weflow import WeFlowService
from pkas.weflow_daily import MIN_FREE_BYTES_FOR_IMPORT, _load_state, _save_state

SERVICE_IDS = frozenset(
    {
        "newsapp",
        "weixin",
        "notifymessage",
        "qmessage",
        "brandsessionholder",
        "weixinteam",
        "medianote",
        "fmessage",
        "tmessage",
        "weibo",
        "qqmail",
        "weixinreminder",
        "floatbottle",
        "voip",
        "officialaccounts",
        "appbrandcustomerservicemsg",
        "messagehelper",
        "weixinpay",
        "weixinservice",
        "feedsapp",
        "masssendapp",
        "blogapp",
        "helper_entry",
    }
)


def discover(http, state):
    response = http.get(local.BASE + "/sessions")
    response.raise_for_status()
    data = response.json()
    local._require(data.get("success") is True and isinstance(data.get("sessions"), list))
    known = set(state["session_ids"])
    sessions = {}
    for row in data["sessions"]:
        local._require(row.get("selfWxid") == state["account_id"])
        sid = row["username"]
        local._require(isinstance(sid, str) and bool(local.IDENTIFIER.fullmatch(sid)))
        if sid not in known and (sid.startswith("gh_") or sid in SERVICE_IDS):
            continue
        sessions[sid] = str(row.get("displayName") or sid)[:160]
    local._require(bool(sessions) and "filehelper" in sessions)
    for sid in known:
        sessions.setdefault(sid, sid)
    return sessions


def collect(
    system, state, http, lower, upper, *, images, apply, report, selected=None, replies=False
):
    account = state["account_id"]
    local._owner(http, account)
    sessions = discover(http, state)
    local._require(len(sessions) <= 1000)
    known = set(state["session_ids"])
    stats = Counter(
        discovered=len(sessions),
        prior=len(known),
        imported_messages=0,
        duplicate_messages=0,
        failed=0,
        images=0,
        texts=0,
    )
    added = set()
    errors = []
    for sid in sorted(sessions):
        tag = hashlib.sha256(sid.encode()).hexdigest()[:16]
        if selected and tag not in selected:
            continue
        local._require(
            shutil.disk_usage(system.settings.data_root).free > MIN_FREE_BYTES_FOR_IMPORT
        )
        try:
            for attempt in range(3):
                try:
                    batch = local._read_window(
                        http, sid, account, lower, upper, images=images, replies=replies
                    )
                    break
                except (ValueError, httpx.HTTPError):
                    if attempt == 2:
                        raise
                    time.sleep(0.5)
        except (ValueError, KeyError, TypeError, httpx.HTTPError) as exc:
            stats["failed"] += 1
            errors.append({"slot": tag, "error": type(exc).__name__})
            continue
        if batch or stats["checked"] % 25 == 0:
            local._owner(http, account)
        stats["checked"] += 1
        if batch:
            stats["active"] += 1
            pics = sum(m["type"] == "图片消息" for m in batch)
            stats["images"] += pics
            stats["image_identifiers"] += sum("imageMd5" in m for m in batch)
            stats["texts"] += len(batch) - pics
            stats["replies"] += sum(m["type"] == "引用消息" for m in batch)
            if sid not in known:
                added.add(sid)
            if apply:
                local._store(system, sid, account, batch, stats, discovered_name=sessions[sid])
        if stats["checked"] % 100 == 0:
            report(dict(stats))
    local._owner(http, account)
    return dict(stats) | {"new_sessions": len(added), "failures": errors}, added


def run(settings, lower, upper, *, images, apply, report, selected=None, replies=False):
    local._require(0 < lower <= upper <= int(time.time()))
    system = SimpleNamespace(settings=settings)
    state = _load_state(system)
    local._require(
        state
        and state.get("enabled") is True
        and state.get("privacy") == "restricted"
        and state.get("transport") == local.TRANSPORT
        and state.get("provider") == "weport"
    )
    local._require(settings.database_path.is_file())
    local._check_process(state)
    repo = CustomerRepository(Database(settings), initialize=False)
    system.weflow = WeFlowService(settings=settings, customers=repo, ingestion=None)
    with repo.database.connect() as db:
        local._require(
            not db.execute(
                "SELECT 1 FROM customer_messages WHERE is_self=1 AND sender_platform_id<>? LIMIT 1",
                (state["account_id"],),
            ).fetchone()
        )
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=120) as http:
        counts, added = collect(
            system,
            state,
            http,
            lower,
            upper,
            images=images,
            replies=replies,
            apply=apply,
            report=report,
            selected=selected,
        )
    local._check_process(state)
    if apply:
        local._require(_load_state(system) == state)
        state["session_ids"] = sorted(set(state["session_ids"]) | added)
        for sid in added:
            if lower <= state["since_s"] <= upper:
                state["checked_s"][sid] = upper
        if images:
            state["image_records"] = True
        if replies:
            state["text_replies"] = True
        _save_state(system, state)
    return counts


def main():
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--images", action="store_true")
    parser.add_argument("--replies", action="store_true")
    parser.add_argument("--slot", action="append")
    args = parser.parse_args()

    def report(row):
        print(json.dumps(row), flush=True)

    try:
        first, last = (datetime.fromisoformat(s) for s in [args.start, args.end])
        local._require(first.tzinfo is not None and last.tzinfo is not None)
        started = time.monotonic()
        counts = run(
            Settings(_env_file=None),
            int(first.timestamp()),
            int(last.timestamp()),
            images=args.images,
            replies=args.replies,
            apply=args.apply,
            report=report,
            selected=args.slot,
        )
        report(counts | {"applied": args.apply, "duration_s": round(time.monotonic() - started, 1)})
        if counts["failed"]:
            raise SystemExit(2)
    except Exception as exc:
        report({"stopped": type(exc).__name__})
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
