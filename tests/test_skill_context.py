import json
import sys

import pytest
from test_practices import publish_fixture, sample

from pkas.practices import PracticeLibrary
from scripts.skill_context import PROJECT, lookup, main, supplement


def card(key="K83", **fields):
    return sample(
        **(
            dict(
                project=PROJECT,
                basis="reference",
                tags=[key, "设备", "serial"],
                version=key + "-r1",
            )
            | fields
        )
    )


def test_excludes_irrelevant_rows(tmp_path):
    lib = PracticeLibrary(tmp_path)
    lib.propose("solution", card(title="未决定"))
    rows = publish_fixture(
        lib,
        [
            ("solution", card()),
            ("solution", card("K84", title="设备校验")),
            ("experience", card(title="操作记录")),
            ("solution", card(title="外部项目", project="其他")),
            ("solution", card(title="私密样本", privacy="restricted")),
        ],
    )
    payload = lib.path.read_bytes()
    results = lookup(tmp_path, skill="serial")
    assert [r["uid"] for r in results] == [r["uid"] for r in rows[:2]]
    assert lookup(tmp_path, skill="ser") == lookup(tmp_path, skill="other", method="K83") == []
    assert lookup(tmp_path, method="K84") == results[1:]
    assert results[0]["feedback"] == "unknown" and "method" not in results[0]
    assert lib.path.read_bytes() == payload


def test_batch_preserves_matching_sources_and_deduplicates(tmp_path):
    lib = PracticeLibrary(tmp_path)
    publish_fixture(
        lib,
        [
            ("solution", card(tags=["K83", "设备", "serial", "board"])),
            ("solution", card("K84", title="设备校验")),
        ],
    )
    names = ["board", "serial", "board", "other"]
    result = lookup(tmp_path, skill=names)
    assert [x["skills"] for x in result] == [["board", "serial"], ["serial"]]
    assert lookup(tmp_path, skill=names, method="K84") == result[1:]
    with pytest.raises(ValueError):
        lookup(tmp_path, skill=["board"] * 6)


def test_unicode_name_and_no_substring_match(tmp_path):
    lib = PracticeLibrary(tmp_path)
    publish_fixture(lib, [("solution", card(tags=["K83", "设备", "串口测试"]))])
    assert lookup(tmp_path, skill="串口测试")[0]["id"] == "K83"
    assert not lookup(tmp_path, skill="串口")


def test_fill_respects_budget_priority_and_duplicates(tmp_path):
    lib = PracticeLibrary(tmp_path)
    publish_fixture(
        lib,
        [
            ("solution", card()),
            ("solution", card("K84", title="设备校验", tags=["K84", "设备", "board"])),
        ],
    )
    skills = ["board", "serial"]
    existing = ["K90", "K91", "K92", "K93"]
    assert [i["id"] for i in supplement(tmp_path, skills, existing)] == ["K84"]
    assert [i["id"] for i in supplement(tmp_path, skills, ["K84"])] == ["K83"]
    assert supplement(tmp_path / "missing", skills, [*existing, "K94"]) == []
    for bad in [["K83", "K83"], ["bad"], [*existing, "K95", "K96"]]:
        with pytest.raises(ValueError):
            supplement(tmp_path, skills, bad)


def test_feedback_is_versioned(tmp_path):
    lib = PracticeLibrary(tmp_path)
    uid = publish_fixture(lib, [("solution", card())])[0]["uid"]
    lib.rate(uid, "partial", "只看串口", 0)
    item = lookup(tmp_path, skill="serial")[0]
    assert item["scope"] == "只看串口" and "method" not in item
    lib.rate(uid, "rejected", "", 1)
    assert not lookup(tmp_path, method="K83")
    lib.rate(uid, "approved", "", 2)
    assert lookup(tmp_path, skill="serial")[0]["method"] == card().method
    replacement = lib.propose("solution", card(version="K83-r2"))["uid"]
    lib.review(replacement, "publish", "核对新修订")
    item = lookup(tmp_path, skill="serial")[0]
    assert item["uid"] == replacement and "method" not in item
    lib.review(replacement, "retire", "撤回条目")
    assert not lookup(tmp_path, skill="serial")


@pytest.mark.parametrize("kwargs", [{}, dict(skill=""), dict(skill="../"), dict(method="K")])
def test_invalid_request_never_creates_database(tmp_path, kwargs):
    with pytest.raises(ValueError):
        lookup(tmp_path, **kwargs)
    with pytest.raises(ValueError):
        lookup(tmp_path, skill="serial")
    assert not list(tmp_path.iterdir())


def test_conflicting_keys_fail_closed(tmp_path):
    lib = PracticeLibrary(tmp_path)
    publish_fixture(lib, [("solution", card()), ("solution", card(title="不同内容"))])
    with pytest.raises(ValueError, match="冲突"):
        lookup(tmp_path, method="K83")


def test_cli_and_invalid_payload(tmp_path, monkeypatch, capsys):
    lib = PracticeLibrary(tmp_path)
    uid = publish_fixture(lib, [("solution", card())])[0]["uid"]
    monkeypatch.setattr(
        sys, "argv", ["skill_context", "--root", str(tmp_path), "--skill", "serial"]
    )
    main()
    assert json.loads(capsys.readouterr().out)["references"][0]["uid"] == uid
    with lib._db(write=True) as db:
        db.execute("UPDATE practices SET digest='changed'")
    with pytest.raises(SystemExit, match="2"):
        main()
    assert not capsys.readouterr().out
