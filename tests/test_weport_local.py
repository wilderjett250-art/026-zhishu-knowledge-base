import json
import shutil

import httpx
import pytest

from pkas import weport_local as wp
from pkas.weflow_daily import run_daily_import

NOW = 1_790_000_100
WHO = "synthetic-owner"
SID = "filehelper"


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


def test_local_pages(knowledge_system, live, monkeypatch):
    monkeypatch.setattr(wp, "PAGE", 2)
    _, rows, calls = live
    rows.insert(2, msg(NOW - 12, "older"))
    assert run_daily_import(knowledge_system)["imported_messages"] == 2
    assert any(c.url.params["offset"] == "1" for c in calls)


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
