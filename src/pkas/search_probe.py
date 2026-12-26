"""Offline functional checks: this module runs only in an isolated child process."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from pkas import mcp_server as server
from pkas.config import Settings
from pkas.practice_seed import reference_cards
from pkas.practices import PracticeLibrary
from pkas.system import KnowledgeSystem
from pkas.weport_local import _store, _text


def _catalog(system, root):
    directory = root / "sample"
    directory.mkdir()
    (directory / "sample947.md").write_text("catalog only", encoding="utf8")
    scope = system.sync.register_root(
        name="sample", root_path=str(directory), connector_type="local_files", sync_mode="catalog"
    )
    first = system.sync.scan_root(scope["id"])
    second = system.sync.scan_root(scope["id"])
    return first["cataloged"] == second["unchanged"] == 1 and not first["indexed"]


def _chat(system):
    raw = dict(createTime=1700000000, senderUsername="sample", isSend=1,
               localType=1, parsedContent="CHAT947")
    message = _text(raw, "filehelper", "sample")
    stats = {"imported_messages": 0, "duplicate_messages": 0}
    for _ in range(2):
        _store(system, "filehelper", "sample", [message], stats)
    visible = server.search_customer_messages("CHAT947", include_candidates=True)
    allowed = server.search_customer_messages(
        "CHAT947", include_candidates=True, include_restricted=True
    )
    return (
        stats["imported_messages"] == stats["duplicate_messages"] == 1
        and visible["status"] == allowed["status"] == "success"
        and not visible["data"] and len(allowed["data"]) == 1
    )


def exercise(root: Path):
    settings = Settings(
        _env_file=None,
        project_root=root / "workspace",
        data_root=root / "data",
        integration_home=root,
        embedding_enabled=False,
        rerank_enabled=False,
        thread_journal_enabled=False,
        document_ai_enhancement_enabled=False,
        document_paddleocr_enabled=False,
        deepseek_api_key=None,
        embedding_api_key=None,
    )
    settings.ensure_directories()
    server._SYSTEM = KnowledgeSystem.create(settings)
    result = {}
    try:
        doc = server.system().ingestion.import_text(
            text="测试装置编号 EXAMPLE947",
            title="台架参数",
            original_uri="memory://fixture",
            source_type="manual-note",
            domain="work",
            privacy="private",
        )
        found = server.search_knowledge("EXAMPLE947", retrieval_mode="a")["data"]
        result["files"] = bool(found and found[0]["source_id"] == doc["source_id"])
        for name, probe in [("catalog", lambda: _catalog(server.system(), root)),
                            ("chat", lambda: _chat(server.system()))]:
            try:
                result[name] = probe()
            except Exception:
                result[name] = False
        original = server.read_document(found[0]["document_id"])["data"] if found else None
        result["trace"] = bool(
            original and original["source_id"] == doc["source_id"]
            and "EXAMPLE947" in original["text"]
        )
        fallback = server.search_knowledge("EXAMPLE947", retrieval_mode="ab")["data"]
        result["fallback"] = bool(fallback and fallback[0]["source_id"] == doc["source_id"])
        lib = PracticeLibrary(settings.data_root)
        _, card = reference_cards()[0]
        for kind, search, title in [
            ("experience", server.search_experience, "展台信号调试"),
            ("solution", server.search_solutions, "离线渲染范例"),
        ]:
            item = card.model_copy(update={"title": title, "project": "sample"})
            uid = lib.propose(kind, item)["uid"]
            # The isolated fixture has no model. Verify lexical visibility and
            # semantic fallback independently rather than treating warnings as misses.
            before = search(title, semantic=False)
            lib.review(uid, "publish", "isolated sample")
            after = search(title, semantic=False)
            fallback_card = search(title, semantic=True)
            result[kind] = bool(
                before["status"] == "success"
                and not before["data"]
                and after["status"] == "success"
                and fallback_card["status"] == "warning"
                and fallback_card["data"] == after["data"]
                and after["data"]
                and after["data"][0]["uid"] == uid
            )
        hidden = card.model_copy(update={"title": "未授权样本", "privacy": "restricted"})
        lib.review(lib.propose("experience", hidden)["uid"], "publish", "isolated sample")
        check = server.search_experience("未授权样本", semantic=False)
        fallback_check = server.search_experience("未授权样本", semantic=True)
        result["visibility"] = (check["status"] == "success" and not check["data"]
                                and fallback_check["status"] == "warning"
                                and not fallback_check["data"])

        content = b"<svg/>"
        (root / "test.svg").write_bytes(content)
        (root / "素材来源.csv").write_text(
            "用途,名称,系列,路径,SHA256\n离线,test,样例,test.svg,"
            + hashlib.sha256(content).hexdigest(),
            encoding="utf8",
        )
        config = settings.data_root / "runtime" / "knowledge-sources.json"
        config.parent.mkdir(exist_ok=True)
        config.write_text(json.dumps({"ui_root": str(root)}), encoding="utf8")
        items = server.search_ui_assets("离线", "ready")["data"]
        result["assets"] = bool(items and items[0]["state"] == "verified")
        return result
    finally:
        server.system().machine_catalog.close()
        server._SYSTEM = None


if __name__ == "__main__":
    with TemporaryDirectory(prefix="retrieval-check-") as work:
        print(json.dumps(exercise(Path(work))))
