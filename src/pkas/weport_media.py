"""Match verified local Weport images to restricted messages, without copying them."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook

from pkas.weport_inbox import JOURNAL_NAME, _checked_path, _local_absolute
from pkas.weport_local import _require

INDEX = "weport-media.sqlite"


def _verified(path, record):
    size = _checked_path(path).st_size
    _require(0 < size <= 210 * 1024**2 and size == record["bytes"])
    with path.open("rb") as stream:
        _require(hashlib.file_digest(stream, "sha256").hexdigest() == record["sha256"])


def _workbook_images(path):
    book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    try:
        cols = {}
        for row in book.active.values:
            if not cols:
                if "发送者微信ID" in row and "时间" in row:
                    cols = {
                        name: row.index(name)
                        for name in ("时间", "发送者微信ID", "消息类型", "内容")
                    }
                continue
            if row[cols["消息类型"]] != "图片消息":
                continue
            stamp = datetime.fromisoformat(str(row[cols["时间"]]))
            yield (
                str(row[cols["发送者微信ID"]]),
                int(stamp.timestamp()),
                str(row[cols["内容"]]).replace("\\", "/"),
            )
        _require(bool(cols))
    finally:
        book.close()


def _messages(db, data, lower, upper):
    available = defaultdict(list)
    hashes = {}
    rows = db.execute(
        """
        SELECT c.platform_id,m.sender_platform_id,m.sent_at,m.id,m.platform_message_id,
               s.vault_path
        FROM customer_messages m JOIN customer_conversations c ON c.id=m.conversation_id
        JOIN connector_snapshots s ON m.snapshot_id=s.id
        WHERE c.platform='wechat' AND m.privacy='restricted' AND m.message_type='图片消息'
              AND m.sent_at BETWEEN ? AND ?
    """,
        (lower, upper),
    )
    raw = data / "raw/weflow/sha256"
    for sid, sender, ts, mid, pid, vault in rows:
        path = Path(vault)
        if (
            pid
            and path.is_relative_to(raw)
            and ".." not in path.parts
            and re.fullmatch("[0-9a-f]{64}\\.json", path.name)
            and path not in hashes
        ):
            _require(_checked_path(path).st_size <= 64 * 1024**2)
            buf = path.read_bytes()
            _require(hashlib.sha256(buf).hexdigest() == path.stem)
            hashes[path] = {
                m.get("platformMessageId"): m.get("imageMd5")
                for m in json.loads(buf)["messages"]
                if "imageMd5" in m
            }
        digest = hashes.get(path, {}).get(pid)
        available[sid, sender, ts].append((mid, digest))
    return available


def _candidates(rows, paths):
    # Never infer ordering for bursts; also allow one image sent several times.
    distinct = set(paths)
    for mid, digest in rows:
        matches = [p for p in distinct if digest and digest in p.name.lower()]
        if len(matches) == 1:
            yield mid, matches[0]
        elif len(distinct) == 1 and len(rows) == len(paths):
            yield mid, next(iter(distinct))


def collect(db, data, root, lower, upper):
    _checked_path(root, directory=True)
    ledger = root / JOURNAL_NAME
    _require(_checked_path(ledger).st_size < 32 * 1024**2)
    wanted = _messages(db, data, lower, upper)
    stats = Counter(messages=sum(map(len, wanted.values())))
    linked = {}
    blobs = {}
    known = {k[0] for k in wanted}
    for line in ledger.read_text(encoding="utf-8-sig").splitlines():
        record = json.loads(line)
        sid = record["sessionId"]
        if sid not in known or not record.get("mediaHashes"):
            continue
        path = _local_absolute(record["outputPath"])
        _require(
            _local_absolute(record["outputRoot"]) == root
            and path.parent == root
            and path.suffix.lower() == ".xlsx"
            and record["artifact"].startswith("excel#")
            and record["chunkStart"] == lower
        )
        _verified(path, record)
        media = {entry["path"].replace("\\", "/"): entry for entry in record["mediaHashes"]}
        keys = defaultdict(list)
        for sender, stamp, rel in _workbook_images(path):
            key = sid, sender, stamp
            if key not in wanted or rel not in media:
                continue
            pic = Path(rel)
            _require(
                not pic.drive
                and not pic.root
                and ".." not in pic.parts
                and ":" not in rel
                and pic.parts[0] == "media"
            )
            if pic.suffix.lower() not in {
                ".jpg",
                ".jpeg",
                ".png",
                ".webp",
                ".gif",
                ".bmp",
                ".heic",
            }:
                stats["unsupported"] += 1
                continue
            _verified(root / pic, media[rel])
            keys[key].append(pic)
        for key, pics in keys.items():
            for mid, pic in _candidates(wanted[key], pics):
                digest = media[pic.as_posix()]["sha256"]
                _require(mid not in linked or linked[mid] == digest)
                linked[mid] = digest
                blobs.setdefault(digest, str(root / pic))
    stats.update(
        linked=len(linked), unique_files=len(blobs), unmatched=stats["messages"] - len(linked)
    )
    return stats, linked, blobs


def publish(directory, linked, blobs):
    """Publish the first verified index. No automatic replacement or deletion."""
    stage = directory / "weport-media.staging"
    target = directory / INDEX
    _checked_path(directory, directory=True)
    _require(linked and not target.exists() and not target.is_symlink())
    stage.touch(exist_ok=False)
    with closing(sqlite3.connect(stage)) as db:
        with db:
            db.execute("CREATE TABLE images (digest TEXT PRIMARY KEY,path TEXT NOT NULL)")
            db.execute("CREATE TABLE links (mid TEXT PRIMARY KEY,digest TEXT NOT NULL)")
            db.executemany("INSERT INTO images VALUES(?,?)", blobs.items())
            db.executemany("INSERT INTO links VALUES(?,?)", linked.items())
        _require(db.execute("PRAGMA quick_check").fetchone()[0] == "ok")
        _require(
            dict(db.execute("SELECT mid,path FROM links JOIN images USING(digest)"))
            == {mid: blobs[digest] for mid, digest in linked.items()}
        )
    target.hardlink_to(stage)
    stage.unlink()


def attach(directory, hits):
    """Called after restricted visibility checks. An absent optional index is normal."""
    index = directory / INDEX
    rows = [
        m
        for h in hits
        for m in h.get("context_messages", [])
        if m.get("message_type") == "图片消息" and m.get("privacy") == "restricted"
    ]
    if not rows or not index.is_file():
        return
    _checked_path(index)
    ids = list({m["message_id"] for m in rows})
    params = ",".join("?" for _ in ids)
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        paths = {
            mid: (digest, path)
            for mid, digest, path in db.execute(
                "SELECT mid,digest,path FROM links JOIN images USING(digest) "
                f"WHERE mid IN ({params})",
                ids,
            )
        }
    for row in rows:
        if row["message_id"] in paths:
            digest, value = paths[row["message_id"]]
            p = _local_absolute(value)
            _checked_path(p)
            row["local_image"] = {"path": value, "sha256": digest, "quality": "local_available"}


def main():
    from pkas.config import Settings

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, action="append")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        settings = Settings(_env_file=None)
        start, end = map(datetime.fromisoformat, (args.start, args.end))
        _require(start.tzinfo and end.tzinfo and 0 < start.timestamp() <= end.timestamp())
        linked, blobs = {}, {}
        with closing(sqlite3.connect(settings.database_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            for folder in args.root:
                stats, matches, files = collect(
                    db,
                    settings.data_root,
                    _local_absolute(folder),
                    int(start.timestamp()),
                    int(end.timestamp()),
                )
                for mid, digest in matches.items():
                    _require(linked.setdefault(mid, digest) == digest)
                    blobs.setdefault(digest, files[digest])
        stats["linked"] = len(linked)
        stats["unique_files"] = len(blobs)
        stats["unmatched"] = stats["messages"] - len(linked)
        if args.apply:
            publish(settings.database_path.parent, linked, blobs)
        print(json.dumps(dict(stats) | {"published": args.apply}))
    except Exception as exc:
        print(json.dumps({"stopped": type(exc).__name__}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
