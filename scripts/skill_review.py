"""Render a local review dossier. No database, network or approval side effects."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

CHOICES = ("keep", "revise", "skip")
MARK = "/*__BATCH__*/"


def digest(obj):
    raw = json.dumps(
        obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def required(row, fields):
    if not isinstance(row, dict) or any(
        not isinstance(row.get(k), str) or not row[k].strip() for k in fields
    ):
        raise ValueError("字段不完整")


def bundle(records):
    if not isinstance(records, dict) or set(records) != {"cards", "inventory"}:
        raise ValueError("清单格式不符")
    cards, inventory = records["cards"], records["inventory"]
    if not isinstance(cards, list) or not cards or not isinstance(inventory, list):
        raise ValueError("缺少条目或来源")
    by_name = {}
    for item in inventory:
        required(item, ("name", "group", "label", "note", "sha256", "disposition"))
        if item["name"] in by_name or not re.fullmatch("[a-f0-9]{64}", item["sha256"]):
            raise ValueError("重复来源或指纹无效")
        if type(item.get("line")) is not int or item["line"] < 1:
            raise ValueError("缺少行号")
        if item["disposition"] not in ("专业方法", "入口分流", "保留独立", "暂缓提炼"):
            raise ValueError("处置类型无效")
        by_name[item["name"]] = item
    ids, used, items = set(), set(), []
    for card in cards:
        required(card, ("id", "title", "problem", "method", "boundary", "check", "batch"))
        key = card["id"]
        if not re.fullmatch(r"K[0-9]{2,5}", key) or key in ids:
            raise ValueError("编号无效或重复")
        ids.add(key)
        names = card.get("sources")
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise ValueError("来源为空")
        if len(set(names)) != len(names) or not set(names) <= by_name.keys():
            raise ValueError("来源重复或不存在")
        if any(by_name[n]["disposition"] in ("保留独立", "暂缓提炼") for n in names):
            raise ValueError("独立或暂缓项不可作为候选")
        used.update(names)
        items.append(dict(card, revision=digest([card, [by_name[n] for n in names]])))
    if used != {n for n, s in by_name.items() if s["disposition"] in ("专业方法", "入口分流")}:
        raise ValueError("未关联的来源")
    return {"batch": digest(records), "cards": items, "inventory": inventory}


def verify(packet, decisions):
    if not isinstance(decisions, dict) or set(decisions) != {"batch", "choices"}:
        raise ValueError("审核文件格式不符")
    if decisions["batch"] != packet["batch"] or not isinstance(decisions["choices"], list):
        raise ValueError("审核批次不一致")
    versions = {c["id"]: c["revision"] for c in packet["cards"]}
    counts = dict.fromkeys(CHOICES, 0)
    for row in decisions["choices"]:
        required(row, ("id", "revision", "choice"))
        if set(row) != {"id", "revision", "choice", "note"}:
            raise ValueError("额外或缺失字段")
        if versions.pop(row["id"], None) != row["revision"]:
            raise ValueError("陈旧、重复或未知的条目")
        if (
            row["choice"] not in (*CHOICES, "pending")
            or not isinstance(row["note"], str)
            or len(row["note"].encode("utf-16-le")) > 1000
        ):
            raise ValueError("审核意见无效")
        if row["choice"] != "pending":
            counts[row["choice"]] += 1
    return dict(counts, pending=len(packet["cards"]) - sum(counts.values()))


def render(packet):
    template = Path(__file__).with_suffix(".html").read_text("utf-8")
    if template.count(MARK) != 1:
        raise ValueError("模板无效")
    raw = json.dumps(packet, ensure_ascii=True, allow_nan=False).replace("<", r"\u003c")
    return template.replace(MARK, raw)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source", type=Path)
    action = ap.add_mutually_exclusive_group(required=True)
    action.add_argument("--out", type=Path)
    action.add_argument("--check", type=Path)
    args = ap.parse_args()
    packet = bundle(json.loads(args.source.read_text("utf-8-sig")))
    if args.check:
        print(verify(packet, json.loads(args.check.read_text("utf-8-sig"))))
        return
    html = render(packet)
    with args.out.open("x", encoding="utf-8") as handle:
        handle.write(html)
    print("待审核：", len(packet["cards"]), "来源：", len(packet["inventory"]))


if __name__ == "__main__":
    main()
