import json
import sqlite3
import struct
from contextlib import closing
from pathlib import Path

import pytest

from pkas import everything_ipc as ipc
from pkas import live_files, mcp_server
from pkas.catalog_classification import CatalogClassificationLedger
from pkas.compact_catalog import migrate
from pkas.live_files import LiveFiles
from pkas.system import KnowledgeSystem


def test_migrate_preserves_file_ids_without_fts(test_settings, tmp_path):
    root = test_settings.data_root
    home = root / "machine-catalog"
    home.mkdir(exist_ok=True)
    old = home / "catalog.sqlite"
    with closing(sqlite3.connect(old)) as db, db:
        db.executescript("""
            CREATE TABLE files(id INTEGER PRIMARY KEY,scope_path,path,top_group,name,extension,
                               category,byte_size,modified_ns,state);
            INSERT INTO files VALUES(1,'/','/one','g','one','.md','markdown',1,2,'active');
            INSERT INTO files VALUES(3,'/','/three','g','three','.md','markdown',2,3,'active');
            CREATE TABLE jobs(id,state,started_at);
            INSERT INTO jobs VALUES('job','completed','now');
            CREATE TABLE scopes(job_id,root_path,state);
            INSERT INTO scopes VALUES('job','/','done');
        """)
    original = old.read_bytes()
    with CatalogClassificationLedger(root).connect() as db:
        db.execute("INSERT INTO auto_candidates VALUES(3,2,3,1,'pending')")
    assert migrate(root)["retained"] == 1
    assert old.read_bytes() == original
    with pytest.raises(ValueError):
        migrate(root)
    old.rename(tmp_path / "offline.sqlite")
    ledger = CatalogClassificationLedger(root)
    assert ledger.progress()["catalog_active"] == 1
    with ledger.connect() as db:
        ledger._attach_catalog(db)
        assert tuple(db.execute("SELECT id,path FROM catalog.files").fetchone()) == (3, "/three")
        assert not db.execute(
            "SELECT 1 FROM catalog.sqlite_master WHERE name LIKE 'files_fts%'"
        ).fetchone()
    assert isinstance(KnowledgeSystem.create(test_settings).machine_catalog, LiveFiles)
    assert not old.exists()


def test_mcp_limits_results_and_falls_back(knowledge_system, monkeypatch, tmp_path):
    service = knowledge_system.machine_catalog
    assert isinstance(service, LiveFiles)
    monkeypatch.setattr(mcp_server, "_SYSTEM", knowledge_system)
    root = tmp_path / "scope"
    root.mkdir()
    doc = root / "example-知识.md"
    blocked = root / "example.key"
    outside = tmp_path / "example.md"
    for file in [doc, blocked, outside]:
        file.write_text("must not be returned", encoding="utf-8")
    assert mcp_server.locate_local_files("example")["status"] == "warning"
    service.home.mkdir(exist_ok=True)
    service.config.write_text(json.dumps({"version": 1, "roots": [str(root)]}))
    monkeypatch.setattr(live_files, "eligible_scopes", lambda: [{"path": str(root)}])
    monkeypatch.setattr(service, "ensure", lambda *_: 1)
    monkeypatch.setattr(ipc, "query", lambda *_: [outside, blocked, doc])
    found = mcp_server.locate_local_files("example")
    assert [r["locator"] for r in found["data"]] == [str(doc)]
    assert "must not" not in str(found)
    assert mcp_server.locate_local_files("content:secret")["status"] == "warning"
    assert service.search("never matched") == []
    doc.rename(root / "moved.md")
    assert not service.search("example")

    def offline(*_):
        raise ipc.Unavailable("not running")

    monkeypatch.setattr(ipc, "query", offline)
    assert mcp_server.locate_local_files("example")["status"] == "warning"
    result = knowledge_system.retrieval.search("example", retrieval_mode="a")
    assert any("实时文件定位" in warning for warning in result.warnings)
    assert not (service.home / "catalog.sqlite").exists()


def test_ipc_decodes_unicode_and_rejects_invalid_offsets():
    name = "报告.md\0".encode("utf-16-le")
    parent = "D:\\Work\0".encode("utf-16-le")
    header = struct.pack("<7I", 0, 1, 1, 0, 1, 1, 0)
    data = header + struct.pack("<3I", 0, 40, 40 + len(name)) + name + parent
    assert ipc.decode(data, 1) == [Path("D:\\Work") / "报告.md"]
    for broken in (data[:20], data[:-1], header + struct.pack("<3I", 0, 20, 90)):
        with pytest.raises(ipc.Unavailable):
            ipc.decode(broken, 1)
