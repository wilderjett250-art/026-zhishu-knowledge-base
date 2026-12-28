"""离线同步演示。直接运行用临时库；调用 ingest 时请指定独立的演练库。"""
import hashlib
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path


def ingest(path, name, rows):
    if not isinstance(name, str) or not name.strip() or not isinstance(rows, list):
        raise ValueError("批号或输入类型无效")
    digest = hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()
    with closing(sqlite3.connect(path, isolation_level=None)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS messages("
                   "source TEXT, mid TEXT, body TEXT, PRIMARY KEY(source,mid))")
        db.execute("CREATE TABLE IF NOT EXISTS batches("
                   "name TEXT PRIMARY KEY, digest TEXT, added INTEGER)")
        old = db.execute("SELECT digest,added FROM batches WHERE name=?", (name,)).fetchone()
        if old:
            if old[0] != digest:
                raise ValueError("同批次内容不一致")
            return {"inserted": 0, "duplicates": len(rows), "replayed": True,
                    "original_inserted": old[1]}
        added = 0
        for index, row in enumerate(rows, 1):
            if not isinstance(row, list) or len(row) != 3 or not all(
                isinstance(x, str) and x.strip() for x in row
            ):
                raise ValueError(f"第 {index} 行：记录格式不正确，本批未写入")
            previous = db.execute("SELECT body FROM messages WHERE source=? AND mid=?",
                                  row[:2]).fetchone()
            if not previous:
                db.execute("INSERT INTO messages VALUES(?,?,?)", row)
                added += 1
            elif previous[0] != row[2]:
                raise ValueError(f"第 {index} 行：消息标识与已有内容冲突，本批未写入")
        db.execute("INSERT INTO batches VALUES(?,?,?)", (name, digest, added))
        return {"inserted": added, "duplicates": len(rows) - added, "replayed": False}


def receipt(path, name):
    """仅查询已提交的批次；无回执不代表可以换批号重试。"""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        row = db.execute("SELECT added FROM batches WHERE name=?", (name,)).fetchone()
        return None if row is None else {"original_inserted": row[0]}


if __name__ == "__main__":
    records = [["会议", "1", "收到"], ["会议", "1", "收到"], ["会议", "2", "收到"]]
    with tempfile.TemporaryDirectory() as demo:
        path = Path(demo) / "demo.db"
        for label in ("首次写入", "同批重放"):
            print(label, ingest(path, "demo", records))

        print("回执复查", receipt(path, "demo"))
