"""Bounded, extractive chat index. No online loader; never embed raw chats remotely."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path

import numpy as np

from pkas.weport_local import TRANSPORT

FILES = {
    "model_quantized.onnx": "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc",
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
}
VERSION = "bge-small-zh-v1.5-75c43b0-extract-v1"


def config(root: Path) -> dict:
    path = root / "config/continuity.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf8"))
    if data.get("version") != 1:
        raise ValueError("Unknown continuity version")
    return data if data.get("enabled") is True else {}


@lru_cache(maxsize=1)
def _engine(model: Path):
    import onnxruntime as ort
    from tokenizers import Tokenizer

    if not model.is_absolute() or str(model).startswith("\\\\"):
        raise ValueError("Expected local model")
    for name, expected in FILES.items():
        with (model / name).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError("Unexpected local model")
    opt = ort.SessionOptions()
    opt.intra_op_num_threads = 2
    opt.inter_op_num_threads = 1
    ort.disable_telemetry_events()
    encoder = ort.InferenceSession(
        str(model / "model_quantized.onnx"), opt, providers=["CPUExecutionProvider"]
    )
    tok = Tokenizer.from_file(str(model / "tokenizer.json"))
    tok.enable_truncation(max_length=256)
    tok.enable_padding()
    return tok, encoder


def encode(model, texts):
    tok, encoder = _engine(model)
    tokens = tok.encode_batch(texts)
    inputs = {
        name: np.asarray([getattr(row, field) for row in tokens], dtype=np.int64)
        for name, field in (
            ("input_ids", "ids"),
            ("token_type_ids", "type_ids"),
            ("attention_mask", "attention_mask"),
        )
    }
    cls = encoder.run(["last_hidden_state"], inputs)[0][:, 0, :]
    return cls / np.maximum(np.linalg.norm(cls, axis=1, keepdims=True), 1e-9)


def _conversations(db, state):
    if not (
        state
        and state.get("enabled") is True
        and state.get("provider") == "weport"
        and state.get("transport") == TRANSPORT
        and state.get("privacy") == "restricted"
        and state.get("account_id")
    ):
        return {}
    allowed = set(state["session_ids"])
    # Historical XLSX imports may omit the owner. A matching self message
    # corroborates the registered account, but a shared contact alone cannot.
    return {
        row[0]: row[1]
        for row in db.execute(
            """WITH owners AS MATERIALIZED (
                   SELECT conversation_id FROM customer_messages NOT INDEXED
                   WHERE is_self=1 GROUP BY conversation_id
                   HAVING min(sender_platform_id IS :owner)=1
               )
               SELECT c.id,c.platform_id FROM customer_conversations c
               WHERE c.platform='wechat' AND c.privacy='restricted'
               AND c.conversation_type IN ('private','group')
               AND (c.owner_platform_id=:owner OR (c.owner_platform_id IS NULL
                    AND c.id IN (SELECT conversation_id FROM owners)))""",
            {"owner": state["account_id"]},
        )
        if row[1] in allowed
    }


def _extract(db, cid):
    # Only read a bounded window. Return selected source IDs with the actual extracts.
    rows = db.execute(
        """SELECT id,sent_at,substr(content,1,120),message_type FROM customer_messages
           WHERE conversation_id=? AND privacy='restricted'
           ORDER BY sent_at DESC, id DESC LIMIT 32""",
        (cid,),
    )
    selected = {}
    for mid, stamp, body, kind in rows:
        if kind not in ("文本消息", "引用消息"):
            continue
        line = " ".join((body or "").split())[:58]
        if len(line) >= 2:
            selected.setdefault(line, (mid, stamp))
        if len(selected) == 4:
            break
    if not selected:
        return None
    text = "\n".join(reversed(selected))
    ids = [v[0] for v in reversed(selected.values())]
    digest = hashlib.sha256(json.dumps([VERSION, cid, text, ids]).encode()).hexdigest()
    return digest, text, ids, max(v[1] for v in selected.values())


def _path(system):
    return system.settings.data_root / "index" / "chat-local.sqlite"


def refresh(system, state, model):
    with system.database.connect() as db:
        samples = {cid: item for cid in _conversations(db, state) if (item := _extract(db, cid))}
    if not samples:
        raise ValueError("No authorized chat samples")
    with closing(sqlite3.connect(_path(system), timeout=10)) as cache:
        cache.execute(
            """CREATE TABLE IF NOT EXISTS recent(
               cid TEXT PRIMARY KEY, digest TEXT NOT NULL, vec BLOB NOT NULL)"""
        )
        known = dict(cache.execute("SELECT cid,digest FROM recent"))
        changed = [cid for cid, item in samples.items() if known.get(cid) != item[0]]
        updates = []
        for i in range(0, len(changed), 8):
            batch = changed[i : i + 8]
            vectors = encode(model, [samples[c][1] for c in batch])
            for cid, vector in zip(batch, vectors, strict=True):
                arr = np.asarray(vector, dtype="<f4")
                if arr.shape != (512,) or not np.isfinite(arr).all():
                    raise ValueError("Invalid local vector")
                updates.append((cid, samples[cid][0], arr.tobytes()))
        with cache:
            cache.executemany("INSERT OR REPLACE INTO recent VALUES(?,?,?)", updates)
            cache.executemany(
                "DELETE FROM recent WHERE cid=?", [(c,) for c in known.keys() - samples.keys()]
            )
        return {"chat_vectors": len(samples), "changed": len(changed)}


def search(system, state, model, query, limit):
    with system.database.connect() as db:
        allowed = _conversations(db, state)
        if not allowed:
            return []
        uri = _path(system).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as cache:
            entries = [
                r for r in cache.execute("SELECT cid,digest,vec FROM recent") if r[0] in allowed
            ]
        if not entries:
            return []
        vector = np.asarray(encode(model, [query])[0], dtype="<f4")
        scores = np.vstack([np.frombuffer(r[2], dtype="<f4") for r in entries]) @ vector
        results = []
        for i in np.argsort(-scores):
            cid, digest, _ = entries[i]
            row = _extract(db, cid)
            if not row or row[0] != digest:
                continue
            results.append(
                {
                    "conversation_id": cid,
                    "source_message_ids": row[2],
                    "source_type": "wechat-summary",
                    "privacy": "restricted",
                    "title": "微信近期摘录",
                    "text_content": row[1],
                    "snippet": row[1],
                    "last_message_at": row[3],
                    "score": float(scores[i]),
                    "locator": f"wechat-summary://{cid}/recent",
                    "evidence_status": "candidate",
                }
            )
            if len(results) >= limit:
                break
        return results
