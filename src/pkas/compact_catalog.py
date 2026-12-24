"""Explicit migration. Read both inventories read-only. Never delete the original."""

from __future__ import annotations

import argparse
import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from pkas.local_lock import WindowsFileLock


def selected_path(root: Path) -> Path:
    home = root / "machine-catalog"
    if (home / "live.json").exists():
        return home / "selected.sqlite"
    return home / "catalog.sqlite"


def migrate(root: Path) -> dict:
    home = root / "machine-catalog"
    source = home / "catalog.sqlite"
    ledger = root / "catalog-classification/ledger.sqlite"
    selected = home / "selected.sqlite"
    config = home / "live.json"
    if not source.is_file() or not ledger.is_file():
        raise ValueError("需要原目录与既有分类台账")
    with WindowsFileLock(home / "migration.lock"):
        if selected.exists() or config.exists():
            raise ValueError("目标已存在，禁止覆盖")
        pending = home / (uuid.uuid4().hex + ".partial")
        with closing(sqlite3.connect(pending, uri=True)) as db:
            db.execute("PRAGMA temp_store=MEMORY")
            for name, path in [("old", source), ("ledger", ledger)]:
                db.execute(f"ATTACH DATABASE ? AS {name}", (path.as_uri() + "?mode=ro",))
            with db:
                db.execute("BEGIN")
                newest = db.execute(
                    "SELECT id,state FROM old.jobs ORDER BY started_at DESC LIMIT 1"
                ).fetchone()
                if not newest or newest[1] != "completed":
                    raise ValueError("目录任务未完成")
                roots = [
                    r[0]
                    for r in db.execute(
                        "SELECT root_path FROM old.scopes WHERE job_id=? AND state='done'",
                        (newest[0],),
                    )
                ]
                if not roots:
                    raise ValueError("未找到确认过的范围")
                db.execute("CREATE TEMP TABLE wanted(id INTEGER PRIMARY KEY)")
                for table in ("entries", "auto_candidates", "local_preflight", "history"):
                    db.execute(
                        f"INSERT OR IGNORE INTO wanted SELECT catalog_file_id FROM ledger.{table}"
                    )
                db.execute("""CREATE TABLE files(
                    id INTEGER PRIMARY KEY,scope_path TEXT,path TEXT,top_group TEXT,name TEXT,
                    extension TEXT,category TEXT,byte_size INTEGER,modified_ns INTEGER,state TEXT
                )""")
                db.execute("""INSERT INTO main.files
                    SELECT f.id,f.scope_path,f.path,f.top_group,f.name,f.extension,
                           f.category,f.byte_size,f.modified_ns,f.state
                    FROM wanted w CROSS JOIN old.files f ON w.id=f.id""")
                total = db.execute("SELECT count(*) FROM main.files").fetchone()[0]
                if total != db.execute("SELECT count(*) FROM wanted").fetchone()[0]:
                    raise ValueError("分类记录缺失源路径，保留原库")
                db.execute("CREATE INDEX main.by_extension ON files(extension,state)")
                db.execute("CREATE INDEX main.by_group ON files(scope_path,top_group)")
                db.execute(
                    "CREATE TABLE jobs AS SELECT id,state,started_at FROM old.jobs WHERE id=?",
                    (newest[0],),
                )
                db.execute(
                    "CREATE TABLE scopes AS SELECT ? AS job_id,scope_path AS root_path,"
                    "count(*) AS files_seen FROM main.files WHERE state='active' "
                    "GROUP BY scope_path",
                    (newest[0],),
                )
            if db.execute("PRAGMA main.quick_check").fetchall() != [("ok",)]:
                raise ValueError("分类路径核验失败")
        pending.rename(selected)
        payload = {"version": 1, "roots": roots, "retained": total}
        pending.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        pending.rename(config)
        return {"retained": total, "approved": len(roots), "bytes": selected.stat().st_size}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--prepare", action="store_true", required=True)
    print(migrate(parser.parse_args().data_root.resolve(strict=True)))
