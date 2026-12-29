"""Public scope and supervised method retrieval. All inputs are synthetic."""

import hashlib
import json
from pathlib import Path

import numpy as np
import pytest
from test_practices import publish_fixture
from test_task_context import method

from pkas import mcp_server, practice_context, task_context
from pkas.practices import PracticeLibrary


def test_only_selected_professional_reference_is_expanded(tmp_path):
    lib = PracticeLibrary(tmp_path)
    item, partial, rejected, hidden = publish_fixture(
        lib,
        [("solution", method(i, privacy="restricted" if i == 3 else "private")) for i in range(4)],
    )
    lib.rate(partial["uid"], "partial", "仅样本", 0)
    lib.rate(rejected["uid"], "rejected", "", 0)
    args = dict(semantic=False, project="Skill 专业方法", budget_chars=2400)
    call = task_context.prepare
    old = call(tmp_path, "接口幂等", **args)
    expanded = call(tmp_path, "接口幂等", method_uid=item["uid"], **args)
    assert [c["uid"] for c in old["items"]] == [c["uid"] for c in expanded["items"]]
    card = next(c for c in expanded["items"] if c["uid"] == item["uid"])
    assert card["method"] == method().method and card["reuse"] == "reference"
    assert expanded["method_status"] == "included"
    assert task_context._size(expanded) <= 2400
    for other in [partial, rejected, hidden]:
        bad = call(tmp_path, "接口幂等", method_uid=other["uid"], **args)
        assert bad["method_status"] == "not_selected"
        assert not any("method" in c for c in bad["items"])
    assert not call(tmp_path, "无关术语", method_uid=item["uid"], **args)["items"]
    with pytest.raises(ValueError):
        call(tmp_path, "x", method_uid=item["uid"], review_only=True)


def test_semantic_second_view_requires_agreement():
    # A weak candidate corroborated by a second view beats a distractor;
    # no relaxation for a uniformly unrelated query.
    scores = np.array([[0.50, 0.60, 0.20], [0.71, 0.30, 0.90]])
    assert list(practice_context.rank_views(scores)) == [1]
    scores[1, 2] = 0.45
    assert set(practice_context.rank_views(scores)) == {0, 1}
    assert list(practice_context.rank_views(scores * 0.4)) == []


def test_reference_scope_quotes_and_revocation(knowledge_system, monkeypatch, tmp_path):
    from pkas import product_reference as refs

    monkeypatch.setattr(mcp_server, "_SYSTEM", knowledge_system)
    item = tmp_path / "docs" / "guide.md"
    item.parent.mkdir()
    content = "# 工作指引\n\n流转编号必须连续。"
    item.write_text(content, encoding="utf8")
    monkeypatch.setattr(refs, "ROOT", tmp_path)
    monkeypatch.setattr(
        refs, "DIGESTS", {"docs/guide.md": hashlib.sha256(content.encode()).hexdigest()}
    )
    search = mcp_server.search_knowledge
    query = "流转编号"
    p = dict(query=query, workspace_path=str(tmp_path), rerank_mode="never")
    result = search(**p)["retrieval"]
    assert result["mode"] == "product_reference"
    row = next(q for q in result["grounding"]["evidence"] if q["quote"] == "流转编号必须连续。")
    assert row["locator"] and row["document_id"] and row["source_id"]
    v = dict(p, claims=[{"text": row["quote"], "evidence_id": row["evidence_id"]}])
    assert search(**v)["data"]["accepted"]
    assert not search(**dict(p, workspace_path=str(tmp_path / "other")))["data"]
    assert not search(**dict(p, domain="self"))["data"]
    assert not search(**dict(p, retrieval_mode="b"))["data"]
    assert not search(query=query, product_docs=True, subject="未知对象")["retrieval"]["grounding"][
        "evidence"
    ]
    assert search(query=query, product_docs=True)["data"]
    assert search(query=query, product_docs=True, scopes=["chats"])["status"] == "error"
    item.write_text(content + "未发布", encoding="utf8")
    assert not search(**v)["data"]["accepted"]
    assert not search(query=query, product_docs=True)["data"]


def test_product_reference_contains_only_reviewed_artifacts():
    from pkas import product_reference as refs

    assert refs.DIGESTS and Path(__file__).resolve().parents[1] == refs.ROOT
    assert set(refs.documents()) == set(refs.DIGESTS)
    config = refs.ROOT / "desktop/src-tauri/tauri.conf.json"
    resources = json.loads(config.read_text(encoding="utf8"))["bundle"]["resources"]
    for name in refs.DIGESTS:
        if name.startswith("docs/"):
            assert resources["../../" + name] == "pkas-app/" + name
