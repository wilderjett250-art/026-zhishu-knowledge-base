"""Local, read-only Skill -> published method pointers. No model or catalog startup."""

import argparse
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

PROJECT = "Skill 专业方法"
KEY = re.compile(r"K[0-9]{2,5}")


def _snapshot(root):
    # Keep the lookup usable without importing the desktop host or the embedding stack.
    folder = root.absolute() / "practices"
    path = folder / "library.sqlite"
    if str(path).startswith(("//", "\\\\")):
        raise ValueError("需要本机路径")
    if folder.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError("方法库不可用")
    if path.resolve() != path:
        raise ValueError("必须选择本机原始路径")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        return db.execute(
            """SELECT p.uid,p.title,p.digest,p.payload,o.state,o.scope
               FROM practices p LEFT JOIN practice_opinion o
                 ON o.uid=p.uid AND o.digest=p.digest
               WHERE p.kind='solution' AND p.project=? AND p.stage='published'
                 AND p.privacy='private' AND p.reviewed IS NOT NULL
               ORDER BY p.id""",
            (PROJECT,),
        ).fetchall()


def lookup(root, *, skill=None, method=None):
    names = [] if skill is None else ([skill] if isinstance(skill, str) else list(skill))
    if not names and method is None:
        raise ValueError("缺少查询条件")
    if len(names) > 5 or any(not re.fullmatch(r"[^\W_][\w.:-]{0,127}", n) for n in names):
        raise ValueError("Skill 名称无效")
    if method is not None and not KEY.fullmatch(method):
        raise ValueError("编号无效")
    result = []
    for row in _snapshot(root):
        item = json.loads(row["payload"])
        tags = item.get("tags", [])
        if len(tags) < 3 or not KEY.fullmatch(tags[0]):
            continue
        key = tags[0]
        matched = [name for name in dict.fromkeys(names) if name in tags[2:]]
        if (method and key != method) or (names and not matched):
            continue
        if (
            hashlib.sha256(row["payload"].encode()).hexdigest() != row["digest"]
            or item["title"] != row["title"]
            or item["project"] != PROJECT
            or item["privacy"] != "private"
            or item["basis"] != "reference"
            or not item["version"].startswith(key + "-")
        ):
            raise ValueError("方法元数据不一致")
        state = row["state"] or "unknown"
        if state not in {"unknown", "partial", "approved"}:
            continue
        pointer = dict(
            id=key,
            uid=row["uid"],
            title=row["title"],
            version=item["version"],
            feedback=state,
            boundary=item["boundary"],
            check=item["check"],
        )
        if len(names) > 1:
            pointer["skills"] = matched
        if state == "partial":
            pointer["scope"] = row["scope"]
        if state == "approved":
            pointer["method"] = item["method"]
        result.append(pointer)
    if len({r["id"] for r in result}) != len(result):
        raise ValueError("方法编号存在冲突")
    if len(names) > 1:
        result.sort(key=lambda r: names.index(r["skills"][0]))
    return result


def supplement(root, skills, existing):
    """Return only additions; never displace or re-emit an existing MCP hit."""
    if len(existing) > 5 or len(set(existing)) != len(existing):
        raise ValueError("需要不超过五个不同编号")
    if not skills or any(not KEY.fullmatch(key) for key in existing):
        raise ValueError("缺少 Skill 或已有编号无效")
    if len(existing) == 5:
        return []
    extra = lookup(root, skill=skills)
    return [item for item in extra if item["id"] not in existing][: 5 - len(existing)]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1] / "data")
    ap.add_argument("--skill", action="append", help="已选 Skill 的精确名称，最多五个")
    ap.add_argument("--method", help="方法编号；与 --skill 同用时取交集")
    ap.add_argument("--after", nargs="*", help="已有 MCP 方法编号；仅补足五条以内的空位")
    args = ap.parse_args()
    try:
        if args.after is None:
            rows = lookup(args.root, skill=args.skill, method=args.method)
        elif args.method is None:
            rows = supplement(args.root, args.skill, args.after)
        else:
            ap.error("--after 与 --method 不可同时使用")
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
        ap.error("本机方法库或查询条件无效，不能据此断定没有方法。")
    print(json.dumps({"references": rows}, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
