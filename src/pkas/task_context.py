"""Small, read-only context packs. No remote model, user writes or prompt capture."""

import json
import re

from pkas.practice_context import nearest
from pkas.practices import PracticeLibrary
from pkas.query_expansion import alternatives, routes, terms_for
from pkas.transfer import bridge


def _size(obj):
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _rank(lib, query, project, expansions, ids, corroborated=None):
    scores, cards = {}, {}
    for i, text in enumerate([query, *expansions]):
        hits = lib.search(None, text, project=project, limit=20, vector_ids=ids if not i else ())
        for rank, item in enumerate(hits, 1):
            if item["feedback"]["reuse"] == "avoid":
                continue
            uid = item["uid"]
            cards[uid] = item
            scores[uid] = scores.get(uid, 0) + (1.1 if i else 1.0) / (5 + rank)
    # Reinforce an already retrieved result; never inject a hint-only card
    # into the original ranking or award its neighbours duplicate votes.
    if corroborated in scores:
        scores[corroborated] += 1 / 6
    return [cards[uid] for uid in sorted(cards, key=scores.get, reverse=True)]


def prepare(root, query, *, project=None, budget_chars=2400, semantic=True, limit=5,
            search_terms=None, include_transfer=False, review_only=False, method_uid=None):
    query = query.strip()
    if not query or len(query) > 500 or "\x00" in query or not 800 <= budget_chars <= 5000:
        raise ValueError("invalid task or budget")
    if project is not None and (not project.strip() or len(project) > 100):
        raise ValueError("invalid project")
    if not 1 <= limit <= 6:
        raise ValueError("invalid limit")
    if method_uid is not None and (
        not method_uid.strip() or len(method_uid) > 100 or review_only or include_transfer
    ):
        raise ValueError("select a method separately from transfer")
    lib = PracticeLibrary(root)
    hints = terms_for(query, search_terms)
    expansions = list(dict.fromkeys([*routes(query), *hints]))
    pack = dict(terms=expansions, mode="lexical_graph", skills=[], items=[], omitted=False)
    if method_uid:
        pack["method_status"] = "not_selected"
    if not lib.path.is_file():
        pack["mode"] = "no_library"
        if review_only:
            pack.update(terms=[], review_status="unavailable")
        return pack
    ids = ()
    corroborated = None
    if semantic:
        try:
            opts = {"hints": hints} if hints else {}
            candidates = nearest(root, query, project, **opts)
            ids = candidates[None]
            corroborated = candidates.get("corroborated")
            pack["mode"] = "local_hybrid"
        except Exception:
            # Optional ONNX providers may raise backend-specific exceptions.
            pack["mode"] = "lexical_fallback"
    seen = set()
    counts = {"solution": 0, "experience": 0}
    ranked = _rank(lib, query, project, expansions, ids, corroborated)
    if not ranked:
        retry = [t for t in alternatives(query) if t not in expansions]
        if retry:
            pack["terms"] = [*expansions, *retry]
            ranked = _rank(lib, query, project, retry, ())
    for item in ranked:
        if len(pack["items"]) >= limit:
            pack["omitted"] = True
            break
        kind = item["kind"]
        identity = (item["project"], item["title"].casefold())
        if identity in seen:
            continue
        if counts[kind] >= (2 if kind == "experience" else 4):
            pack["omitted"] = True
            continue
        # Recheck the live revision after fusing separate read snapshots.
        full = lib.detail(item["uid"])
        if not full or full["feedback"] != item["feedback"]:
            continue
        card = {k: item[k] for k in ("uid", "kind", "project", "title", "version", "basis",
                                    "boundary", "check")}
        opinion = item["feedback"]
        card["reuse"] = opinion["reuse"]
        if opinion["scope"]:
            card["scope"] = opinion["scope"]
        if opinion["state"] == "approved" and len(full["method"]) <= 320:
            card["method"] = full["method"]
        tags = item["tags"]
        skills = list(pack["skills"])
        if (item["project"] == "Skill 专业方法" and kind == "solution"
                and item["basis"] == "reference" and item["reviewed"] and tags
                and re.fullmatch(r"K[0-9]{2,5}", tags[0])
                and item["version"].startswith(tags[0] + "-")
                and opinion["state"] != "partial"):
            card["key"] = tags[0]
            for name in tags[2:]:
                if len(skills) < 3 and name not in skills and re.fullmatch(r"[\w.:-]+", name):
                    skills.append(name)
                    break
        trial = dict(pack, items=[*pack["items"], card], skills=skills)
        if _size(trial) > budget_chars:
            pack["omitted"] = True
            continue
        pack = trial
        seen.add(identity)
        counts[kind] += 1
    # Explicitly request at most one complete method. Never displace a selected
    # card, lend an approval, or fetch a UID outside this visible result set.
    if method_uid:
        for i, card in enumerate(pack["items"]):
            if method_uid != card["uid"] and not (method_uid == "first" and i == 0):
                continue
            if not card.get("key") or card["reuse"] == "scope_only":
                break
            full = lib.detail(card["uid"])
            if (not full or full["version"] != card["version"]
                    or full["feedback"]["reuse"] != card["reuse"]):
                break
            trial = [*pack["items"]]
            trial[i] = dict(card, method=full["method"])
            rich = dict(pack, items=trial, method_status="included")
            if _size(rich) <= budget_chars:
                return rich
            pack.update(method_status="budget", omitted=True)
            break
        return pack
    # Budget direct evidence first. An optional hint must never displace it.
    if review_only is True:
        # The review has its own response budget, but exactly the same anchors.
        _, extra = bridge(lib, query, project, pack["items"])
        result = dict(mode=pack["mode"], terms=[], skills=[], items=[],
                      omitted=False, review_status="abstain")
        for uid, hint in extra.items():
            trial = dict(result, items=[dict(uid=uid, transfer=hint)], review_status="available")
            if _size(trial) <= budget_chars:
                return trial
            result.update(omitted=True, review_status="budget")
        return result
    if include_transfer is True and pack["items"]:
        _, extra = bridge(lib, query, project, pack["items"])
        for card in pack["items"]:
            if card["uid"] in extra:
                card["transfer"] = extra[card["uid"]]
                if _size(pack) > budget_chars:
                    del card["transfer"]
                break
    return pack
