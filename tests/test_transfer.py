"""Behavior tests for cross-domain reference rules (no personal fixtures)."""

from test_practices import publish_fixture, sample

from pkas.practices import PracticeLibrary
from pkas.task_context import _size, prepare


def compare(*args, **kwargs):
    return prepare(*args, **kwargs, include_transfer=True)


def visual(lib):
    return publish_fixture(
        lib,
        [
            (
                "solution",
                sample(
                    project="Skill 专业方法",
                    title=title,
                    tags=[key, "设计", skill],
                    method="用颜色标记状态，给出文字提示。",
                    check="灰度下仍能分辨状态",
                    basis="reference",
                    version=key + "-r2",
                    boundary="仅限状态编码，不用于装饰",
                ),
            )
            for title, key, skill in (
                ("地图的颜色与符号", "K92", "maps"),
                ("终端主题颜色", "K93", "console"),
            )
        ],
    )


QUESTION = "机器人面板只靠红绿指示灯分辨状态，如何让人知道是否异常？"


def test_live_transfer_and_retirement(tmp_path):
    lib = PracticeLibrary(tmp_path)
    cards = visual(lib)
    assert not any("transfer" in c for c in prepare(tmp_path, QUESTION, semantic=False)["items"])
    result = compare(tmp_path, QUESTION, semantic=False)
    anchor = result["items"][0]
    assert anchor.get("transfer"), "missing shared invariant"
    assert anchor["transfer"]["principle"] == "signal"
    assert anchor["reuse"] == "reference" and "method" not in anchor
    assert len(anchor["transfer"]["sources"]) == 2
    assert not compare(tmp_path, QUESTION, project="其他项目", semantic=False)["items"]
    lib.review(cards[1]["uid"], "retire", "撤回参考")
    assert not any("transfer" in c for c in compare(tmp_path, QUESTION)["items"])


def test_visual_exception_and_budget(tmp_path):
    visual(PracticeLibrary(tmp_path))
    assert not any(
        "transfer" in c
        for c in compare(tmp_path, "纯装饰海报，颜色只表达气氛，不表达状态", semantic=False)[
            "items"
        ]
    )
    for budget in (800, 1000, 2000):
        assert _size(compare(tmp_path, QUESTION, semantic=False, budget_chars=budget)) <= budget


def test_transfer_preserves_direct_methods_and_their_budget(tmp_path):
    lib = PracticeLibrary(tmp_path)
    visual(lib)
    publish_fixture(lib, [("solution", sample(
        title=QUESTION, check="核对面板", tags=["robot"], method="查看设备说明",
    ))])
    offered = False
    for budget in (800, 1000, 1300, 2400, 5000):
        for limit in (1, 3):
            opts = dict(semantic=False, budget_chars=budget, limit=limit)
            direct = prepare(tmp_path, QUESTION, **opts)
            linked = compare(tmp_path, QUESTION, **opts)
            assert _size(linked) <= budget
            for card in linked["items"]:
                offered |= bool(card.pop("transfer", None))
            assert direct == linked
    assert offered


def test_unrelated_donor_cannot_replace_a_direct_hit(tmp_path):
    from pkas.transfer import bridge

    lib = PracticeLibrary(tmp_path)
    visual(lib)
    original = [{"uid": "separate", "title": "现场记录"}]
    ranked, hints = bridge(lib, QUESTION, None, original)
    assert ranked == original and not hints


def test_scoped_receipt_withdrawal_and_stale_version(test_settings):
    from fastapi.testclient import TestClient

    from pkas.api import create_app

    root = test_settings.data_root
    with TestClient(create_app(test_settings)) as client:
        lib = PracticeLibrary(root)
        row = visual(lib)[0]

        def pick(q=QUESTION):
            return [
                c["transfer"] for c in compare(root, q, semantic=False)["items"] if "transfer" in c
            ]

        (match,) = pick()
        url = "/api/practices/transfer/observations"
        data = {k: match[k] for k in ("principle", "revision", "target")}
        data.update(verdict="fail", receipt="a" * 64)
        bad = client.post(url, json=data, headers={"Origin": "https://invalid.test"})
        assert bad.status_code == 403
        assert client.post(url, json=data | {"prompt": QUESTION}).status_code == 422
        for _ in range(2):
            assert client.post(url, json=data).json()["data"] == {"fail": 1}
        assert not pick()
        assert pick("音频节目的视频字幕如何用颜色提示状态")
        assert client.post(url, json=data | {"verdict": "withdraw"}).json()["data"] == {}
        assert pick() and lib.detail(row["uid"])["feedback"]["state"] == "unknown"
        lib.rate(row["uid"], "partial", "仅旧设备", 0)
        assert not pick()
        assert client.post(url, json=data).status_code == 409


def test_decision_fixture_integrity_and_pairing():
    import csv
    import hashlib
    from pathlib import Path

    folder = Path(__file__).resolve().parents[1] / "examples" / "transfer"
    hashes = {
        "tasks": "382b1b3ef9cd4f0b15d918c8ec3149fd94cf5971a001b9435ab833942f1e47d5",
        "key": "ca8d8d3cbabdc409df8f2ec90ac9793480b78120d3b3c489319035092b265db6",
    }
    frozen = {}
    for name, digest in hashes.items():
        text = (folder / f"{name}.tsv").read_text("utf-8")
        assert hashlib.sha256(text.encode()).hexdigest() == digest
        frozen[name] = [row.split("\t") for row in text.splitlines()]
    ids = [row[0] for row in frozen["tasks"]]
    assert len(set(ids)) == len(ids) == 120
    assert all(len(row) == 5 for row in frozen["tasks"])
    assert ids == [row[0] for row in frozen["key"]]
    with (folder / "decisions.tsv").open(encoding="utf-8", newline="") as fp:
        decisions = list(csv.DictReader(fp, delimiter="\t"))
    assert [r["id"] for r in decisions] == ids
    for arm in "ABCD":
        assert {r[arm] for r in decisions} == set("ABC")
        assert all(0 < int(r[f"{arm}_tokens"]) < 2048 for r in decisions)


def test_unrelated_clause_exclusion_and_ambiguous_context(tmp_path):
    lib = PracticeLibrary(tmp_path)
    visual(lib)
    for question in [
        "展板颜色最近改了。设备面板只列状态和日期。",
        "机器人面板不涉及颜色，故障状态用字符区分。",
        "红绿表示开关状态",
        "面板与视频用颜色标记故障状态",
    ]:
        assert not any("transfer" in c for c in compare(
            tmp_path, question, semantic=False, budget_chars=4800
        )["items"]), question
    assert any("transfer" in c for c in compare(
        tmp_path, "机器人面板只用颜色，无法分辨状态", semantic=False
    )["items"])


def test_generic_check_alone_is_not_corroboration(tmp_path):
    lib = PracticeLibrary(tmp_path)
    publish_fixture(lib, [
        ("solution", sample(
            project="Skill 专业方法", title=skill+" 颜色标记状态", tags=[key, "测试", skill],
            method="检查颜色提示", check="核对样式", basis="reference", version=key+"-a",
            boundary="显示场景",
        ))
        for key, skill in (("K96", "cam"), ("K97", "meters"))
    ])
    refs = compare(tmp_path, "面板颜色标记状态，如何检查颜色提示", semantic=False)["items"]
    assert refs
    assert not any("transfer" in c for c in refs)


def test_success_does_not_cancel_open_failure(tmp_path):
    from pkas.transfer import record
    lib = PracticeLibrary(tmp_path)
    visual(lib)

    def hints():
        return [c["transfer"] for c in compare(
            tmp_path, QUESTION, semantic=False
        )["items"] if "transfer" in c]

    ref, = hints()
    args = (lib, ref["principle"], ref["revision"], ref["target"])
    record(*args, "pass", "a"*64)
    record(*args, "fail", "b"*64)
    assert not hints()
    record(*args, "withdraw", "b"*64)
    assert hints()


def test_comparisons_preserve_losses_and_distinguish_ties(test_settings):
    from fastapi.testclient import TestClient

    from pkas.api import create_app

    with TestClient(create_app(test_settings)) as client:
        root = test_settings.data_root
        visual(PracticeLibrary(root))

        def hint():
            return next((c["transfer"] for c in compare(
                root, QUESTION, semantic=False
            )["items"] if "transfer" in c), None)

        ref = hint()
        url = "/api/practices/transfer/comparisons"
        data = {k: ref[k] for k in ("principle", "target", "revision")}

        def send(letter, before, after, **extra):
            return client.post(url, json=dict(
                data, receipt=letter*64, baseline=before, candidate=after, **extra
            ))

        assert send("a", False, True, prompt=QUESTION).status_code == 422
        fake = dict(data, receipt="a"*64, baseline=False, candidate=True)
        bad = client.post(url, json=fake, headers={"Origin": "http://invalid.test"})
        assert bad.status_code == 403
        assert send("a", "false", True).status_code == 422
        for _ in range(2):
            assert send("a", False, True).json()["data"] == {"gain": 1}
        assert send("b", True, True).json()["data"]["both_pass"] == 1
        assert hint()
        assert send("c", True, False).json()["data"]["regression"] == 1
        assert not hint()
        assert send("c", True, True).status_code == 409
        assert send("d", False, False).json()["data"]["both_fail"] == 1
        assert not hint()
        for letter in "cd":
            response = client.post("/api/practices/transfer/observations",
                                   json=dict(data, receipt=letter*64, verdict="withdraw"))
            assert response.is_success
        assert hint()["outcomes"] == {"gain": 1, "both_pass": 1}


def test_review_only_is_a_separate_anchored_read(tmp_path):
    lib = PracticeLibrary(tmp_path)
    visual(lib)
    for budget in (800, 1300, 2400):
        opts = dict(budget_chars=budget, semantic=False)
        original = prepare(tmp_path, QUESTION, **opts)
        sheet = prepare(tmp_path, QUESTION, **opts, review_only=True)
        assert _size(sheet) <= budget
        assert not sheet["skills"] and not sheet["terms"]
        assert len(sheet["items"]) == 1
        card, = sheet["items"]
        assert card["uid"] in {x["uid"] for x in original["items"]}
        assert "method" not in card and "boundary" not in card
        assert card["transfer"]["except"] and card["transfer"]["apply"]
        assert len(card["transfer"]["sources"]) == 2
        assert sheet["review_status"] == "available"
        assert original == prepare(tmp_path, QUESTION, **opts)
    assert not prepare(tmp_path, QUESTION, project="无关", review_only=True)["items"]
    assert not prepare(tmp_path, QUESTION+"用于装饰", review_only=True)["items"]
    assert not (lib.path.parent / "transfer-observations.sqlite").exists()
