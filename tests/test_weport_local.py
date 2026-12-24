import json
import shutil
from pathlib import Path

import httpx
import pytest

from pkas import weport_local as wp
from pkas.weflow_daily import run_daily_import

NOW = 1_790_000_100
WHO = "synthetic-owner"
SID = "filehelper"


def test_replay_receipt_and_offline_summary(knowledge_system, live, monkeypatch, tmp_path):
    from pkas.scheduled_sync_worker import _write_report_at

    first = run_daily_import(knowledge_system)
    assert first["imported_messages"] == 1
    replay = run_daily_import(knowledge_system)
    path = _write_report_at(tmp_path, {"status": "completed", "result": {"weflow_import": replay}})
    receipt = json.loads(Path(path).read_text(encoding="utf8"))
    assert receipt["counts"]["weflow_duplicates"] == 1
    from pkas import chat_local
    from pkas.weflow_daily import _load_state

    calls = []

    def embed(model, texts):
        calls.append(len(texts))
        return [[1.0] + [0.0] * 511 for _ in texts]

    monkeypatch.setattr(chat_local, "encode", embed)
    state = _load_state(knowledge_system)
    assert chat_local.refresh(knowledge_system, state, tmp_path)["changed"] == 1
    assert chat_local.refresh(knowledge_system, state, tmp_path)["changed"] == 0
    assert calls == [1]
    assert (
        chat_local.search(knowledge_system, state, tmp_path, "hi", 1)[0]["privacy"] == "restricted"
    )
    state["session_ids"] = []
    assert not chat_local.search(knowledge_system, state, tmp_path, "hi", 1)
    assert "alpha" not in json.dumps(receipt)


def msg(at=NOW - 10, text="alpha", **extra):
    return {
        "createTime": at,
        "senderUsername": WHO,
        "isSend": 1,
        "localType": 1,
        "parsedContent": text,
        "messageKey": str(at),
        **extra,
    }


@pytest.fixture
def live(knowledge_system, monkeypatch):
    path = knowledge_system.settings.data_root / "config/weflow-daily-import.json"
    path.parent.mkdir(exist_ok=True)
    state = {
        "version": 1,
        "enabled": True,
        "provider": "weport",
        "transport": wp.TRANSPORT,
        "account_id": WHO,
        "privacy": "restricted",
        "session_ids": [SID],
        "authorized_at_ms": NOW * 1000 - 1,
        "since_s": NOW - 86400,
        "checked_s": {},
    }
    path.write_text(json.dumps(state))
    monkeypatch.setattr(wp, "_check_process", lambda s: None)
    monkeypatch.setattr("pkas.weflow_daily._now_ms", lambda: NOW * 1000)
    rows = [msg(), msg(NOW - 11, localType=3, mediaPath="never"), msg(NOW - 86401, "too old")]
    real = httpx.Client
    calls = []

    def request(req):
        assert str(req.url).split("?")[0] == wp.BASE + "/messages"
        assert req.url.params["session"] == SID
        assert "authorization" not in req.headers
        calls.append(req)
        i = int(req.url.params["offset"])
        n = int(req.url.params["limit"])
        return httpx.Response(
            200,
            json={
                "success": True,
                "messages": rows[i : i + n],
                "hasMore": i + n < len(rows),
                "nextOffset": i + n,
            },
        )

    def client(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return real(transport=httpx.MockTransport(request), **kwargs)

    monkeypatch.setattr(wp.httpx, "Client", client)
    return path, rows, calls


def test_compact_snapshot_reimport_and_same_second(knowledge_system, live, source_root):
    _, rows, _ = live
    text = "报价记录" * 64
    rows[:] = [msg(NOW - 1, text, serverIdRaw=s) for s in ("1791", "1792")]
    assert run_daily_import(knowledge_system)["imported_messages"] == 2
    raw = knowledge_system.settings.data_root / "raw"
    snapshot, = raw.rglob("*.json")
    data = snapshot.read_text(encoding="utf8")
    assert "dedupKey" not in data and data.count(text) == 2
    target = source_root / "replay.json"
    target.write_text(data, encoding="utf8")
    inspection = knowledge_system.weflow.inspect_chatlab_file(str(target))
    result = knowledge_system.weflow.import_chatlab_file(
        path=str(target), inspection_token=inspection["inspection_token"]
    )
    assert (result["imported"], result["duplicates"], result["message_count"]) == (0, 2, 2)
    assert run_daily_import(knowledge_system)["imported_messages"] == 0


def test_local_replay_and_search(knowledge_system, live):
    path, rows, _ = live
    a = run_daily_import(knowledge_system)
    assert a["status"] == "completed" and a["imported_messages"] == 1
    assert json.loads(path.read_text())["checked_s"] == {SID: NOW}
    b = run_daily_import(knowledge_system)
    assert b["imported_messages"] == 0 and b["duplicate_messages"] == 1
    repo = knowledge_system.weflow.customers
    assert not repo.search_messages("alpha", include_candidates=True)
    assert len(repo.search_messages("alpha", include_candidates=True, include_restricted=True)) == 1
    rows.insert(0, msg(NOW - 1, "beta"))
    assert run_daily_import(knowledge_system)["imported_messages"] == 1
    with repo.database.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM customer_messages").fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM connector_snapshots").fetchone()[0] == 2
    assert all(
        "never" not in p.read_text(encoding="utf8")
        for p in (knowledge_system.settings.data_root / "raw").rglob("*.json")
    )


def test_short_terms_are_literal_and_mix_with_indexed_phrases(knowledge_system, live):
    _, rows, _ = live
    rows[:] = [
        msg(NOW - 1, "毕业设计的报价 100%"),
        msg(NOW - 2, "毕业设计不含预算"),
        msg(NOW - 3, "其他项目的报价 A_B"),
    ]
    assert run_daily_import(knowledge_system)["imported_messages"] == 3
    search = knowledge_system.customers.search_messages
    opts = dict(include_candidates=True, include_restricted=True)
    assert search("报价", include_candidates=True) == []
    assert search("报价", include_restricted=True) == []
    assert len(search("报价", **opts)) == 2
    assert [r["sent_at"] for r in search("毕业设计 报价", **opts)] == [NOW - 1]
    assert [r["sent_at"] for r in search("其他 报价", **opts)] == [NOW - 3]
    assert [r["sent_at"] for r in search("%", **opts)] == [NOW - 1]
    assert [r["sent_at"] for r in search("_", **opts)] == [NOW - 3]
    assert search("毕业设计 报价", customer_id="unknown", **opts) == []
    cid = search("报价", **opts)[0]["customer_id"]
    found = search("报价", customer_id=cid, sent_from=NOW-3, sent_before=NOW-1,
                   is_self=True, include_restricted=True)
    assert [r["sent_at"] for r in found] == [NOW - 3]
    assert search("毕业设计", is_self=False, **opts) == []
    assert search("毕业设计", sent_from=NOW, sent_before=NOW-1, **opts) == []


def test_mcp_and_http_share_time_and_direction(knowledge_system, live, monkeypatch):
    from fastapi.testclient import TestClient

    from pkas import mcp_server
    from pkas.api import create_app

    _, rows, _ = live
    rows[:] = [msg(NOW - 1, "项目报价第二版"), msg(NOW - 2, "项目报价第一版")]
    assert run_daily_import(knowledge_system)["imported_messages"] == 2
    customer = knowledge_system.customers.list_customers()[0]
    monkeypatch.setattr(mcp_server, "system", lambda: knowledge_system)
    args = dict(query="报价", customer_id=customer["id"], sent_from=NOW - 2,
                sent_before=NOW - 1, is_self=True, include_restricted=True)
    with TestClient(create_app(knowledge_system.settings)) as client:
        for direction, expected in ((True, [NOW - 2]), (False, [])):
            args["is_self"] = direction
            mcp = mcp_server.search_customer_messages(**args)
            http = client.post("/api/customer-messages/search", json=args)
            assert http.status_code == 200
            for response in (mcp, http.json()):
                assert [r["sent_at"] for r in response["data"]] == expected
    assert mcp_server.search_customer_messages("报价", sent_from=NOW, sent_before=1)[
        "status"
    ] == "error"


@pytest.mark.parametrize(
    "case", ["owner", "empty", "transport", "scope", "page", "service", "space"]
)
def test_cannot_advance_on_error(knowledge_system, live, monkeypatch, case):
    path, rows, calls = live
    state = json.loads(path.read_text())
    if case == "owner":
        rows[0]["senderUsername"] = "other"
    elif case == "empty":
        rows.clear()
    elif case == "scope":
        state["session_ids"].append("unknown")
    elif case == "transport":
        state["transport"] = "other"
    elif case == "page":
        rows[0]["parsedContent"] = ""
    elif case == "service":
        monkeypatch.setattr(wp, "_check_process", lambda s: 1 / 0)
    else:
        monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(1, 1, 0))
    path.write_text(json.dumps(state))
    before = path.read_bytes()
    assert run_daily_import(knowledge_system)["status"] == "failed"
    assert path.read_bytes() == before
    if case in ("scope", "service", "transport"):
        assert not calls


def test_full_head_does_not_lose_older_text():
    items = [msg(NOW, localType=49), msg(NOW - 1)]

    def request(req):
        offset = int(req.url.params["offset"])
        size = int(req.url.params["limit"])
        return httpx.Response(
            200, json={"success": True, "messages": items[offset : offset + size], "hasMore": False}
        )

    with httpx.Client(transport=httpx.MockTransport(request)) as http:
        data = wp._read_window(http, SID, WHO, NOW - 5, NOW)
        assert [m["content"] for m in data] == ["alpha"]


def test_local_pages(knowledge_system, live, monkeypatch):
    monkeypatch.setattr(wp, "PAGE", 2)
    _, rows, calls = live
    rows.insert(2, msg(NOW - 12, "older"))
    assert run_daily_import(knowledge_system)["imported_messages"] == 2
    assert any(c.url.params["offset"] == "1" for c in calls)


def test_image_records_are_opt_in_and_idempotent(knowledge_system, live):
    path, rows, _ = live
    state = json.loads(path.read_text())
    state["image_records"] = True
    path.write_text(json.dumps(state))
    rows[1].update(serverIdRaw="76543", imageMd5="ab" * 16)
    rows.insert(1, {**rows[1], "serverIdRaw": "76542", "imageMd5": "ba" * 16})
    rows.insert(2, msg(NOW - 11, "never", localType=49))
    assert run_daily_import(knowledge_system)["imported_messages"] == 3
    rows.reverse()
    rows.sort(key=lambda m: m["createTime"], reverse=True)
    assert run_daily_import(knowledge_system)["imported_messages"] == 0
    with knowledge_system.database.connect() as db:
        pics = db.execute(
            "SELECT platform_message_id,media_json FROM customer_messages WHERE message_type=?",
            ("图片消息",),
        ).fetchall()
        assert {r[0] for r in pics} == {"76542", "76543"}
        assert all(json.loads(r[1]) == {"mediaType": "image"} for r in pics)
    for p in (knowledge_system.settings.data_root / "raw").rglob("*.json"):
        assert "never" not in p.read_text(encoding="utf8")


def test_legacy_header_and_page_clock_skew(knowledge_system, live, monkeypatch):
    import hashlib
    from collections import Counter

    monkeypatch.setattr(wp, "PAGE", 1)
    _, rows, _ = live
    rows[:] = [msg(NOW - 10), msg(NOW - 4, "new")]
    batch = wp._read_window(
        httpx.Client(trust_env=False, follow_redirects=False), SID, WHO, NOW - 10, NOW
    )
    assert len(batch) == 2
    legacy = wp._text(msg(NOW - 10, WHO + ":\nalpha"), SID, WHO)
    legacy["localId"] = "xlsx-row:3"
    wp._store(knowledge_system, SID, WHO, [legacy], Counter())
    stats = Counter()
    wp._store(knowledge_system, SID, WHO, batch, stats)
    assert stats["imported_messages"] == stats["duplicate_messages"] == 1
    with knowledge_system.database.connect() as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM customer_messages WHERE source_hash=?",
                (hashlib.sha256(legacy["dedupKey"].encode()).hexdigest(),),
            ).fetchone()[0]
            == 1
        )


def test_scope_for_replies_and_legacy_header(knowledge_system, live):
    from collections import Counter

    path, rows, _ = live
    row = msg(NOW - 1, "answer", localType=244813135921, quoteContent="not the reply")
    assert wp._message(row, SID, WHO, False) is None
    reply = wp._message(row, SID, WHO, False, replies=True)
    assert reply["content"] == "answer" and "quoteContent" not in reply
    legacy = wp._message(
        {**row, "parsedContent": "answer[引用 someone]"}, SID, WHO, False, replies=True
    )
    legacy["localId"] = "xlsx-row:4"
    wp._store(knowledge_system, SID, WHO, [legacy], Counter())
    rows[:] = [row]
    state = json.loads(path.read_text())
    state["text_replies"] = True
    path.write_text(json.dumps(state))
    result = run_daily_import(knowledge_system)
    assert result["duplicate_messages"] == 1 and result["imported_messages"] == 0


def test_local_excel_overlap(knowledge_system, live):
    from test_weport_inbox import START, _authorize_manifest, _batch

    from pkas.weflow_daily import _load_state
    from pkas.weport_inbox import run_weport_inbox

    path, rows, _ = live
    original = path.read_bytes()
    root = path.parent / "excel"
    root.mkdir()
    _authorize_manifest(knowledge_system, root)
    _batch(root, receipt_ms=NOW * 1000 + 100)
    r = run_weport_inbox(
        knowledge_system,
        _load_state(knowledge_system),
        {},
        now_ms=NOW * 1000 + 200,
        min_free_bytes=0,
    )
    assert r["imported_messages"] == 1
    path.write_bytes(original)
    rows[:] = [msg(START // 1000 - 20, "synthetic text")]
    result = run_daily_import(knowledge_system)
    assert result["imported_messages"] == 0 and result["duplicate_messages"] == 1
