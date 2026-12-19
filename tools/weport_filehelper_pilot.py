"""Verify authorized Weport reads against XLSX or a second read in disposable SQLite."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from pkas.config import Settings
from pkas.customer_repository import CustomerRepository
from pkas.db import Database
from pkas.ingest import IngestionService
from pkas.repository import Repository
from pkas.weflow import WeFlowService
from pkas.weport_inbox import (
    MANIFEST_NAME,
    _check_native_text,
    _checked_path,
    _local_absolute,
    _native_batch,
    _read_receipt,
    validate_scope,
)

ENDPOINT = "http://127.0.0.1:5032/mcp"
SCOPED = {"list_sessions", "get_messages", "search_messages"}
CHAT = "filehelper"
ZONE = timezone(timedelta(hours=8))
PAGE_SIZE = 50
PAGE_CAP = 20


class Stop(Exception):
    """Only internally assigned, non-sensitive stop codes reach the terminal."""


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise Stop(reason)


def check_listener(exe: Path) -> None:
    """Don't send a grant to another program that happens to occupy this port."""
    _checked_path(exe)
    require(exe.name.lower() == "weport.exe", "unexpected_application")
    shell = Path(os.environ["SYSTEMROOT"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    command = """
    $ErrorActionPreference='Stop'
    $ports=@(Get-NetTCPConnection -LocalPort 5032 -State Listen)
    if ($ports.Count -ne 1 -or $ports[0].LocalAddress -ne '127.0.0.1') {exit 1}
    $p=Get-Process -Id $ports[0].OwningProcess
    if ($p.Path -ne $env:PKAS_EXPECTED_APP) {exit 2}
    """
    result = subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command", command],
        env={**os.environ, "PKAS_EXPECTED_APP": str(exe)},
        capture_output=True,
        timeout=12,
        check=False,
    )
    require(result.returncode == 0, "weport_listener_not_verified")


@dataclass(frozen=True)
class Day:
    account: str
    start: int
    end: int

    @classmethod
    def today(cls, account: str, now: int) -> Day:
        day = datetime.fromtimestamp(now, ZONE).replace(hour=0, minute=0, second=0)
        start = int(day.timestamp())
        return cls(account, start, start + 86399)

    def verify(self, value: Any) -> None:
        require(
            value
            == {
                "accountId": self.account,
                "from": self.start * 1000,
                "to": self.end * 1000 + 999,
            },
            "account_or_date_mismatch",
        )


def normalize(row: dict, day: Day, now: int, label: str) -> dict | None:
    stamp = row.get("createTime")
    require(type(stamp) is int and day.start <= stamp <= min(now, day.end), "outside_day")
    require(row.get("sessionId", CHAT) == CHAT, "unexpected_chat")
    require(type(row.get("localType")) is int, "missing_type")
    if row["localType"] != 1:
        return None  # Never fetch, persist or log attachments, images or media metadata.
    require(type(row.get("isSend")) is int and row["isSend"] == 1, "unexpected_direction")
    require(row.get("senderUsername") in (None, "", day.account), "unexpected_sender")
    text = row.get("parsedContent") or row.get("content")
    require(isinstance(text, str) and bool(text.strip()), "missing_text")
    # Same canonical identity as WeFlowService._iter_xlsx_pages. No server IDs in logs.
    identity = dict(sender=day.account, timestamp=stamp, type=label, content=text.strip())
    key = json.dumps(
        dict(session_id=CHAT, **identity), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return dict(**identity, isSend=True, dedupKey=key)


async def call(session, name: str, **args) -> dict:
    result = await session.call_tool(name, args)
    require(not result.is_error and len(result.content) == 1, "tool_failed")
    block = result.content[0]
    require(block.type == "text" and len(block.text) <= 4 * 1024 * 1024, "unexpected_body")
    data = json.loads(block.text)
    require(isinstance(data, dict) and data.get("success") is True, "read_not_confirmed")
    return data


async def read_scoped(session, day: Day, label: str) -> list[dict]:
    info = await session.initialize()
    require(info.server_info.name == "weport-mcp", "wrong_server")
    tools = await session.list_tools()
    require(
        not tools.next_cursor and {t.name for t in tools.tools} == SCOPED,
        "restricted_grant_required",
    )
    catalog = await call(session, "list_sessions")
    day.verify(catalog.get("scope"))
    require([s["username"] for s in catalog["sessions"]] == [CHAT], "filehelper_only")
    offset = 0
    output = {}
    for _ in range(PAGE_CAP):
        page = await call(session, "get_messages", sessionId=CHAT, offset=offset, limit=PAGE_SIZE)
        day.verify(page.get("scope"))
        rows = page.get("messages")
        require(isinstance(rows, list) and len(rows) <= PAGE_SIZE, "bad_page")
        now = int(time.time())
        require(day.start <= now <= day.end, "day_changed")
        for row in rows:
            message = normalize(row, day, now, label)
            if message is not None:
                key = message["dedupKey"]
                require(key not in output, "ambiguous_duplicate_or_page_overlap")
                output[key] = message
        if page.get("hasMore") is False:
            return sorted(output.values(), key=lambda m: (m["timestamp"], m["dedupKey"]))
        nxt = page.get("nextOffset")
        require(
            page.get("hasMore") is True and type(nxt) is int and nxt > offset,
            "unproven_page_boundary",
        )
        offset = nxt
    raise Stop("page_limit")


async def fetch(day: Day, label: str, grant: str) -> list[dict]:
    require(bool(re.fullmatch("[0-9a-f]{64}", grant)), "invalid_client_grant")

    async def verify_status(response):
        require(response.status_code not in (401, 403), "grant_rejected_or_expired")
        require(not response.is_redirect, "redirect_rejected")

    async with (
        asyncio.timeout(45),
        httpx2.AsyncClient(
            headers={"Authorization": "Bearer " + grant},
            timeout=15,
            trust_env=False,
            follow_redirects=False,
            event_hooks={"response": [verify_status]},
        ) as http,
        streamable_http_client(ENDPOINT, http_client=http) as streams,
        ClientSession(*streams, read_timeout_seconds=12) as session,
    ):
        return await read_scoped(session, day, label)


def _registered_scope(state_file: Path):
    state = json.loads(_read_receipt(state_file))
    ledger, root, account, sessions = validate_scope(state)
    require(
        state.get("provider") == "weport"
        and state.get("enabled") is True
        and state.get("privacy") == "restricted"
        and ledger.name == MANIFEST_NAME
        and sessions == [CHAT],
        "reference_not_authorized",
    )
    return state, ledger, root, account


def load_reference(reader, state_file: Path):
    state, ledger, root, account = _registered_scope(state_file)
    now = int(time.time())
    item = _native_batch(
        json.loads(_read_receipt(ledger)),
        root,
        account,
        reader.settings.max_source_bytes,
        now * 1000 + 999,
    )
    require(item.time_ms > state["authorized_at_ms"], "reference_before_authorization")
    _check_native_text(SimpleNamespace(weflow=reader), item)
    layout = reader._inspect_xlsx_layout(item.path)
    messages = [m for page, _ in reader._iter_xlsx_pages(item.path, layout) for m in page]
    labels = {m["type"] for m in messages}
    require(len(labels) == 1 and item.proof is not None, "inconsistent_reference")
    return item, messages, labels.pop()


def compare(reader, item, reference: list[dict], messages: list[dict]) -> dict:
    """Require the reference to reappear, then verify both cross-source and replay counts."""
    expected = {m["dedupKey"] for m in reference}
    require(bool(expected) and len(expected) == len(reference), "ambiguous_reference")
    require(expected <= {m["dedupKey"] for m in messages}, "reference_not_recalled")
    customers = reader.customers
    xlsx_id = customers.upsert_connector(
        connector_type="weport-xlsx-export",
        name="Weport XLSX",
        base_url="offline://weport-export-records",
        status="ready",
        config={},
    )
    initial = reader._import_xlsx_export(
        connector_id=xlsx_id,
        privacy="restricted",
        item={
            "output_path": str(item.path),
            "content_hash": item.proof.sha256,
            "session_id": CHAT,
            "display_name": CHAT,
            "exporter": "weport",
            "conversation_type": "private",
            "export_time": item.time_ms // 1000,
            "message_count": item.message_count,
        },
    )
    require(initial["imported"] == len(expected), "reference_import_mismatch")
    counts = _verify_replay(reader, messages, messages, overlap=len(expected))
    return {"status": "isolated_match", "xlsx": len(expected), **counts}


def _verify_replay(reader, messages: list[dict], replay: list[dict], *, overlap: int) -> dict:
    require(bool(messages), "no_self_text_today")
    require(messages == replay, "read_changed_retry")
    customers = reader.customers
    client_id = customers.upsert_connector(
        connector_type="weport-mcp-pilot",
        name="Weport MCP pilot",
        base_url=ENDPOINT,
        status="ready",
        config={},
    )
    payload = {
        "chatlab": {"generator": "PKAS Weport MCP pilot", "version": "1"},
        "meta": {"name": CHAT, "platform": "wechat", "type": "private", "sessionId": CHAT},
        "members": [],
        "messages": messages,
    }
    snapshot = reader._store_json_snapshot(
        payload,
        source_uri=ENDPOINT,
        metadata={"session_id": CHAT, "source": "get_messages"},
    )
    args = dict(
        payload=payload,
        session_id=CHAT,
        connector_id=client_id,
        snapshot=snapshot,
        privacy="restricted",
    )
    first = customers.ingest_chatlab_page(**args)
    again = customers.ingest_chatlab_page(**{**args, "payload": {**payload, "messages": replay}})
    require(
        first["duplicates"] == overlap
        and first["imported"] + first["duplicates"] == len(messages)
        and again["imported"] == 0
        and again["duplicates"] == len(messages),
        "dedup_mismatch",
    )
    with customers.database.connect() as db:
        total, restricted = db.execute(
            "SELECT COUNT(*), SUM(privacy='restricted') FROM customer_messages"
        ).fetchone()
        require(total == restricted == len(messages), "storage_mismatch")
        indexed = db.execute(
            "SELECT COUNT(DISTINCT f.message_id) FROM customer_messages_fts f "
            "JOIN customer_messages m ON m.id=f.message_id WHERE m.content=f.content"
        ).fetchone()[0]
        require(indexed == total, "index_mismatch")
        require(db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "db_error")
    return {
        "text": len(messages),
        "overlap": first["duplicates"],
        "new": first["imported"],
        "replay_new": again["imported"],
        "restricted": restricted,
    }


def pilot(state: Path, scratch: Path, exe: Path, *, preflight: bool, live: bool = False) -> dict:
    _checked_path(scratch, directory=True)
    check_listener(exe)
    with TemporaryDirectory(prefix="weport-pilot-", dir=scratch) as folder:
        settings = Settings(_env_file=None, data_root=Path(folder))
        customers = CustomerRepository(Database(settings))
        ingestion = IngestionService(settings, Repository(customers.database, initialize=False))
        reader = WeFlowService(settings=settings, customers=customers, ingestion=ingestion)
        now = int(time.time())
        if live:
            # Bind to the previously selected account, never read its historical workbook.
            # Only today's separate grant authorizes the live read.
            _, _, _, account = _registered_scope(state)
            day = Day.today(account, now)
            label = "文本消息"
        else:
            item, reference, label = load_reference(reader, state)
            day = Day.today(item.proof.account, now)
            require(day.start <= item.proof.start <= item.proof.end <= now, "need_today_reference")
        if preflight:
            with httpx2.Client(trust_env=False, follow_redirects=False, timeout=4) as http:
                require(http.get(ENDPOINT).status_code == 401, "unexpected_auth_policy")
            if live:
                return {"status": "authorization_required", "mode": "live", "xlsx_read": False}
            return {"status": "authorization_required", "reference_rows": len(reference)}
        require(sys.stdin.isatty() and sys.stderr.isatty(), "interactive_terminal_required")
        grant = getpass.getpass("Weport 受限客户端令牌（仅本次使用，输入不显示）：").strip()
        check_listener(exe)
        messages = asyncio.run(fetch(day, label, grant))
        if live:
            require(bool(messages), "no_self_text_today")
            check_listener(exe)
            require(Day.today(account, int(time.time())) == day, "day_changed")
            second = asyncio.run(fetch(day, label, grant))
            counts = _verify_replay(reader, messages, second, overlap=0)
            return {"status": "live_replay_verified", "reads": 2, **counts}
        return compare(reader, item, reference, messages)


def stop_code(error: BaseException) -> str:
    if isinstance(error, Stop):
        return str(error)
    if isinstance(error, BaseExceptionGroup):
        return stop_code(error.exceptions[0])
    if isinstance(error, TimeoutError | httpx2.TimeoutException):
        return "timeout"
    return "check_listener_grant_and_reference"


def record_check(scratch: Path, result: dict) -> None:
    """Keep only the result of this manual check, never headers, text or identifiers."""
    _checked_path(scratch, directory=True)
    summary = {
        k: result[k]
        for k in ("status", "reason", "text", "new", "replay_new", "reads", "restricted")
        if k in result
    }
    ts = time.time_ns()
    summary["checked_at"] = datetime.fromtimestamp(ts / 1e9, ZONE).isoformat(timespec="seconds")
    with (scratch / f"live-check-{ts}.json").open("x", encoding="utf-8") as stream:
        json.dump(summary, stream)


def main() -> int:
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=_local_absolute)
    parser.add_argument("--scratch", required=True, type=_local_absolute)
    parser.add_argument("--exe", required=True, type=_local_absolute)
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--live", action="store_true", help="compare two scoped reads, no XLSX")
    parser.add_argument("--receipt", action="store_true", help="save counts to scratch (live only)")
    args = parser.parse_args()
    receipt = vars(args).pop("receipt")
    if receipt and not args.live:
        parser.error("--receipt requires --live")
    try:
        result = pilot(**vars(args))
    except (Exception, KeyboardInterrupt) as error:
        result = {"status": "stopped", "reason": stop_code(error)}
    print(json.dumps(result))
    if receipt and not args.preflight:
        try:
            record_check(args.scratch, result)
        except (OSError, ValueError):
            print("receipt_not_saved")
            return 1
    return int(result["status"] == "stopped")


if __name__ == "__main__":
    sys.exit(main())
