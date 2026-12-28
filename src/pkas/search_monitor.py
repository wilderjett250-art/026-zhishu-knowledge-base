"""Bounded, content-free search counters and local diagnostic receipts."""

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock, Thread

from fastapi import APIRouter, Depends, HTTPException, Request

from pkas import __version__
from pkas.practice_api import PrivateRoute, library
from pkas.ui_assets import source_path

CORE_TOOLS = ("search_knowledge", "search_experience", "search_solutions", "search_ui_assets")
TOOLS = (*CORE_TOOLS, "prepare_task_context")
CHECKS = ("files", "experience", "solution", "assets", "visibility",
          "trace", "catalog", "chat", "fallback")
router = APIRouter(
    prefix="/api/runtime/retrieval", route_class=PrivateRoute, dependencies=[Depends(library)]
)
_busy = Lock()


def _path(root):
    return root / "runtime" / "retrieval.sqlite"


def _store(root):
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(path, timeout=0.25)


_FLOW = (
    "measured", "candidate", "quoted", "conflict", "no_index", "no_result", "no_quote",
    "vector_found", "vector_empty", "vector_disabled", "vector_pending", "vector_failed",
    "files", "chats", "combined", "workspace", "vector_not_eligible",
)


def _flow_counts(result):
    # Compute fixed labels only. Never persist arguments, IDs, quotes or raw warnings.
    if not isinstance(result, dict):
        return []
    r = result.get("retrieval") or {}
    rows, evidence = r.get("results"), (r.get("grounding") or {}).get("evidence")
    if not isinstance(rows, list) or not isinstance(evidence, list):
        return []
    health = r.get("health") or {}
    scopes = set(r.get("scopes") or [])
    counts = ["measured"]
    if scopes == {"files", "chats"}:
        counts.append("combined")
    elif scopes == {"files"} or scopes == {"chats"}:
        counts.append(next(iter(scopes)))
    if health.get("workspace_state") in {"scoped", "no_index"}:
        counts.append("workspace")
    vector = "vector_" + str(health.get("vector_state"))
    if vector in _FLOW:
        counts.append(vector)
    if not rows:
        counts.append("no_index" if health.get("workspace_state") == "no_index" else "no_result")
    else:
        counts.append("candidate")
        if evidence:
            counts.append("quoted")
            if r["grounding"].get("status") == "conflict":
                counts.append("conflict")
        else:
            counts.append("no_quote")
    return counts


def track(root, name, outcome, result, elapsed):
    if name not in TOOLS:
        return
    labels = _flow_counts(result) if name == "search_knowledge" and outcome != "error" else []
    rows = (
        result.get("retrieval", {}).get("results")
        if name == "search_knowledge" and result
        else None
    )
    if rows is None and isinstance(result, dict):
        rows = result.get("data")
        if name == "prepare_task_context" and isinstance(rows, dict):
            rows = rows.get("items")
    state = (
        "error"
        if outcome == "error"
        else "warning"
        if outcome == "warning"
        else "found"
        if rows
        else "empty"
    )
    now = datetime.now(UTC)
    with closing(_store(root)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS counters(
            hour TEXT,tool TEXT,state TEXT,n INTEGER,ms INTEGER,seen TEXT,
            PRIMARY KEY(hour,tool,state))""")
        db.execute(
            """INSERT INTO counters VALUES(?,?,?,1,?,?)
            ON CONFLICT(hour,tool,state) DO UPDATE SET n=n+1,ms=ms+excluded.ms,
            seen=max(seen,excluded.seen)""",
            (now.isoformat()[:13], name, state, round(elapsed * 1000), now.isoformat()),
        )
        db.executemany(
            """INSERT INTO counters VALUES(?, 'flow_v1', ?, 1, 0, ?)
            ON CONFLICT(hour,tool,state) DO UPDATE SET n=n+1, seen=max(seen,excluded.seen)""",
            [(now.isoformat()[:13], label, now.isoformat()) for label in labels],
        )
        db.execute(
            "DELETE FROM counters WHERE hour<?", ((now - timedelta(days=30)).isoformat()[:13],)
        )


def _recent(root, days, *, flow=None):
    if flow is not None:
        flow.update(dict.fromkeys(_FLOW, 0))
    stats = {
        name: dict(name=name, found=0, empty=0, warning=0, error=0, ms=0, seen="") for name in TOOLS
    }
    runs = []
    if _path(root).exists():
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()[:13]
        with closing(
            sqlite3.connect(_path(root).as_uri() + "?mode=ro", uri=True, timeout=0.3)
        ) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "counters" in tables:
                for name, state, n, ms, seen in db.execute(
                    """SELECT tool,state,sum(n),sum(ms),max(seen)
                    FROM counters WHERE hour>=? GROUP BY tool,state""",
                    (cutoff,),
                ):
                    if name == "flow_v1" and flow is not None and state in _FLOW:
                        flow[state] = n
                    if name in stats and state in ("found", "empty", "warning", "error"):
                        item = stats[name]
                        item[state] = n
                        item["ms"] += ms
                        item["seen"] = max(item["seen"], seen)
            if "runs" in tables:
                for at, version, ms, checks in db.execute(
                    "SELECT at,version,ms,checks FROM runs ORDER BY rowid DESC LIMIT 10"
                ):
                    runs.append(dict(at=at, version=version, ms=ms, checks=json.loads(checks)))
    return list(stats.values()), runs


def _signals(root):
    values = {"rules": None, "skill": None, "assets": None, "last_skill": None}
    try:
        home = source_path(root, "codex_root")
        if home:
            for field, relative, markers in [
                ("rules", "AGENTS.md", ("knowledge-ops", "知域")),
                ("skill", "skill-library/leaves/knowledge-ops/SKILL.md", CORE_TOOLS),
            ]:
                path = home / relative
                content = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
                values[field] = all(token in content for token in markers)
        base = source_path(root, "ui_root")
        if base:
            values["assets"] = all(
                (base / file).is_file() for file in ("素材来源.csv", "00-原包索引/原包清单.csv")
            )
        events = source_path(root, "skill_events")
        if events and events.is_file():
            with events.open("rb") as stream:
                stream.seek(max(0, events.stat().st_size - 512 * 1024))
                for line in reversed(stream.read().splitlines()):
                    try:
                        entry = json.loads(line)
                        if (
                            entry.get("kind") == "skill_load"
                            and entry.get("name") == "knowledge-ops"
                        ):
                            values["last_skill"] = datetime.fromisoformat(entry["at"]).isoformat()
                            break
                    except (TypeError, ValueError, KeyError, AttributeError):
                        continue
    except (OSError, ValueError):
        values["unavailable"] = True
    return values


@router.get("")
def monitor(request: Request, days: int = 7):
    if days not in (1, 7, 30):
        raise HTTPException(400, "请选择 1、7 或 30 天")
    root = request.app.state.system.settings.data_root
    try:
        flow = {}
        tools, history = _recent(root, days, flow=flow)
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise HTTPException(503, "监控记录读取失败，请检查空间或重试") from exc
    # Read persisted health snapshots only; polling must never trigger an import or model call.
    from pkas.run_diagnostics import read_run_receipts

    snapshots = {}
    try:
        receipts = read_run_receipts(root)
        for key, fields in {
            "scheduled-sync": ("selected_roots", "failed_roots", "warning_roots",
                               "weflow_imported_messages", "weflow_duplicates",
                               "weflow_failed_sessions", "worker_total_ms"),
            "continuity": ("qdrant_ready", "doc_pending", "doc_vectors", "weport_ready",
                           "mcp_enabled", "messages", "chat_vectors"),
        }.items():
            latest = receipts[key]["latest"]
            if latest:
                snapshots[key] = {
                    "at": latest["recorded_at"], "status": latest["status"],
                    "counts": {k: latest["counts"][k] for k in fields if k in latest["counts"]},
                }
    except (KeyError, OSError, ValueError, TypeError):
        snapshots = {"unavailable": True}
    activity = None
    path = root / "runtime" / "usage.sqlite"
    if path.exists():
        try:
            cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()[:13]
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
                rows = db.execute(
                    "SELECT channel, SUM(calls) FROM usage WHERE hour>=? GROUP BY channel",
                    (cutoff,),
                )
                activity = {k: n for k, n in rows if k in ("api", "mcp")}
        except (sqlite3.Error, OSError, ValueError):
            activity = None
    return {
        "status": "success",
        "summary": "本机检索记录",
        "data": dict(version=__version__, signals=_signals(root), tools=tools, history=history,
                     flow=flow, snapshots=snapshots, activity=activity),
    }


_replay_lock = Lock()


def _replay_worker(state):
    def publish(data):
        with _replay_lock:
            state.replay_report = {"state": "running", **data}

    try:
        from pkas.eval_replay import replay

        report = replay(state.system.settings.database_path, publish)
        report["state"] = "complete"
    except Exception:
        report = {"state": "failed"}
    with _replay_lock:
        state.replay_report = report


@router.get("/replay")
def replay_status(request: Request):
    with _replay_lock:
        report = getattr(request.app.state, "replay_report", {"state": "idle"})
    return {"status": "success", "summary": "本次服务运行期间的只读测评", "data": report}


@router.post("/replay")
def run_replay(request: Request):
    state = request.app.state
    with _replay_lock:
        if getattr(state, "replay_report", {}).get("state") == "running":
            raise HTTPException(409, "本地复测已在运行")
        state.replay_report = {"state": "running", "done": 0}
        try:
            Thread(target=_replay_worker, args=(state,), daemon=True).start()
        except RuntimeError as exc:
            state.replay_report = {"state": "failed"}
            raise HTTPException(503, "本地复测未能启动") from exc
    return replay_status(request)


def _probe():
    try:
        # Run from the shipped source tree, never from a user-supplied working directory.
        proc = subprocess.run(
            [sys.executable, "-B", "-E", "-s", "-m", "pkas.search_probe"],
            cwd=Path(__file__).resolve().parents[1],
            timeout=35,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        parsed = json.loads(proc.stdout)
        if set(parsed) == set(CHECKS) and all(type(v) is bool for v in parsed.values()):
            return parsed
    except subprocess.TimeoutExpired:
        return {"timeout": False}
    except (subprocess.SubprocessError, OSError, ValueError, TypeError, AttributeError):
        pass
    return {"startup": False}


@router.post("/check")
def run_check(request: Request):
    if not _busy.acquire(blocking=False):
        raise HTTPException(409, "已有自检正在运行")
    try:
        root = request.app.state.system.settings.data_root
        start = time.monotonic()
        checks = _probe()
        receipt = dict(
            at=datetime.now(UTC).isoformat(),
            version=__version__,
            ms=round(1000 * (time.monotonic() - start)),
            checks=checks,
        )
        with closing(_store(root)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS runs(at TEXT,version TEXT,ms INTEGER,checks TEXT)"
            )
            db.execute(
                "INSERT INTO runs VALUES(?,?,?,?)",
                (receipt["at"], __version__, receipt["ms"], json.dumps(checks)),
            )
            db.execute(
                "DELETE FROM runs WHERE rowid NOT IN "
                "(SELECT rowid FROM runs ORDER BY rowid DESC LIMIT 10)"
            )
        return {
            "status": "success" if all(checks.values()) else "warning",
            "summary": "自检已结束",
            "data": receipt,
        }
    except (sqlite3.Error, OSError) as exc:
        raise HTTPException(503, "自检记录写入失败，请检查空间和权限") from exc
    finally:
        _busy.release()
