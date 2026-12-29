"""Paired scoring is kept out of the inference process."""
import json
import sys
from pathlib import Path
from statistics import mean

from probe_transfer import KEY, TASKS, WEIGHTS, load


def score(root):
    expected = dict(load("key.tsv", KEY))
    ordered = [r[0] for r in load("tasks.tsv", TASKS)]
    if len(expected) != 120 or list(expected) != ordered:
        raise ValueError("Changed questions")
    correct, costs, skills = {}, {}, set()
    for arm in "ABCD":
        data = json.loads((root / f"{arm}.json").read_text("utf-8"))
        if data.get("calibrated") is not True:
            raise ValueError("Missing calibration")
        skills.add(data["skill"])
        rows = data["rows"]
        if (data["tasks"], data["model"], data["arm"]) != (TASKS, WEIGHTS, arm) or (
            [r[0] for r in rows] != ordered or len(skills) != 1
            or any(y not in list("ABC") or not 0 < size < 2048 for _, y, size in rows)
        ):
            raise ValueError("Unmatched arms")
        correct[arm] = {i for i, y, _ in rows if expected[i] == y}
        costs[arm] = round(mean(r[2] for r in rows), 1)
    print("mean prompt tokens", costs)
    for group in ("N", "T", "X", "D", ""):
        keys = {i for i in ordered if i.startswith(group)}
        print(group or "all", [len(correct[k] & keys) for k in "ABCD"],
              "D gains/losses vs C:", len((correct["D"] - correct["C"]) & keys),
              len((correct["C"] - correct["D"]) & keys))


if __name__ == "__main__":
    score(Path(sys.argv[1]))
