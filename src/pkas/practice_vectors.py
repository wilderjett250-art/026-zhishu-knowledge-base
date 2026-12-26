"""Optional *local only* embedding. SQLite alone decides visibility and versions."""

import hashlib
import sqlite3
import uuid
from urllib.parse import urlsplit

from pkas.practices import Kind, PracticeLibrary, practice_root


def _local(url):
    return urlsplit(url).hostname in {"127.0.0.1", "::1", "localhost"}


def _target(system):
    idx = system.rag.vector_index
    cfg = idx.settings
    if (
        not _local(cfg.embedding_base_url)
        or (cfg.qdrant_mode != "embedded" and not _local(cfg.qdrant_url))
        or not idx.enabled
    ):
        raise ValueError("经验向量只允许本地模型和本地 Qdrant，当前使用全文检索")
    root = practice_root(cfg.data_root).resolve()
    suffix = hashlib.sha256(
        f"{root}|{cfg.embedding_base_url}|{cfg.embedding_model}".encode()
    ).hexdigest()[:16]
    return idx, f"practices_v1_{suffix}"


def sync_practices(system):
    from pkas.graph_store import refresh
    from pkas.practice_context import _model

    root = practice_root(system.settings.data_root)
    if _model(root):
        stats = refresh(root)
        if stats["practice_vector_state"] != "ready":
            raise ValueError("Local practice vectors unavailable")
        return stats["practice_vector"]
    from qdrant_client import models

    idx, name = _target(system)
    lib = PracticeLibrary(system.settings.data_root)
    if not lib.path.exists():
        return 0
    with lib._db() as db:
        rows = db.execute(
            "SELECT uid,kind,project,title,terms,body FROM practices "
            "WHERE stage='published' AND privacy='private'"
        ).fetchall()
    client = idx._get_client()
    exists = client.collection_exists(name)
    keep = {str(uuid.uuid5(uuid.NAMESPACE_URL, r["uid"])) for r in rows}
    for start in range(0, len(rows), 16):
        batch = rows[start : start + 16]
        vectors = idx.embedding.embed(
            ["\n".join((r["title"], r["terms"], r["body"])) for r in batch]
        )
        if not exists:
            client.create_collection(
                collection_name=name,
                vectors_config=models.VectorParams(
                    size=len(vectors[0]), distance=models.Distance.COSINE
                ),
            )
            exists = True
        client.upsert(
            collection_name=name,
            wait=True,
            points=[
                models.PointStruct(
                    id=str(uuid.uuid5(uuid.NAMESPACE_URL, r["uid"])),
                    vector=v,
                    payload={"uid": r["uid"], "kind": r["kind"], "project": r["project"]},
                )
                for r, v in zip(batch, vectors, strict=True)
            ],
        )
    if exists:
        offset = None
        while True:
            points, offset = client.scroll(
                collection_name=name,
                offset=offset,
                limit=100,
                with_payload=False,
                with_vectors=False,
            )
            stale = [p.id for p in points if str(p.id) not in keep]
            if stale:
                client.delete(
                    collection_name=name,
                    points_selector=models.PointIdsList(points=stale),
                    wait=True,
                )
            if offset is None:
                break
    return len(rows)


def lookup(system, kind: Kind, query, *, project=None, limit=8, restricted=False, semantic=False):
    ids = []
    note = None
    if semantic and query.strip() and not restricted:
        try:
            from pkas.practice_context import _model, nearest

            root = practice_root(system.settings.data_root)
            if _model(root):
                ids = nearest(root, query, project)[kind]
                return PracticeLibrary(root).search(
                    kind, query, project=project, limit=limit, vector_ids=ids
                ), None
            from qdrant_client import models

            idx, name = _target(system)
            client = idx._get_client()
            if not client.collection_exists(name):
                raise ValueError("no index")
            conditions = {"kind": kind}
            if project:
                conditions["project"] = project
            hits = client.query_points(
                collection_name=name,
                query=idx.embedding.embed([query])[0],
                query_filter=models.Filter(
                    must=[
                        models.FieldCondition(key=k, match=models.MatchValue(value=v))
                        for k, v in conditions.items()
                    ]
                ),
                limit=50,
                with_payload=True,
                score_threshold=0.35,
            ).points
            ids = [p.payload["uid"] for p in hits]
        except Exception:
            note = "本地语义通道未就绪，已保留全文检索。"
    elif semantic and restricted:
        note = "含受限资料时仅用 SQLite 本地检索。"
    lib = PracticeLibrary(system.settings.data_root)
    try:
        items = lib.search(
            kind, query, project=project, limit=limit, restricted=restricted, vector_ids=ids
        )
    except sqlite3.Error as exc:
        raise ValueError("经验库读取失败，不能视为没有资料") from exc
    return items, note
