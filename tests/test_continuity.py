import time
import uuid

from pkas.run_diagnostics import read_run_receipts
from pkas.sync_schedule import record_daily_success


def test_cursors_and_receipt_must_match(test_settings):
    from pkas.continuity import verified
    from pkas.run_diagnostics import write_run_receipt

    root = test_settings.data_root
    now = int(time.time()) * 1000
    state = {"session_ids": ["a", "b"], "checked_s": {"a": now // 1000}, "authorized_at_ms": 1}
    run_id = uuid.uuid4().hex
    record_daily_success(
        root,
        run_id=run_id,
        started_at_ms=now,
        completed_at_ms=now,
        weflow_checked=True,
        chat_provider="weport",
    )
    counts = {"weflow_candidate_sessions": 2, "weport_inbox_enabled": 1}
    write_run_receipt(
        root, kind="scheduled-sync", status="completed", run_id=run_id, counts=counts, issues=[]
    )
    assert not verified(root, state)
    state["checked_s"]["b"] = now // 1000
    assert verified(root, state)
    write_run_receipt(root, kind="scheduled-sync", status="failed", counts=counts, issues=[])
    assert not verified(root, state)


def test_continuity_diagnostics_do_not_expose_content(test_settings):
    from pkas.run_diagnostics import issue, write_run_receipt

    root = test_settings.data_root
    for _ in range(22):
        write_run_receipt(
            root,
            kind="continuity",
            status="warning",
            counts={"changed": 5, "fake_identifier": 1},
            issues=[issue("chat_vector_failed", error_type="private message")],
        )
    result = read_run_receipts(root)["continuity"]
    assert len(result["recent_issues"]) == 20
    assert result["latest"]["counts"] == {"changed": 5}
    assert "private message" not in str(result)
