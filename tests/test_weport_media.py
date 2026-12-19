import hashlib
import json
from datetime import datetime

import pytest
from openpyxl import Workbook

from pkas.weport_media import JOURNAL_NAME, _candidates, attach, collect, publish


def test_image_bursts_are_not_matched_by_order(tmp_path):
    a = tmp_path / ("a" * 32 + ".jpg")
    b = tmp_path / ("b" * 32 + ".jpg")
    rows = [("first", "a" * 32), ("next", "b" * 32), ("unknown", None)]
    assert dict(_candidates(rows, [b, a])) == {"first": a, "next": b}
    assert dict(_candidates(rows, [a])) == {"first": a}
    assert not list(_candidates(rows, [tmp_path / "unidentified.jpg"]))


def test_offline_link_and_tamper_checks(tmp_path, monkeypatch):
    from pkas import weport_media

    base = tmp_path / "export"
    (base / "media").mkdir(parents=True)
    image = base / "media/synthetic.jpg"
    image.write_bytes(b"test-image")
    timestamp = "2026-10-10 12:11:20"
    at = int(datetime.fromisoformat(timestamp).timestamp())
    workbook = Workbook()
    workbook.active.append(["时间", "发送者微信ID", "消息类型", "内容"])
    workbook.active.append([timestamp, "someone", "图片消息", "media/synthetic.jpg"])
    workbook.active.append([timestamp, "someone", "文件消息", "media/other.bin"])
    book = base / "synthetic.xlsx"
    workbook.save(book)

    def stats(p):
        return {"bytes": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}

    record = {
        "sessionId": "fixture",
        "outputRoot": str(base),
        "outputPath": str(book),
        "artifact": "excel#1",
        "mediaHashes": [{"path": "media/synthetic.jpg", **stats(image)}],
        "chunkStart": at,
        **stats(book),
    }
    (base / JOURNAL_NAME).write_text(json.dumps(record), encoding="utf8")
    monkeypatch.setattr(
        weport_media, "_messages", lambda *a: {("fixture", "someone", at): [("fake-id", None)]}
    )
    counts, links, blobs = collect(None, tmp_path, base, at, at + 1)
    assert counts["linked"] == 1
    publish(tmp_path, links, blobs)
    with pytest.raises(ValueError):
        publish(tmp_path, links, blobs)
    row = {"message_id": "fake-id", "message_type": "图片消息", "privacy": "restricted"}
    hits = [{"context_messages": [row]}]
    attach(tmp_path, hits)
    assert row["local_image"]["path"] == str(image)
    image.write_bytes(b"wrong-data")
    with pytest.raises(ValueError):
        collect(None, tmp_path, base, at, at + 1)
