"""Explicit opt-in, restricted text from a user-connected local Weport service."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import httpx

from pkas.weport_inbox import IDENTIFIER, _checked_path, _local_absolute

TRANSPORT = "loopback-text-v1"
BASE = "http://127.0.0.1:5031/api"
PAGE = 250
OVERLAP_SECONDS = 300


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("Weport local input check failed")


def _check_process(state: dict) -> None:
    """Check the sole listener, installation, version pin and profile before any reads."""
    exe = _local_absolute(state["application"])
    profile = _local_absolute(state["profile"])
    _checked_path(exe)
    _checked_path(profile, directory=True)
    _require(exe.name.lower() == "weport.exe")
    command = r"""
    $ErrorActionPreference='Stop'
    $ports=@(Get-NetTCPConnection -State Listen -LocalPort 5031)
    if($ports.Count -ne 1 -or $ports[0].LocalAddress -ne '127.0.0.1'){exit 1}
    $p=Get-CimInstance Win32_Process -Filter ('ProcessId='+$ports[0].OwningProcess)
    if($p.ExecutablePath -ne $env:PKAS_WP_APP){exit 2}
    $arg='--user-data-dir='+$env:PKAS_WP_DIR
    if($p.CommandLine.Replace('"','') -notmatch ('(?:^|\s)'+[regex]::Escape($arg)+'(?:\s|$)')){
      exit 3
    }
    """
    shell = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command", command],
        env={**os.environ, "PKAS_WP_APP": str(exe), "PKAS_WP_DIR": str(profile)},
        capture_output=True,
        timeout=20,
        check=True,
    )
    for path, key in [(exe, "exe_sha256"), (exe.parent / "resources/app.asar", "asar_sha256")]:
        _checked_path(path)
        with path.open("rb") as stream:
            _require(hashlib.file_digest(stream, "sha256").hexdigest() == state[key])


def _page(http, sid, offset, limit):
    with http.stream(
        "GET", BASE + "/messages", params={"session": sid, "offset": offset, "limit": limit}
    ) as response:
        _require(response.status_code == 200)
        buf = bytearray()
        for block in response.iter_bytes():
            _require(len(buf) + len(block) <= 16 * 1024 * 1024)
            buf.extend(block)
    data = json.loads(buf)
    _require(data.get("success") is True and not data.get("error"))
    rows = data["messages"]
    _require(isinstance(rows, list) and len(rows) <= limit)
    _require(type(data.get("hasMore")) is bool)
    if not data["hasMore"]:
        return rows, None
    nxt = data.get("nextOffset")
    _require(type(nxt) is int and nxt > offset)
    return rows, nxt


def _owner(http, account):
    rows, _ = _page(http, "filehelper", 0, 1)
    _require(
        len(rows) == 1 and rows[0].get("senderUsername") == account and rows[0].get("isSend") == 1
    )


def _text(row, sid, account):
    _require(type(row.get("localType")) is int)
    if row["localType"] != 1:
        return None
    sender = row.get("senderUsername")
    outgoing = row.get("isSend")
    _require(type(outgoing) is int and outgoing in (0, 1))
    if outgoing:
        _require(not sender or sender == account)
        sender = account
    _require(isinstance(sender, str) and bool(IDENTIFIER.fullmatch(sender)))
    _require(sid != "filehelper" or outgoing == 1)
    text = row.get("parsedContent") or row.get("content")
    _require(isinstance(text, str) and bool(text.strip()))
    identity = dict(
        sender=sender, timestamp=row["createTime"], type="文本消息", content=text.strip()
    )
    # The old workbook importer uses this exact canonical key, including the localized type.
    key = json.dumps(
        {"session_id": sid, **identity}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return {**identity, "dedupKey": key, "isSend": bool(outgoing)}


def _read_window(http, sid, account, lower, upper):
    """Newest pages first; verify the head again if offsets could have shifted."""
    offset = 0
    messages = {}
    prior = None
    head = None
    # Never pull a large historical page just to see if a session has activity.
    first_limit = 1
    for _ in range(500):
        rows, nxt = _page(http, sid, offset, first_limit if not offset else PAGE)
        if not offset:
            # No previews, contact lookup or media calls. Keep the head in memory only.
            head = rows
        stamps = []
        for row in rows:
            stamp = row.get("createTime")
            _require(type(stamp) is int and stamp > 0 and row.get("sessionId", sid) == sid)
            stamps.append(stamp)
            if lower <= stamp <= upper:
                msg = _text(row, sid, account)
                if msg:
                    messages[msg["dedupKey"]] = msg
        if stamps:
            _require(prior is None or max(stamps) <= prior)
            prior = min(stamps)
        if nxt is None or (prior is not None and prior < lower):
            if offset:
                latest, _ = _page(http, sid, 0, first_limit)

                def keys(page):
                    return [
                        (r.get("messageKey"), r.get("createTime"), r.get("localType")) for r in page
                    ]

                _require(keys(latest) == keys(head))
            return sorted(messages.values(), key=lambda x: x["timestamp"])
        offset = nxt
    raise ValueError("Unfinished Weport session")


def _store(system, sid, account, batch, progress):
    repo = system.weflow.customers
    with repo.database.connect() as db:
        info = db.execute(
            "SELECT id,name,conversation_type FROM customer_conversations "
            "WHERE platform='wechat' AND platform_id=?",
            (sid,),
        ).fetchone()
        _require(info is not None or sid == "filehelper")
        seen = set()
        if info:
            seen = {
                r[0]
                for r in db.execute(
                    "SELECT source_hash FROM customer_messages "
                    "WHERE conversation_id=? AND sent_at BETWEEN ? AND ?",
                    (info["id"], batch[0]["timestamp"], batch[-1]["timestamp"]),
                )
            }
    fresh = [m for m in batch if hashlib.sha256(m["dedupKey"].encode()).hexdigest() not in seen]
    progress["duplicate_messages"] += len(batch) - len(fresh)
    if not fresh:
        return
    connector = repo.upsert_connector(
        connector_type="weport-local-text",
        name="Weport 本机文字",
        base_url=BASE,
        status="ready",
        config={"transport": TRANSPORT},
    )
    for start in range(0, len(fresh), 500):
        payload = {
            "chatlab": {"generator": "PKAS Weport local text", "version": "1"},
            "meta": {
                "sessionId": sid,
                "name": info["name"] if info else "文件传输助手",
                "platform": "wechat",
                "type": info["conversation_type"] if info else "private",
                "ownerId": account,
            },
            "members": [],
            "messages": fresh[start : start + 500],
        }
        snapshot = system.weflow._store_json_snapshot(
            payload,
            source_uri=BASE + "/messages",
            metadata={"session_id": sid, "source_format": TRANSPORT},
        )
        res = repo.ingest_chatlab_page(
            payload=payload,
            session_id=sid,
            connector_id=connector,
            snapshot=snapshot,
            privacy="restricted",
        )
        progress["imported_messages"] += res["imported"]
        progress["duplicate_messages"] += res["duplicates"]


def sync_text(system, state, progress, *, now_ms, min_free_bytes, save):
    """The existing worker owns the lock and only marks the day complete on full success."""
    progress.update(
        provider="weport",
        error_code="weport_local_scope",
        failed_sessions=0,
        imported_messages=0,
        duplicate_messages=0,
        candidate_sessions=0,
    )
    sessions = state["session_ids"]
    account = state["account_id"]
    since = state["since_s"]
    cursor = state["checked_s"]
    _require(state["privacy"] == "restricted" and state["transport"] == TRANSPORT)
    _require(isinstance(account, str) and bool(IDENTIFIER.fullmatch(account)))
    _require(
        isinstance(sessions, list)
        and 0 < len(sessions) <= 1000
        and all(isinstance(s, str) and IDENTIFIER.fullmatch(s) for s in sessions)
        and len(set(sessions)) == len(sessions)
    )
    upper = now_ms // 1000
    _require(type(since) is int and 0 < since <= upper and isinstance(cursor, dict))
    _require(
        all(s in sessions and type(v) is int and since <= v <= upper for s, v in cursor.items())
    )
    _require(type(state["authorized_at_ms"]) is int and 0 < state["authorized_at_ms"] <= now_ms)
    with system.weflow.customers.database.connect() as db:
        allowed = {
            r[0]
            for r in db.execute(
                "SELECT platform_id FROM customer_conversations WHERE platform='wechat' "
                "AND conversation_type IN ('private','group')"
            )
        }
        _require(set(sessions) <= (allowed | {"filehelper"}))
        _require(
            not db.execute(
                "SELECT 1 FROM customer_messages WHERE is_self=1 AND sender_platform_id<>? LIMIT 1",
                (account,),
            ).fetchone()
        )
    progress["error_code"] = "weport_local_unavailable"
    _check_process(state)
    last_save = time.monotonic()
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=20) as http:
        progress["error_code"] = "weport_local_account"
        _owner(http, account)
        for index, sid in enumerate(sessions):
            progress["error_code"] = "low_disk_space"
            _require(shutil.disk_usage(system.settings.data_root).free >= min_free_bytes)
            progress["error_code"] = "weport_local_page"
            start = max(since, cursor.get(sid, since) - OVERLAP_SECONDS)
            batch = _read_window(http, sid, account, start, upper)
            if batch or index % 20 == 19 or index == len(sessions) - 1:
                progress["error_code"] = "weport_local_account"
                _owner(http, account)
            if batch:
                progress["error_code"] = "weport_local_storage"
                _store(system, sid, account, batch, progress)
            cursor[sid] = upper
            progress["candidate_sessions"] += 1
            if time.monotonic() - last_save > 30 and index + 1 < len(sessions):
                progress["error_code"] = "sync_state_failed"
                save(system, state)
                last_save = time.monotonic()
    progress["error_code"] = "weport_local_unavailable"
    _check_process(state)
    state.update(last_run_at_ms=now_ms, last_status="completed")
    progress["error_code"] = "sync_state_failed"
    save(system, state)
    return {k: v for k, v in progress.items() if k != "error_code"} | {
        "status": "completed",
        "last_export_time_ms": now_ms,
        "transport": TRANSPORT,
    }
