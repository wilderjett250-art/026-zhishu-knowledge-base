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
MULTI_MODEL = chat_local.VERSION + "-practice-v3"
DIM = 512
VIEWS = 3


def _views(title, tags, card):
    """Three retrieval keys; neither evidence nor user feedback is synthesized."""
    return (
        "\n".join((title, card["problem"], card["observation"])),
        "\n".join((title, tags, card["method"])),
        "\n".join((title, card["check"], card["boundary"])),
    )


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
    multi = chat_local.config(root).get("practice_multiview") is True
    version = MULTI_MODEL if multi else MODEL
    db.execute(
        """DELETE FROM practice_vector AS v WHERE model<>? OR NOT EXISTS (
        SELECT 1 FROM library.practices p WHERE p.uid=v.uid AND p.digest=v.digest
        AND p.stage='published' AND p.privacy='private')""",
        (version,),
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
            if multi:
                texts.extend(_views(title, tags, card))
            else:
                texts.append(
                    "\n".join((title, card["problem"], tags, card["observation"],
                               card["method"], card["boundary"], card["check"]))
                )
        vectors = chat_local.encode(model, texts)
        if vectors.shape != (len(texts), DIM) or not np.isfinite(vectors).all():
            raise ValueError("Invalid local vectors")
        vectors = vectors.reshape(len(batch), -1)
        db.executemany(
            "INSERT INTO practice_vector VALUES(?,?,?,?)",
            [
                (r[0], r[1], version, v.astype("<f4").tobytes())
                for r, v in zip(batch, vectors, strict=True)
            ],
        )
        count += len(batch)
    return "ready", count


def rank_views(scores):
    """Original neighbours first. A reformulation is never a query on its own."""
    raw = scores[0]
    floor = max(0.55, float(raw.max()) - 0.08)
    order = np.argsort(-raw, kind="stable")
    yield from (i for i in order if raw[i] >= floor)
    if len(scores) == 1:
        return
    # Only the strongest suggestion of a second view can rescue a near miss.
    # Never import the remaining neighbours of a possibly ambiguous hint.
    hints = scores[1:]
    candidates = []
    for hint in hints:
        i = int(hint.argmax())
        if i in order[:10] and floor - 0.08 <= raw[i] < floor and hint[i] >= 0.55:
            candidates.append((raw[i] + hint[i], i))
    if candidates:
        yield max(candidates)[1]


def nearest(root, query, project=None, *, hints=()):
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
            SELECT p.uid,p.kind,v.vector,v.model FROM library.practices p
            LEFT JOIN practice_vector v ON v.uid=p.uid AND v.digest=p.digest AND v.model IN (?,?)
            WHERE p.stage='published' AND p.privacy='private' AND (? IS NULL OR p.project=?)
            ORDER BY p.uid""",
            (MULTI_MODEL, MODEL, project, project),
        ).fetchall()
    if not rows or len({r[3] for r in rows}) != 1:
        raise ValueError("Incomplete local index")
    views = VIEWS if rows[0][3] == MULTI_MODEL else 1
    if any(not r[2] or len(r[2]) != views * DIM * 4 for r in rows):
        raise ValueError("Incomplete local index")
    q = chat_local.encode(model, [query, *hints])
    matrix = np.frombuffer(b"".join(r[2] for r in rows), dtype="<f4")
    scores = (q @ matrix.reshape(-1, DIM).T).reshape(len(q), -1, views).max(axis=2)
    if not np.isfinite(scores).all():
        raise ValueError("Invalid cosine score")
    # Absolute floor + neighbourhood: do not fill up to K on unrelated queries.
    ids = {"experience": [], "solution": [], None: []}
    strong = max(0.55, float(scores[0].max()) - 0.08)
    for i in rank_views(scores):
        uid, kind, _, _ = rows[i]
        if len(ids[kind]) < 10:
            if hints and scores[0, i] < strong:
                ids["corroborated"] = uid
                continue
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
        or (request.practice_mode == "auto" and not TASK.search(request.query)
            and not getattr(request, "search_terms", None))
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
    hints = getattr(request, "search_terms", None)
    if hints:
        from pkas.query_expansion import LOCK, terms_for
        from pkas.task_context import _rank

        extra = [] if LOCK.search(request.query) else terms_for(request.query, hints)
        cards = _rank(lib, request.query, project, extra, ranked)
    else:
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
