import pytest

from pkas.ingest import chunk_document
from pkas.parsers import parse_file


def test_method_fragments_are_bounded_and_preserve_evidence(source_root, test_settings):
    path = source_root / "mail.py"
    text = (
        "class Sender:\n    @trace\n    async def dispatch(self):\n"
        + "".join(f"        save({i})\n" for i in range(30))
        + "    def close(self):\n        pass\n"
    )
    path.write_text(text, encoding="utf8")
    chunks = chunk_document(parse_file(path, settings=test_settings), max_chars=92)
    parts = [r for r in chunks if "Sender.dispatch:" in r["locator"]]
    assert len(parts) > 1
    assert all(len(r["text"]) <= 92 for r in parts)
    assert "\n".join(c["text"] for c in chunks) == text.rstrip()
    assert ":2-" in parts[0]["locator"]
    assert "Sender.close:34-35" in chunks[-1]["locator"]
    assert path.read_text(encoding="utf8") == text


@pytest.mark.parametrize(
    ("name", "body", "symbol"),
    [
        (
            "Api.java",
            'class Api {\n public void submit(int a) {\n log("}");\n }\n}\n',
            "Api.submit",
        ),
        ("util.js", "export function sortRows(xs) {\n // {\n return xs.sort();\n}", "sortRows"),
        ("util.ts", "export const total = (n: number) => {\n return n + 1;\n};", "total"),
    ],
)
def test_braced_source(source_root, test_settings, name, body, symbol):
    path = source_root / name
    path.write_text(body, encoding="utf8")
    chunks = chunk_document(parse_file(path, settings=test_settings))
    assert any(f":{symbol}:" in c["locator"] for c in chunks)
    assert "\n".join(c["text"] for c in chunks) == body.rstrip()


def test_english_method_found_from_chinese_without_using_generated_text_as_evidence(
    knowledge_system, source_root
):
    s = knowledge_system
    path = source_root / "mod.py"
    path.write_text(
        "class Report:\n    def export_csv(self):\n        return self.rows\n"
        "    def delete_row(self):\n        self.rows.pop()",
        encoding="utf8",
    )
    sid = s.ingestion.import_file(path, domain="work", privacy="private")["source_id"]
    query = "导出表格的函数在哪里"
    result = s.retrieval.search(query, domain="work", expand_parent=False)
    assert result.results and "Report.export_csv:" in result.results[0]["locator"]
    assert "导出" not in result.results[0]["snippet"]
    assert "delete_row" not in result.results[0]["snippet"]
    with s.database.connect() as db:
        db.execute("UPDATE sources SET privacy='restricted' WHERE id=?", (sid,))
        db.commit()
    assert not s.retrieval.search(query, domain="work").results


def test_method_preference_does_not_reorder_files_or_fabricate_citations():
    from pkas.code_terms import prefer_declarations

    def row(sid, name, rank):
        return dict(
            source_type="py",
            source_id=sid,
            locator=f"python:symbol:function:{name}:1-3",
            snippet=f"def {name}(): pass",
            channel_ranks={"vector": rank},
        )

    rows = [row("f1", "read", 1), row("f2", "show", 2), row("f1", "save_image", 6)]
    prefer_declarations(rows, "排除图片保存")
    assert rows[0]["snippet"] == "def read(): pass"
    prefer_declarations(rows, "保存图片的实现")
    assert [r["source_id"] for r in rows] == ["f1", "f2", "f1"]
    assert rows[0]["snippet"] == "def save_image(): pass"
    assert rows[0]["locator"] == "python:symbol:function:save_image:1-3"


def test_legacy_declaration_keeps_real_locator_and_workspace(knowledge_system, source_root):
    s = knowledge_system
    path = source_root / "old.py"
    result = s.ingestion.import_text(
        text="def uploadImage(data):\n    return send(data)",
        title="old",
        original_uri=str(path),
        source_type="py",
        domain="work",
        privacy="private",
    )
    query = "上传图片的方法"
    data = s.retrieval.search(query, domain="work", workspace_path=str(source_root))
    assert data.results[0]["source_id"] == result["source_id"]
    assert ":symbol:" not in data.results[0]["locator"]
    assert "uploadImage" in data.results[0]["snippet"]
    assert not s.retrieval.search(
        query, domain="work", workspace_path=str(source_root / "outside")
    ).results


def test_braced_fallback_and_giant_line(source_root, test_settings):
    from pkas.code_structure import fragments

    path = source_root / "broken.js"
    path.write_text("function save() {\n  return true;\n", encoding="utf8")
    parsed = parse_file(path, settings=test_settings)
    assert all("symbol:" not in block.locator for block in parsed.blocks)
    assert "return true" in parsed.text
    parts = list(fragments("a" * 101, "python:symbol:function:foo:5-5", 16))
    assert "".join(chunk for chunk, _ in parts) == "a" * 101
    assert all(":5-5/" in locator for _, locator in parts)


def test_symbol_failure_keeps_exact_evidence(knowledge_system, source_root, monkeypatch):
    import sqlite3

    from pkas import code_terms

    path = source_root / "change.py"
    path.write_text("def upload_photo():\n    return '上传图片的方法'", encoding="utf8")
    s = knowledge_system
    sid = s.ingestion.import_file(path, domain="work", privacy="public")["source_id"]

    def interrupted(*args):
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(code_terms, "search_symbols", interrupted)
    response = s.retrieval.search("上传图片的方法", domain="work", expand_parent=False)
    assert response.results[0]["source_id"] == sid
    assert response.expansion["state"] == "failed"
