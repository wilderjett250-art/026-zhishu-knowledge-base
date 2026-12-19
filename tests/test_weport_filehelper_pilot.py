import asyncio
import json
import time
from types import SimpleNamespace

import httpx2
import pytest

from tools import weport_filehelper_pilot as pilot

LABEL = "文本消息"
NOW = 1_790_000_000
DAY = pilot.Day.today("synthetic-owner", NOW)
SCOPE = {"accountId": DAY.account, "from": DAY.start * 1000, "to": DAY.end * 1000 + 999}
ROW = {"localType": 1, "createTime": NOW, "isSend": 1, "parsedContent": "synthetic text"}
CATALOG = {"scope": SCOPE, "sessions": [{"username": "filehelper"}]}


class Session:
    def __init__(self, *pages, catalog=None, tools=None):
        self.pages = iter(pages)
        self.catalog = catalog or CATALOG
        self.tools = tools or pilot.SCOPED
        self.calls = []

    async def initialize(self):
        return SimpleNamespace(server_info=SimpleNamespace(name="weport-mcp"))

    async def list_tools(self):
        tools = [SimpleNamespace(name=t) for t in self.tools]
        return SimpleNamespace(next_cursor=None, tools=tools)

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        obj = self.catalog if name == "list_sessions" else next(self.pages)
        text = json.dumps({"success": True, **obj})
        return SimpleNamespace(is_error=False, content=[SimpleNamespace(type="text", text=text)])


def page(*rows, **kwargs):
    return {"scope": SCOPE, "hasMore": False, "messages": list(rows), **kwargs}


def test_reject_admin_before_listing():
    session = Session(tools=pilot.SCOPED | {"get_contacts"})
    with pytest.raises(pilot.Stop, match="restricted_grant_required"):
        asyncio.run(pilot.read_scoped(session, DAY, LABEL))
    assert not session.calls


@pytest.mark.parametrize(
    "change",
    [
        {"scope": SCOPE | {"accountId": "other"}},
        {"scope": SCOPE | {"from": SCOPE["from"] - 1}},
        {"sessions": CATALOG["sessions"] + [{"username": "another"}]},
        {"sessions": []},
        {"success": False},
    ],
)
def test_scope_before_read(change):
    session = Session(catalog=CATALOG | change)
    with pytest.raises(pilot.Stop):
        asyncio.run(pilot.read_scoped(session, DAY, LABEL))
    assert session.calls == [("list_sessions", {})]


@pytest.mark.parametrize(
    "bad",
    [
        page(ROW, scope=SCOPE | {"to": 0}),
        page(ROW, hasMore=True, nextOffset=0),
        page(ROW, hasMore=True),
        page(ROW, hasMore=None),
        page(ROW, ROW),
        page(ROW | {"senderUsername": "other"}),
        page(ROW | {"sessionId": "other"}),
        page(ROW | {"isSend": 0}),
        page(ROW | {"createTime": NOW + 1}),
        page(ROW | {"createTime": DAY.start - 1}),
        page(ROW | {"parsedContent": " "}),
    ],
)
def test_invalid_page_stops(monkeypatch, bad):
    monkeypatch.setattr(time, "time", lambda: NOW)
    with pytest.raises(pilot.Stop):
        asyncio.run(pilot.read_scoped(Session(bad), DAY, LABEL))


def test_pagination_no_media_or_metadata(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    picture = ROW | {"localType": 3, "mediaPath": "never-store"}
    session = Session(
        page(picture, hasMore=True, nextOffset=9),
        page(ROW | {"rawContent": "never-store", "attachment": "never-store"}),
    )
    rows = asyncio.run(pilot.read_scoped(session, DAY, LABEL))
    assert [m["content"] for m in rows] == ["synthetic text"]
    assert "never-store" not in json.dumps(rows)
    assert session.calls[-1][1] == {"sessionId": "filehelper", "offset": 9, "limit": 50}


def test_transport_uses_real_sdk_without_network(monkeypatch):
    now = int(time.time())
    day = pilot.Day.today(DAY.account, now)
    scope = {"accountId": day.account, "from": day.start * 1000, "to": day.end * 1000 + 999}
    calls = []

    def handle(request):
        assert str(request.url) == pilot.ENDPOINT
        assert request.headers["authorization"] == "Bearer " + "b" * 64
        if request.method == "DELETE":
            calls.append("closed")
            return httpx2.Response(200, json={})
        if request.method == "GET":
            return httpx2.Response(405)
        data = json.loads(request.content)
        method = data["method"]
        calls.append(method)
        if method == "initialize":
            result = {
                "serverInfo": {"name": "weport-mcp", "version": "1.0.0"},
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
            }
        elif method == "notifications/initialized":
            return httpx2.Response(202)
        elif method == "tools/list":
            result = {
                "tools": [{"name": n, "inputSchema": {"type": "object"}} for n in pilot.SCOPED]
            }
        else:
            assert method == "tools/call"
            name = data["params"]["name"]
            assert name in {"list_sessions", "get_messages"}
            payload = CATALOG if name == "list_sessions" else page(ROW | {"createTime": now})
            body = json.dumps(payload | {"scope": scope, "success": True})
            result = {"content": [{"type": "text", "text": body}]}
        rpc = json.dumps({"jsonrpc": "2.0", "id": data["id"], "result": result})
        return httpx2.Response(
            200,
            text="event: message\ndata: " + rpc + "\n\n",
            headers={"Content-Type": "text/event-stream", "mcp-session-id": "mock"},
        )

    real = httpx2.AsyncClient

    def local(**kwargs):
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        return real(transport=httpx2.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx2, "AsyncClient", local)
    rows = asyncio.run(pilot.fetch(day, LABEL, "b" * 64))
    assert len(rows) == 1 and rows[0]["content"] == ROW["parsedContent"]
    assert calls.count("tools/call") == 2 and calls[-1] == "closed"


def test_cross_format_replay(monkeypatch, knowledge_system, tmp_path):
    from test_weport_inbox import START, _authorize_manifest, _batch

    monkeypatch.setattr(time, "time", lambda: START / 1000 + 10)
    root = tmp_path / "one"
    root.mkdir()
    _authorize_manifest(knowledge_system, root)
    _batch(root)
    state = knowledge_system.settings.data_root / "config/weflow-daily-import.json"
    before = state.read_bytes()
    reader = knowledge_system.weflow
    item, reference, label = pilot.load_reference(reader, state)
    with pytest.raises(pilot.Stop, match="reference_not_recalled"):
        pilot.compare(reader, item, reference, [])
    stamp = START // 1000 - 20
    day = pilot.Day.today(DAY.account, stamp)
    extra = ROW | {"createTime": stamp + 1, "parsedContent": "extra"}
    session = Session(page(ROW | {"createTime": stamp}, extra))
    rows = asyncio.run(pilot.read_scoped(session, day, label))
    assert pilot.compare(reader, item, reference, rows) == {
        "status": "isolated_match",
        "xlsx": 1,
        "text": 2,
        "overlap": 1,
        "new": 1,
        "replay_new": 0,
        "restricted": 2,
    }
    assert before == state.read_bytes()
    assert not reader.customers.search_messages("extra", include_candidates=True)
    assert (
        len(
            reader.customers.search_messages(
                "extra", include_candidates=True, include_restricted=True
            )
        )
        == 1
    )


def test_pilot_disposes_isolated_database(monkeypatch, knowledge_system, tmp_path):
    from test_weport_inbox import START, _authorize_manifest, _batch

    root = tmp_path / "source"
    scratch = tmp_path / "scratch"
    root.mkdir()
    scratch.mkdir()
    _authorize_manifest(knowledge_system, root)
    _batch(root)
    state = knowledge_system.settings.data_root / "config/weflow-daily-import.json"
    before = state.read_bytes()
    monkeypatch.setattr(time, "time", lambda: START / 1000 + 10)
    monkeypatch.setattr(pilot, "check_listener", lambda exe: None)
    monkeypatch.setattr(pilot.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(pilot.sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(pilot.getpass, "getpass", lambda prompt: "synthetic")

    async def local(day, label, grant):
        row = ROW | {"createTime": START // 1000 - 20}
        return [pilot.normalize(row, day, NOW + 10, label)]

    monkeypatch.setattr(pilot, "fetch", local)
    result = pilot.pilot(state, scratch, tmp_path, preflight=False)
    assert result["overlap"] == 1 and result["new"] == result["replay_new"] == 0
    assert not list(scratch.iterdir())
    assert state.read_bytes() == before
    with knowledge_system.weflow.customers.database.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM customer_messages").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("pattern", "failure"),
    [
        ("same", None),
        ("empty", "no_self_text_today"),
        ("changed", "read_changed_retry"),
        ("lost", "read_changed_retry"),
        ("revoked", "grant_rejected_or_expired"),
        ("midnight", "day_changed"),
    ],
)
def test_live_reads_without_workbook(pattern, failure, tmp_path, monkeypatch, knowledge_system):
    from test_weport_inbox import _authorize_manifest

    root = tmp_path / "empty"
    root.mkdir()
    _authorize_manifest(knowledge_system, root)
    state = knowledge_system.settings.data_root / "config/weflow-daily-import.json"
    before = state.read_bytes()
    scratch = tmp_path / "live"
    scratch.mkdir()
    calls = []
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(pilot, "check_listener", lambda exe: None)
    monkeypatch.setattr(pilot.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(pilot.sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(pilot.getpass, "getpass", lambda prompt: "synthetic")

    async def fetch(day, label, grant):
        assert day == DAY and label == LABEL
        calls.append(day)
        if pattern == "empty" or (len(calls) == 2 and pattern == "lost"):
            return []
        if pattern == "midnight":
            monkeypatch.setattr(time, "time", lambda: DAY.end + 1)
        if len(calls) == 2 and pattern == "revoked":
            raise pilot.Stop("grant_rejected_or_expired")
        rows = [ROW]
        if len(calls) == 2 and pattern == "changed":
            rows.append(ROW | {"parsedContent": "more"})
        return await pilot.read_scoped(Session(page(*rows)), day, label)

    monkeypatch.setattr(pilot, "fetch", fetch)
    if failure:
        with pytest.raises(pilot.Stop, match=failure):
            pilot.pilot(state, scratch, tmp_path, preflight=False, live=True)
    else:
        result = pilot.pilot(state, scratch, tmp_path, preflight=False, live=True)
        assert result == {
            "status": "live_replay_verified",
            "reads": 2,
            "text": 1,
            "overlap": 0,
            "new": 1,
            "replay_new": 0,
            "restricted": 1,
        }
    assert len(calls) == (1 if pattern in ("empty", "midnight") else 2)
    assert before == state.read_bytes()
    assert not list(scratch.iterdir()) and not list(root.iterdir())


def test_receipt_contains_only_counts_and_status(tmp_path):
    pilot.record_check(
        tmp_path,
        {
            "status": "live_replay_verified",
            "text": 1,
            "replay_new": 0,
            "sender": "ignore",
            "content": "ignore",
            "grant": "ignore",
        },
    )
    receipt = json.loads(next(tmp_path.glob("live-check-*.json")).read_text())
    assert set(receipt) == {"status", "text", "replay_new", "checked_at"}
    assert "ignore" not in str(receipt)


def test_live_disabled_state_never_prompts(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot, "check_listener", lambda exe: None)
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps(
            {
                "provider": "weport",
                "enabled": False,
                "privacy": "restricted",
                "account_id": DAY.account,
                "session_ids": ["filehelper"],
                "records_path": str(tmp_path / "export-manifest.json"),
                "export_root": str(tmp_path),
            }
        )
    )
    with pytest.raises(pilot.Stop, match="reference_not_authorized"):
        pilot.pilot(state, tmp_path, tmp_path, preflight=False, live=True)
