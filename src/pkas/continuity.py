"""Scheduled, fail-closed health checks. No mutation of upstream consent or chat state."""

from __future__ import annotations

import argparse
import json
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import httpx

from pkas import chat_local
from pkas.config import get_settings
from pkas.db import Database
from pkas.run_diagnostics import issue, read_run_receipts, write_run_receipt
from pkas.sync_schedule import _load_state as marker
from pkas.sync_schedule import daily_sync_decision
from pkas.weflow_daily import _load_state
from pkas.weport_local import TRANSPORT, _check_process, _owner


def verified(root, state):
    stamp = marker(root)
    run = read_run_receipts(root)["scheduled-sync"]["latest"]
    if not stamp or not run or not state.get("session_ids"):
        return False
    boundary = stamp["covered_until_ms"] // 1000
    counts = run["counts"]
    return bool(
        stamp.get("weflow_checked")
        and stamp.get("chat_provider") == "weport"
        and stamp["run_id"] == run["run_id"]
        and run["status"] == "completed"
        and counts.get("weport_inbox_enabled") == 1
        and counts.get("weflow_candidate_sessions") == len(state["session_ids"])
        and not any(
            counts.get(k)
            for k in (
                "weflow_import_failed",
                "weflow_failed_sessions",
                "failed_roots",
                "warning_roots",
            )
        )
        and all(
            boundary <= state["checked_s"].get(s, 0) <= time.time() for s in state["session_ids"]
        )
    )


def _mcp(settings):
    path = settings.client_home / ".codex/config.toml"
    if not path.is_file():
        return False
    item = (
        tomllib.loads(path.read_text(encoding="utf-8-sig"))
        .get("mcp_servers", {})
        .get("personal_knowledge", {})
    )
    return (
        item.get("enabled", True) is True
        and "pkas.mcp_server" in item.get("args", [])
        and (Path(item.get("command", "")).is_file())
    )


def _collections(sys, counts):
    settings = sys.settings
    if settings.qdrant_url.rstrip("/") != "http://127.0.0.1:6333":
        return False
    with sys.database.connect() as db:
        expected = dict(
            db.execute(
                "SELECT collection_name, COUNT(*) FROM vector_index_state GROUP BY collection_name"
            )
        )
    with httpx.Client(trust_env=False, timeout=4) as http:
        for name in (settings.qdrant_collection, "pkas_chat_summaries_v1"):
            if name not in expected and name != settings.qdrant_collection:
                continue
            resp = http.get(f"http://127.0.0.1:6333/collections/{name}")
            resp.raise_for_status()
            detail = resp.json()["result"]
            if name == settings.qdrant_collection:
                counts["doc_vectors"] = detail["points_count"]
            if detail["status"] != "green" or detail["points_count"] != expected.get(name, 0):
                return False
    return True


def _update_documents(sys, counts, approved):
    from pkas.embeddings import SiliconFlowEmbeddingProvider
    from pkas.repository import Repository
    from pkas.vector_index import QdrantVectorIndex

    # Never widen the existing selected level, or include restricted data.
    s = sys.settings
    if (
        not approved
        or s.embedding_scope != "selected_l3"
        or (s.embedding_allow_restricted_remote_processing)
    ):
        return
    idx = QdrantVectorIndex(
        s, sys.database, Repository(sys.database, initialize=False), SiliconFlowEmbeddingProvider(s)
    )
    counts["doc_pending"] = idx.coverage()["pending"]
    if counts["doc_pending"]:
        result = idx.sync(max_chunks=128, additive_only=True)
        counts["doc_pending"] = idx.coverage()["pending"]
        if result["status"] != "completed" or counts["doc_pending"]:
            raise RuntimeError("Pending L3")


def check(sys, opts, counts, ready, busy):
    root = sys.settings.data_root
    state = _load_state(sys)
    if not (
        state
        and state.get("enabled")
        and state.get("provider") == "weport"
        and state.get("transport") == TRANSPORT
    ):
        raise ValueError("No approved source")
    problems = []

    def trouble(code):
        problems.append(issue(code))

    try:
        counts["mcp_enabled"] = int(_mcp(sys.settings))
        if not counts["mcp_enabled"]:
            trouble("mcp_disabled")
    except Exception:
        trouble("mcp_disabled")
    try:
        _check_process(state)
        # A running Electron process alone doesn't mean the account is usable.
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=15) as http:
            _owner(http, state["account_id"])
        counts["weport_ready"] = 1
    except Exception:
        trouble("weport_offline")
    try:
        if not ready or not _collections(sys, counts):
            raise ValueError("vector")
        counts["qdrant_ready"] = 1
    except Exception:
        trouble("vector_offline")
    last = marker(root) or {}
    counts["last_sync"] = last.get("last_success_at_ms", 0)
    decision = daily_sync_decision(
        root, required_chat_provider="weport", authorization_ms=state["authorized_at_ms"]
    )
    counts["due"] = int(decision["status"] == "due")
    counts["sync_ok"] = int(decision["status"] == "not-due" and verified(root, state))
    counts["checked"] = len(state.get("checked_s", {}))
    if not counts["sync_ok"] and not busy and decision["status"] != "boot-delay":
        trouble("nightly_incomplete")
    if not busy:
        with sys.database.connect() as db:
            counts["last_message"] = (
                db.execute(
                    "SELECT max(last_message_at) FROM customer_conversations "
                    "WHERE platform='wechat'"
                ).fetchone()[0]
                or 0
            )
            counts["messages"] = db.execute("SELECT count(*) FROM customer_messages").fetchone()[0]
            if (
                counts["messages"]
                != db.execute("SELECT count(*) FROM customer_messages_fts").fetchone()[0]
            ):
                trouble("chat_fts_mismatch")
        try:
            model = Path(opts["local_chat_model"])
            counts.update(chat_local.refresh(sys, state, model))
        except Exception:
            trouble("chat_vector_failed")
        if counts.get("qdrant_ready"):
            try:
                _update_documents(sys, counts, opts.get("refresh_approved_l3") is True)
            except Exception:
                trouble("documents_pending")
    return problems


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--owned-vector", action="store_true")
    parser.add_argument("--busy", action="store_true")
    parser.add_argument("--recovered", type=int, default=0)
    args = parser.parse_args()
    settings = get_settings()
    root = settings.data_root
    counts = {"recovered": args.recovered}
    status = "failed"
    try:
        opts = chat_local.config(root)
        if not opts or not settings.database_path.is_file():
            raise ValueError("Continuity disabled")
        sys = SimpleNamespace(settings=settings, database=Database(settings))
        problems = check(sys, opts, counts, args.owned_vector, args.busy)
        status = (
            "warning"
            if problems
            else "deferred"
            if args.busy or not counts["sync_ok"]
            else "completed"
        )
    except Exception:
        problems = [issue("continuity_failed")]
    write_run_receipt(root, kind="continuity", status=status, counts=counts, issues=problems)
    print(
        json.dumps(
            {
                "status": status,
                "due": counts.get("due", 0),
                "ready": counts.get("weport_ready", 0),
                "issues": [p["code"] for p in problems],
            }
        )
    )
    if status == "failed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
