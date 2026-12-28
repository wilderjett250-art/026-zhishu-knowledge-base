import copy
import json

import pytest

from scripts.skill_review import bundle, render, verify


@pytest.fixture
def raw():
    return {
        "inventory": [
            dict(
                name="layout",
                group="A",
                label="版式",
                note="检查分页",
                line=9,
                sha256="a" * 64,
                disposition="专业方法",
            ),
            dict(
                name="hardware",
                group="B",
                label="真机",
                note="原件",
                line=1,
                sha256="e" * 64,
                disposition="保留独立",
            ),
        ],
        "cards": [
            dict(
                id="K31",
                batch="文稿",
                title="标题层次",
                problem="阅读次序",
                method="对照目录",
                boundary="不改变文体",
                check="逐页查看",
                sources=["layout"],
            )
        ],
    }


def response(info, choice="keep"):
    return dict(
        batch=info["batch"],
        choices=[
            dict(id="K31", revision=info["cards"][0]["revision"], choice=choice, note="仅限中文")
        ],
    )


def test_render_is_local_and_escapes_embedded_data(raw):
    raw["cards"][0]["method"] = "</script><script>alert(1)</script>"
    html = render(bundle(raw))
    assert html.count("</script>") == 1
    assert "connect-src 'none'" in html
    assert "/*__BATCH__*/" not in html


def test_skip_without_side_effect(raw):
    original = copy.deepcopy(raw)
    packet = bundle(raw)
    assert packet == bundle(original)
    for choice in ("keep", "revise", "skip", "pending"):
        counts = verify(packet, response(packet, choice))
        assert counts[choice] == 1 and sum(counts.values()) == 1
    assert verify(packet, dict(batch=packet["batch"], choices=[]))["pending"] == 1
    assert original == raw


@pytest.mark.parametrize(
    "edit", ["id", "line", "sha256", "unlisted", "duplicate", "independent", "gap"]
)
def test_invalid_source(raw, edit):
    if edit == "unlisted":
        raw["cards"][0]["sources"] = ["missing"]
    elif edit == "duplicate":
        raw["cards"].append(raw["cards"][0])
    elif edit == "independent":
        raw["cards"][0]["sources"].append("hardware")
    elif edit == "gap":
        raw["inventory"][1]["disposition"] = "专业方法"
    elif edit == "id":
        raw["cards"][0]["id"] = "hello"
    else:
        raw["inventory"][0][edit] = 0
    with pytest.raises(ValueError):
        bundle(raw)


@pytest.mark.parametrize("edit", ["changed", "stale", "duplicate", "scope", "note", "decision"])
def test_reject_stale_or_extra_votes(raw, edit):
    packet = bundle(raw)
    answers = response(packet)
    vote = answers["choices"][0]
    if edit == "changed":
        raw["inventory"][0]["line"] += 1
        packet = bundle(raw)
    elif edit == "stale":
        vote["revision"] = "old"
    elif edit == "duplicate":
        answers["choices"] *= 2
    elif edit == "scope":
        vote["publish"] = True
    elif edit == "note":
        vote["note"] = "字" * 501
    else:
        vote["choice"] = "approved"
    with pytest.raises(ValueError):
        verify(packet, answers)


def test_cli_local_only(raw, tmp_path, monkeypatch):
    from scripts.skill_review import main

    source = tmp_path / "source.json"
    out = tmp_path / "page.html"
    source.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["tool", str(source), "--out", str(out)])
    main()
    assert out.read_text("utf-8") == render(bundle(raw))
    with pytest.raises(FileExistsError):
        main()
    assert set(tmp_path.iterdir()) == {out, source}
