"""Product cases must be replayable without loading personal data."""
import ast
from pathlib import Path

from fastapi.testclient import TestClient

from pkas.api import create_app
from pkas.practices import PracticeLibrary


def test_product_cases_are_traceable_and_opt_in(test_settings):
    base = "/api/practices"
    root = Path(__file__).resolve().parents[1]
    lib = PracticeLibrary(test_settings.data_root)
    with TestClient(create_app(test_settings)) as client:
        response = client.get(base + "/examples/catalog")
        assert response.status_code == 200
        rows = response.json()["data"]
        for keyword in ("合同", "去重", "向量"):
            assert any(keyword in " ".join([r["title"], r["problem"], *r["tags"]]) for r in rows)
        assert len({r["code"] for r in rows}) == len({r["title"] for r in rows}) == 10
        assert not lib.path.exists()
        for r in rows:
            src, name = r["source"].split("::")
            assert src.startswith("tests/test_") and ".." not in src
            tests = ast.parse((root / src).read_text(encoding="utf8"))
            assert name in {getattr(node, "name", "") for node in tests.body}
            assert r["method"] and r["check"] and r["boundary"] and "feedback" not in r
        path = base + "/examples/" + rows[0]["code"]
        assert client.post(path, json={}).status_code == 422
        assert client.post(path, json={"confirm": False}).status_code == 422
        denied = client.post(path, json={"confirm": True}, headers={"Origin": "https://wrong.test"})
        assert denied.status_code == 403
        assert client.post(base + "/examples/unknown", json={"confirm": True}).status_code == 404
        assert not lib.path.exists()
        submit = {"confirm": True}
        assert client.post(path, json=submit).json()["data"]["added"]
        assert not client.post(path, json=submit).json()["data"]["added"]
        drafts = lib.search("experience", "", stage="candidate")
        assert len(drafts) == 1 and lib.search("experience", "") == []
        uid = drafts[0]["uid"]
        lib.review(uid, "reject", "fixture")
        assert not client.post(path, json=submit).json()["data"]["added"]
        assert not lib.search("experience", "", stage="candidate")
