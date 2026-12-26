"""Local, derived practice vectors. Never use a configured network provider here."""

from __future__ import annotations

import json
import re
from contextlib import closing
from pathlib import Path

import numpy as np

from pkas import chat_local
from pkas.practices import PracticeLibrary, practice_root

MODEL = chat_local.VERSION + "-practice-v2"
SCHEMA = """
CREATE TABLE IF NOT EXISTS practice_vector(
 uid TEXT PRIMARY KEY,digest TEXT NOT NULL,model TEXT NOT NULL,vector BLOB NOT NULL
) WITHOUT ROWID;
"""


def _model(root):
    path = chat_local.config(root).get("local_chat_model")
    return Path(path) if path else None


def refresh_vectors(db, root, has_library):
    if not has_library:
        db.execute("DELETE FROM practice_vector")
        return "no_library", 0
    db.execute(
        """DELETE FROM practice_vector AS v WHERE model<>? OR NOT EXISTS (
        SELECT 1 FROM library.practices p WHERE p.uid=v.uid AND p.digest=v.digest
        AND p.stage='published' AND p.privacy='private')""",
        (MODEL,),
    )
    model = _model(root)
    if not model:
        return "disabled", 0
    rows = db.execute("""SELECT p.uid,p.digest,p.title,p.terms,p.payload
        FROM library.practices p LEFT JOIN practice_vector v ON v.uid=p.uid
        WHERE p.stage='published' AND p.privacy='private' AND v.uid IS NULL""")
    count = 0
    while batch := rows.fetchmany(16):
        texts = []
        for _, _, title, tags, raw in batch:
            card = json.loads(raw)
            texts.append(
                "\n".join((title, card["problem"], tags, card["observation"],
                           card["method"], card["boundary"], card["check"]))
            )
        vectors = chat_local.encode(model, texts)
        if vectors.shape != (len(batch), 512) or not np.isfinite(vectors).all():
            raise ValueError("Invalid local vectors")
        db.executemany(
            "INSERT INTO practice_vector VALUES(?,?,?,?)",
            [
                (r[0], r[1], MODEL, v.astype("<f4").tobytes())
                for r, v in zip(batch, vectors, strict=True)
            ],
        )
        count += len(batch)
    return "ready", count


def nearest(root, query, project=None):
    from pkas.graph_store import _attach, _reader, graph_path

    root = practice_root(root)
    model = _model(root)
    lib = PracticeLibrary(root)
    if not model or not graph_path(root).is_file() or not lib.path.is_file():
        raise ValueError("Missing local index")
    with closing(_reader(root)) as db:
        _attach(db, lib.path, "library")
        rows = db.execute(
            """
            SELECT p.uid,p.kind,v.vector FROM library.practices p
            LEFT JOIN practice_vector v ON v.uid=p.uid AND v.digest=p.digest AND v.model=?
            WHERE p.stage='published' AND p.privacy='private' AND (? IS NULL OR p.project=?)
            ORDER BY p.uid""",
            (MODEL, project, project),
        ).fetchall()
    if not rows or any(not r[2] or len(r[2]) != 2048 for r in rows):
        raise ValueError("Incomplete local index")
    q = chat_local.encode(model, [query])[0]
    scores = np.frombuffer(b"".join(r[2] for r in rows), dtype="<f4").reshape(-1, 512) @ q
    if not np.isfinite(scores).all():
        raise ValueError("Invalid cosine score")
    # Absolute floor + neighbourhood: do not fill up to K on unrelated queries.
    cutoff = max(0.55, float(max(scores)) - 0.08)
    ids = {"experience": [], "solution": [], None: []}
    for i in np.argsort(-scores, kind="stable"):
        uid, kind, _ = rows[i]
        if scores[i] >= cutoff and len(ids[kind]) < 10:
            ids[kind].append(uid)
            ids[None].append(uid)
    return ids


TASK = re.compile(
    r"怎么|如何|排查|为什|报错|调试|验收|设计|复盘|经验|方案|优化|改进|修复|"
    r"失败|异常|故障|打不开|搜不到|看不清|不对|卡住|检查|帮我|需要|应当|避免|验证|参考"
)


def related(root, request, projects):
    if (
        request.practice_mode == "off"
        or request.scopes != ["files"]
        or request.retrieval_mode != "ab"
        or request.domain not in (None, "work")
        or request.workspace_path is not None
        or request.include_restricted
        or request.subject
        or request.claims
        or (request.practice_mode == "auto" and not TASK.search(request.query))
    ):
        return [], "not_requested"
    lib = PracticeLibrary(root)
    if not lib.path.exists():
        return [], "no_library"
    from pkas.knowledge_graph import normal, vocabulary
    from pkas.project_links import intent

    with lib._db() as db:
        labels = {
            r[0]
            for r in db.execute(
                "SELECT DISTINCT project FROM practices "
                "WHERE stage='published' AND privacy='private'"
            )
        }
    labels.update(p["project"] for p in projects if p.get("project"))
    label, _ = intent(request.query, labels, vocabulary())
    project = next((s for s in sorted(labels) if normal(s) == label), None)
    try:
        ids = nearest(root, request.query, project)
        mode = "local_hybrid"
    except Exception:
        ids = {}
        mode = "lexical_graph"
    items = []
    ranked = ids.get(None, ())
    cards = lib.search(None, request.query, project=project, vector_ids=ranked, limit=100)
    for card in cards:
        if card["privacy"] != "private" or card["feedback"]["reuse"] == "avoid":
            continue
        keys = (
            "uid",
            "kind",
            "project",
            "title",
            "problem",
            "boundary",
            "check",
            "basis",
            "feedback",
        )
        pointer = {k: card[k] for k in keys}
        pointer["semantic_match"] = card["uid"] in ranked
        if card["feedback"]["state"] == "approved":
            full = lib.detail(card["uid"])
            if not full or full["feedback"] != card["feedback"]:
                continue
            pointer["method"] = full["method"]
        items.append(pointer)
        if len(items) >= min(request.limit, 3):
            break
    return items, mode
