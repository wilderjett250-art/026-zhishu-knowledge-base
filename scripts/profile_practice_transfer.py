"""Read-only local transfer check. Never send cases or card contents to a provider."""

import argparse
import hashlib
import json
from pathlib import Path

from pkas.practice_context import related
from pkas.practices import PracticeLibrary
from pkas.search_gateway import UnifiedSearchRequest
from pkas.task_context import prepare


def compare(root, frozen, sha256):
    """Use predeclared row ids within one immutable library. Zero denotes no relevant card."""
    raw = frozen.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha256.lower():
        raise ValueError("Question file changed")
    cases = json.loads(raw)["cases"]
    lib = PracticeLibrary(root)
    with lib._db() as db:
        keys = {
            row["uid"]: row["id"] for row in db.execute(
                "SELECT id,uid FROM practices WHERE stage='published' AND privacy='private'"
            )
        }
    out = {}
    for mode in ("lexical_graph", "auto", "on", "task_context"):
        report = dict(questions=0, first=0, top3=0, controls=0, false_positives=0, skipped=0)
        for target, query in cases:
            if type(target) is not int or (target and target not in keys.values()):
                raise ValueError("Unknown target")
            if mode == "task_context":
                pack = prepare(root, query, limit=3)
                if pack["mode"] != "local_hybrid":
                    raise ValueError("Local vectors not available")
                items = pack["items"]
            elif mode == "lexical_graph":
                items = lib.search(None, query, limit=100)
                items = [i for i in items if i["feedback"]["reuse"] != "avoid"][:3]
            else:
                request = UnifiedSearchRequest(query=query, domain="work", practice_mode=mode)
                items, state = related(root, request, [])
                if state == "not_requested" and mode == "auto":
                    report["skipped"] += 1
                elif state != "local_hybrid":
                    raise ValueError("Local vectors not available")
            ids = [keys[i["uid"]] for i in items]
            if target:
                report["questions"] += 1
                report["first"] += ids[:1] == [target]
                report["top3"] += target in ids[:3]
            else:
                report["controls"] += 1
                report["false_positives"] += bool(ids)
        out[mode] = report
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    args = parser.parse_args()
    print(json.dumps(compare(args.root.resolve(), args.cases, args.sha256)))
