"""Opt-in restricted text and image records from a connected local Weport service."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import httpx

from pkas.customer_repository import wechat_message_key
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
        # Weport can return hasMore=false for a full one-row head even
        # when offset=1 still yields older records. Probe the boundary.
        return rows, offset + limit if len(rows) == limit else None
    nxt = data.get("nextOffset")
    _require(type(nxt) is int and rows and nxt == offset + len(rows))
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
    key = wechat_message_key(sid, identity)
    return {**identity, "dedupKey": key, "isSend": bool(outgoing)}


def _message(row, sid, account, images, replies=False):
    kind = row.get("localType")
    if replies and kind == (57 << 32 | 49):
        # Accept only the rendered reply text, not the embedded quoted message or XML.
        reply = row.get("parsedContent")
        _require(isinstance(reply, str) and bool(reply.strip()))
        _require(not reply.lstrip().startswith(("<msg", "<?xml", "<appmsg")))
        msg = _text({**row, "localType": 1}, sid, account)
        msg["type"] = "引用消息"
        key = json.loads(msg["dedupKey"])
        key["type"] = msg["type"]
        msg["dedupKey"] = json.dumps(key, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    elif kind == 3 and images:
        # Build a deliberately small record. The upstream row also contains remote
        # references and fields which must never be serialized or logged.
        msg = _text({**row, "localType": 1, "parsedContent": "[图片]"}, sid, account)
        msg["type"] = "图片消息"
        msg["mediaType"] = "image"
        digest = str(row.get("imageMd5") or "").lower()
        if re.fullmatch("[a-f0-9]{32}", digest):
            msg["imageMd5"] = digest
        key = json.loads(msg["dedupKey"])
        key["type"] = msg["type"]
        msg["dedupKey"] = json.dumps(key, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    else:
        msg = _text(row, sid, account)
    if msg:
        remote = str(row.get("serverIdRaw") or row.get("serverId") or "")
        if re.fullmatch(r"[1-9][0-9]{0,21}", remote):
            msg["platformMessageId"] = remote
        name = row.get("senderDisplayName")
        if isinstance(name, str) and name.strip():
            msg["accountName"] = name.strip()[:160]
    return msg


def _read_window(http, sid, account, lower, upper, *, images=False, replies=False):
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
                msg = _message(row, sid, account, images, replies)
                if msg:
                    # XLSX had no server IDs. Keep its key for one occurrence, then
                    # use stable IDs for distinct messages sent in the same second.
                    ident = msg.get("platformMessageId") or str(row.get("messageKey") or "")
                    if not msg.get("platformMessageId") and ident:
                        ident = hashlib.sha256(ident.encode()).hexdigest()
                    messages[(msg["dedupKey"], ident)] = msg
        if stamps:
            # Weport paginates by its own sort key: actual timestamps can overlap.
            # Keep a bounded guard band and still filter every row to exact bounds.
            _require(prior is None or max(stamps) <= prior + OVERLAP_SECONDS)
            prior = min(stamps) if prior is None else min(prior, min(stamps))
        if nxt is None or (prior is not None and prior + OVERLAP_SECONDS < lower):
            if offset:
                latest, _ = _page(http, sid, 0, first_limit)

                def keys(page):
                    return [
                        (r.get("messageKey"), r.get("createTime"), r.get("localType")) for r in page
                    ]

                _require(keys(latest) == keys(head))
            ordered = []
            last = None
            for (base, token), msg in sorted(messages.items()):
                if base == last:
                    msg["dedupKey"] = base + "#" + token
                ordered.append(msg)
                last = base
            return sorted(ordered, key=lambda x: x["timestamp"])
        offset = nxt
    raise ValueError("Unfinished Weport session")


def _snapshot_message(sid, message):
    # The full key repeats the body. Only simultaneous duplicates need a suffix.
    row = message.copy()
    key = row.pop("dedupKey")
    base = wechat_message_key(sid, row)
    _require(key == base or key.startswith(base + "#"))
    if key != base:
        row["dedupSuffix"] = key[len(base):]
    return row


def _store(system, sid, account, batch, progress, *, discovered_name=None):
    repo = system.weflow.customers
    with repo.database.connect() as db:
        info = db.execute(
            "SELECT id,name,conversation_type FROM customer_conversations "
            "WHERE platform='wechat' AND platform_id=?",
            (sid,),
        ).fetchone()
        _require(info is not None or sid == "filehelper" or bool(discovered_name))
        seen = {}
        remote_ids = set()
        old_replies = set()
        if info:
            for r in db.execute(
                "SELECT source_hash,platform_message_id,local_id,sent_at,sender_platform_id,"
                "CASE WHEN message_type='引用消息' THEN content END FROM customer_messages "
                "WHERE conversation_id=? AND sent_at BETWEEN ? AND ?",
                (info["id"], batch[0]["timestamp"], batch[-1]["timestamp"]),
            ):
                seen[r[0]] = (r[1], str(r[2] or "").startswith("xlsx-row:"))
                if r[1]:
                    remote_ids.add(r[1])
                elif seen[r[0]][1] and r[5]:
                    old_replies.add((r[3], r[4], r[5]))
    fresh = []
    for msg in batch:
        remote = msg.get("platformMessageId")
        if remote and remote in remote_ids:
            continue
        key = msg["dedupKey"]
        if (
            msg["type"] == "引用消息"
            and key.endswith("}")
            and any(
                stamp == msg["timestamp"]
                and sender == msg["sender"]
                and content.startswith(msg["content"] + "[引用 ")
                for stamp, sender, content in old_replies
            )
        ):
            continue
        digest = hashlib.sha256(key.encode()).hexdigest()
        if digest in seen and remote and seen[digest][0] and remote != seen[digest][0]:
            # A second message can arrive after the previous window closed.
            key += "#" + remote
            msg = {**msg, "dedupKey": key}
            digest = hashlib.sha256(key.encode()).hexdigest()
        if digest not in seen and msg["type"] == "文本消息" and key.endswith("}"):
            # Some older XLSX rows include a literal sender header on its own line.
            legacy = json.loads(key)
            legacy["content"] = msg["sender"] + ":\n" + msg["content"]
            candidate = json.dumps(
                legacy, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            if seen.get(hashlib.sha256(candidate.encode()).hexdigest(), (None, False))[1]:
                continue
        if digest not in seen:
            fresh.append(msg)
            seen[digest] = (remote, False)
            if remote:
                remote_ids.add(remote)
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
            "chatlab": {"generator": "PKAS Weport local text", "version": "2"},
            "meta": {
                "sessionId": sid,
                "name": info["name"] if info else (discovered_name or "文件传输助手"),
                "platform": "wechat",
                "type": info["conversation_type"]
                if info
                else ("group" if sid.endswith("@chatroom") else "private"),
                "ownerId": account,
            },
            "members": [],
            "messages": [_snapshot_message(sid, m) for m in fresh[start : start + 500]],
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
    # The local provider may still be warming up after Windows logon.
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=90) as http:
        progress["error_code"] = "weport_local_account"
        _owner(http, account)
        for index, sid in enumerate(sessions):
            progress["error_code"] = "low_disk_space"
            _require(shutil.disk_usage(system.settings.data_root).free >= min_free_bytes)
            progress["error_code"] = "weport_local_page"
            start = max(since, cursor.get(sid, since) - OVERLAP_SECONDS)
            for attempt in range(2):
                try:
                    batch = _read_window(
                        http, sid, account, start, upper,
                        images=state.get("image_records") is True,
                        replies=state.get("text_replies") is True,
                    )
                    break
                except httpx.TransportError:
                    if attempt:
                        raise
                    _check_process(state)
                    _owner(http, account)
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
