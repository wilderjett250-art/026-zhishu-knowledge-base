"""A small, live rule-to-source graph. No prompt storage or remote inference."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing

from pkas.practices import PracticeLibrary, opinion_reader
from pkas.transfer_rules import FACETS, OPERATIONS, RULES, SUPPORT

METHODS = "Skill 专业方法"
# These describe the *target* medium, not the source's topic.
MEDIA = {
    "visual": ("视觉表达", "画面|界面|页面|网页|屏幕|面板|菜单|交互|图标|色彩|视觉"),
    "media": ("影音", "音频|录屏|剪辑|视频|镜头|影片|短片|字幕|旁白|配音"),
    "writing": ("文本", "文体|写作|报告|文档|论文|稿件|文章|简历|标题|教程|问答"),
    "data": ("数据", "数据|索引|表格|记录|统计|报表|表单|清单|账单|excel|数据库"),
    "engineering": ("工程", "代码|构建|开发|升级|接口|服务|软件|安装|请求|程序|部署"),
}


def domain(text):
    scores = {k: len(_terms(rx, text)) for k, (_, rx) in MEDIA.items()}
    top = max(scores.values())
    if not top or list(scores.values()).count(top) != 1:
        return "other"
    return max(scores, key=scores.get)


def _eligible(lib):
    """Only intentionally published professional references, never inferred preferences."""
    with lib._db() as db:
        db.execute("BEGIN")
        opinion = opinion_reader(db)
        for row in db.execute(
            "SELECT * FROM practices WHERE project=? AND kind='solution' "
            "AND stage='published' AND reviewed IS NOT NULL AND privacy='private' ORDER BY uid",
            (METHODS,),
        ):
            item = lib._card(row, opinion, detail=True)
            if (
                item["basis"] == "reference"
                and item["feedback"]["state"] in ("unknown", "approved")
                and item["version"]
                and len(item["tags"]) >= 3
            ):
                yield item, row["digest"]


def material(card):
    return " ".join(card[k] for k in ("title", "problem", "method", "check"))


def _fingerprint(rule, supports):
    elements = [
        vars(rule),
        OPERATIONS[rule.name],
        FACETS,
        MEDIA,
        sorted((c["uid"], d) for c, d in supports),
    ]
    return hashlib.sha256(json.dumps(elements, sort_keys=True).encode()).hexdigest()[:20]


def _store(lib):
    return lib.path.with_name("transfer-observations.sqlite")


def _db(lib, write=False):
    path = _store(lib)
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Unsafe observation path")
    return sqlite3.connect(
        path.as_uri() + ("?mode=rwc" if write else "?mode=ro"), uri=True, timeout=1
    )


def counts(lib, fingerprint, medium):
    if not _store(lib).is_file():
        return {}
    with closing(_db(lib)) as db:
        return dict(
            db.execute(
                "SELECT verdict,count(*) FROM events "
                "WHERE revision=? AND medium=? GROUP BY verdict",
                (fingerprint, medium),
            )
        )


def _links(pool, rule):
    return [
        (card, digest)
        for card, digest in pool
        if _cues(rule, material(card)) and re.search(OPERATIONS[rule.name], card["method"])
    ]


def _facets(card):
    text = card["method"] + " " + card["check"]
    return {name for name, pattern in FACETS.items() if re.search(pattern, text)}


def corroborated(links):
    return len({c["tags"][2] for c, _ in links}) >= 2


def record(lib, name, revision, medium, verdict, receipt):
    rule = next((r for r in RULES if r.name == name), None)
    if (
        not rule
        or medium not in (*MEDIA, "other")
        or verdict not in (
            "pass", "fail", "withdraw", "gain", "regression", "both_pass", "both_fail"
        )
        or not re.fullmatch("[a-f0-9]{64}", receipt)
        or not lib.path.is_file()
    ):
        raise ValueError("Invalid observation")
    links = _links(_eligible(lib), rule)
    if not corroborated(links) or revision != _fingerprint(rule, links):
        raise ValueError("Stale references")
    with closing(_db(lib, True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS events (
            revision TEXT, medium TEXT, receipt TEXT, verdict TEXT,
            PRIMARY KEY(revision, medium, receipt))""")
        if verdict == "withdraw":
            db.execute(
                "DELETE FROM events WHERE revision=? AND medium=? AND receipt=?",
                (revision, medium, receipt),
            )
        else:
            previous = db.execute(
                "SELECT verdict FROM events WHERE revision=? AND medium=? AND receipt=?",
                (revision, medium, receipt),
            ).fetchone()
            if previous and previous[0] != verdict:
                raise ValueError("Withdraw the old receipt first")
            db.execute(
                "INSERT OR IGNORE INTO events VALUES(?,?,?,?)",
                (revision, medium, receipt, verdict),
            )
    return counts(lib, revision, medium)


def _terms(pattern, text):
    return {s.casefold() for s in re.findall(pattern, text, re.I)}


def _cues(rule, text):
    left = _terms(rule.subject, text)
    right = _terms(rule.relation, text)
    return left | right if left and right and len(left | right) > 1 else set()


def _target(rule, text):
    """Don't join different requests, borrow a negated role or use one token twice."""
    if re.search(rule.exception, text, re.I):
        return set()
    excluded = r"(?:不涉及|不考虑|无需|不讨论|不使用|禁止|忽略|排除)\s*(?:使用|考虑|判断)?"
    if re.search(excluded + f"(?:{rule.subject}|{rule.relation})", text, re.I):
        return set()
    matches = []
    for clause in re.split(r"[。！？!?;；\r\n]+", text):
        cues = _cues(rule, clause)
        if cues and any(
            a.end() <= b.start() or b.end() <= a.start()
            for a in re.finditer(rule.subject, clause, re.I)
            for b in re.finditer(rule.relation, clause, re.I)
        ):
            matches.append(cues)
    return max(matches, key=len, default=set())


def bridge(lib: PracticeLibrary, query, project, ranked):
    """Transfer only a common constraint. Never inherit the donor's implementation."""
    if not ranked or project not in (None, METHODS):
        return ranked, {}
    candidates = []
    for rule in RULES:
        cues = _target(rule, query)
        if cues:
            candidates.append((rule, cues))
    if not candidates:
        return ranked, {}

    medium = domain(query)
    if medium == "other":
        return ranked, {}
    pool = list(_eligible(lib))
    prior = {c["uid"]: i for i, c in enumerate(ranked)}
    best = None
    for rule, cues in candidates:
        links = _links(pool, rule)
        if not corroborated(links):
            continue
        version = _fingerprint(rule, links)
        try:
            history = counts(lib, version, medium)
        except (sqlite3.Error, OSError, ValueError):
            # An unreadable veto must not become an implicit permission to transfer.
            return ranked, {}
        if any(history.get(key) for key in ("fail", "regression", "both_fail")):
            continue

        def priority(item, cues=cues, rule=rule):
            card = item[0]
            return (prior.get(card["uid"], 200), -len(cues & _cues(rule, material(card))))

        links.sort(key=priority)
        pair = next(
            (
                (a, b)
                for i, (a, _) in enumerate(links)
                if a["uid"] in prior
                for b, _ in links[i + 1 :]
                if a["tags"][2] != b["tags"][2]
                and SUPPORT[rule.name] & _facets(a) & _facets(b)
            ),
            None,
        )
        if not pair:
            continue
        donor, second = pair
        weight = len(cues) + 1 / (1 + prior.get(donor["uid"], 200))
        if best is None or weight > best[0]:
            best = weight, rule, version, donor, second, history
    if best is None:
        return ranked, {}
    _, rule, revision, donor, other, history = best
    transfer = {
        "principle": rule.name,
        "revision": revision,
        "target": medium,
        "apply": rule.invariant,
        "except": rule.limit,
        "shared": sorted(SUPPORT[rule.name] & _facets(donor) & _facets(other)),
        "sources": [c["uid"] for c in (donor, other)],
        "outcomes": history,
    }
    return ranked, {donor["uid"]: transfer}
