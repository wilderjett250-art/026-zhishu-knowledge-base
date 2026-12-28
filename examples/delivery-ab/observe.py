"""Additional observations, separate from the seven common checks. Run as a script."""

import hashlib
import importlib.util
import json
import sys
import tempfile
from pathlib import Path


def load(path):
    spec = importlib.util.spec_from_file_location("sample", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def compare(module, path, *, expect_receipt):
    data = json.loads(
        Path(__file__).with_name("brief.md").read_text("utf-8").split("```json")[1].split("```")[0]
    )
    initial = []
    for _, source, _, added, repeated in data:
        rows = [[source, str(i), "演练"] for i in range(added)]
        initial.extend(rows + rows[:repeated])
    first = module.ingest(path, "S1228", initial)
    assert (first["inserted"], first["duplicates"]) == (102, 12)
    # Four denied items and two timeouts were not submitted. Only retry the latter.
    retry = [["协作记录", "14", "演练"], ["协作记录", "15", "演练"]]
    assert module.ingest(path, "retry", retry)["inserted"] == 2
    replay = module.ingest(path, "retry", retry)
    assert replay["inserted"] == 0 and replay["replayed"]
    try:
        module.ingest(path, "failed", [["新", "1", "内容"], ["协作记录", "14", "变更"]])
    except ValueError as exc:
        message = str(exc)
        assert "变更" not in message and "协作记录" not in message
    else:
        raise AssertionError("missing conflict")
    print("冲突提示:", message, "重放:", replay)
    if expect_receipt:
        before = hashlib.sha256(path.read_bytes()).digest()
        assert module.receipt(path, "failed") is None
        assert module.receipt(path, "S1228")["original_inserted"] == 102
        assert (
            module.receipt(path, "retry")["original_inserted"] == replay["original_inserted"] == 2
        )
        assert before == hashlib.sha256(path.read_bytes()).digest()
        assert "第 2 行" in message


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without -O so that assertions are enabled.")
    with tempfile.TemporaryDirectory() as folder:
        variants = sys.argv[1:] or ["import_a.py", "import_b.py"]
        if len(variants) != 2:
            raise SystemExit("python observe.py import_a.py import_b.py")
        for index, file in enumerate(variants):
            compare(load(file), Path(folder) / f"{index}.db", expect_receipt=index == 1)
