from collections import Counter
from types import SimpleNamespace

import httpx
import pytest

from pkas import weport_backfill as bf
from pkas import weport_local as wp


def test_bounded_backfill(knowledge_system, monkeypatch):
    state = {"session_ids": ["filehelper"], "account_id": "fake-user"}
    sessions = ["filehelper", "group@chatroom", "new", "gh_ignore", "weixin"]

    def source(req):
        return httpx.Response(
            200,
            json={
                "success": True,
                "sessions": [{"selfWxid": state["account_id"], "username": s} for s in sessions],
            },
        )

    def page(http, sid, offset, limit):
        return [
            dict(
                senderUsername="fake-user",
                localType=1,
                isSend=1,
                createTime=1700000000,
                parsedContent="fixture",
            )
        ], None

    monkeypatch.setattr(wp, "_page", page)
    with httpx.Client(transport=httpx.MockTransport(source)) as h:

        def read(apply):
            return bf.collect(
                knowledge_system,
                state,
                h,
                1699999999,
                1700000000,
                images=True,
                apply=apply,
                report=lambda s: None,
            )

        counts, added = read(False)
        assert counts["texts"] == 3 and counts["imported_messages"] == 0
        assert added == {"group@chatroom", "new"}
        assert read(True)[0]["imported_messages"] == 3
        assert read(True)[0]["duplicate_messages"] == 3
        with knowledge_system.database.connect() as db:
            assert Counter(
                r[0] for r in db.execute("SELECT conversation_type FROM customer_conversations")
            ) == {"group": 1, "private": 2}
        state["account_id"] = "not-this-user"
        with pytest.raises(ValueError):
            read(True)


def test_untrusted_sessions_fail_closed():
    result = {"success": True, "sessions": [{"selfWxid": "other", "username": "filehelper"}]}
    with pytest.raises(ValueError):
        bf.discover(
            SimpleNamespace(
                get=lambda *a: SimpleNamespace(raise_for_status=lambda: None, json=lambda: result)
            ),
            {"account_id": "fake-user", "session_ids": ["filehelper"]},
        )
