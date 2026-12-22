"""The taste test. The story is invented."""
import random

import pytest

from lotmtl import prompts, taste
from lotmtl.llm import FakeBackend, ModelError
from lotmtl.stages import make_stage

LINE = "雨水顺着灯塔的石墙往下流，老人提着灯慢慢走上台阶，没有回头看一眼。"   # 30 characters


def pair(n, seq=1, a="closer", b="freer"):
    return {"id": f"p{n}", "seq": seq, "first": n * 10, "last": n * 10 + 4, "zh": ["雨。"],
            "a": [f"A{n}"], "b": [f"B{n}"], "a_is": a, "b_is": b}


def test_choosing_a_passage(store):
    ch = store.chapter(1)
    ch.paras = [LINE] * 40
    ch.paras[10], ch.paras[20], ch.paras[30] = "□" + LINE, "…………", "他低声说道："
    english = ["T"] + ["x"] * 40
    english[36] = "<omit>"
    used = [{"seq": ch.seq, "first": 1, "last": 6}]
    found = {taste.choose([(ch, english)], used, random.Random(i))[1:] for i in range(200)}
    assert len(found) > 5
    for first, last in found:
        assert 4 <= last - first + 1 <= 9 and first > 6
        assert not {11, 21, 36} & set(range(first, last + 1)) and last != 31 and first != 32
    assert taste.choose([(ch, english[:-1])], [], random.Random(1)) is None   # doesn't line up
    assert taste.choose([], [], random.Random(1)) is None


def test_a_lead_in_is_printed_with_its_speech():
    assert taste.printed(["他说道：", "“走吧。”", "雨停了。"], ["He said,", "\"Let's go.\"", "The rain stopped."]) == [
        "He said, \"Let's go.\"", "The rain stopped."]


def test_what_counts_as_a_clear_lead():
    assert taste.winner({"x": 5, "y": 0, "same": 0}) == "x" and taste.winner({"x": 2, "y": 8, "same": 4}) == "y"
    assert taste.winner({"x": 4, "y": 1, "same": 0}) is None and taste.winner({"x": 4, "y": 0, "same": 1}) is None
    assert taste.winner({"same": 3}) is None and taste.winner({"x": 0, "y": 0, "same": 5}) is None


def test_guidance():
    pairs = [pair(n) for n in range(6)] + [pair(6, seq=9), pair(7, a="m1", b="m2")]
    assert taste.guidance(pairs, {}, 5) == "" and taste.guidance(pairs, {"p0": {"pick": "same"}}, 5) == ""
    picks = {f"p{n}": {"pick": "b"} for n in range(5)}
    picks |= {"p6": {"pick": "b"}, "p7": {"pick": "a", "why": "less stiff"}}
    assert taste.tally(pairs, picks) == {"same": 0, "closer": 0, "freer": 6}
    text = taste.guidance(pairs, picks, 5)
    assert taste.LEAN["freer"] in text and "They preferred: B4\n  To: A4" in text
    assert "They preferred: A7\n  To: B7\n  Because: less stiff" in text
    assert text.count("They preferred") == taste.EXAMPLES and "B6" not in text   # chapter 9 is still to come
    assert "They preferred" not in taste.guidance(pairs, picks, 1) and "m1" not in text
    # One against a clear lean isn't shown, unless the reader said why.
    pairs.append(pair(8, seq=9))
    picks |= {"p5": {"pick": "a"}, "p8": {"pick": "b"}}
    assert taste.LEAN["freer"] in taste.guidance(pairs, picks, 5) and "preferred: A5" not in taste.guidance(pairs, picks, 5)
    picks["p5"]["why"] = "it kept the joke"
    assert "preferred: A5" in taste.guidance(pairs, picks, 5)


def test_a_passage_is_translated_in_its_chapter(cfg, store):
    cfg.polish = True
    ch = store.chapter(1)
    ch.paras = [LINE] * 12
    store.replace_chapters([ch])
    seen = []

    def h(req):
        seen.append(req)
        if req.system == prompts.POLISH_SYSTEM:
            return "[5] Polished.\n[9] Outside."
        if req.system == prompts.REPAIR_SYSTEM:
            return "[6] Mended."
        return "[3] Outside.\n[4] Four.\n[5] Five.\n[7] Seven."
    tr = make_stage("translate", cfg, store)
    tr.style = lambda c: "the chapter's own style"
    job = tr.prepare(ch, style=taste.STYLES["closer"])
    assert tr.passage(job, 4, 7, FakeBackend(h), usage := []) == ["Four.", "Polished.", "Mended.", "Seven."]
    assert len(usage) == 3 and all(taste.STYLES["closer"] in seen[i].user for i in (0, 2))
    assert "own style" not in seen[0].user and seen[0].user.endswith(
        "Translate only paragraphs [4] to [7]. The others are there for context.")
    assert "[3] " not in seen[2].user and not store.outputs("translate")
    with pytest.raises(ModelError):
        tr.passage(job, 4, 7, FakeBackend(lambda r: "[4] Only this."), [])


def test_the_style_reaches_each_chapter_without_redoing_any(cfg, store):
    tr = make_stage("translate", cfg, store)
    ch = store.chapter(2)
    plain, key = tr.prepare(ch).request.user, tr.key(ch)
    tr.style = lambda c: f"STYLE FOR {c.seq}"
    job = tr.prepare(ch)
    assert "STYLE FOR 2\n\nCHAPTER (" in job.request.user and "STYLE" not in plain
    assert tr.key(ch) == job.key == key


def test_the_default_style_holds_until_the_picks_clearly_favor_another(cfg, store):
    ch = store.chapter(2)
    assert cfg.style == "freer" and taste.LEAN["freer"] in make_stage("translate", cfg, store).prepare(ch).request.user
    text = taste.guidance([], {}, 1, "freer")
    assert taste.LEAN["freer"] in text and "compared" not in text
    pairs = [pair(n) for n in range(5)]
    picks = {f"p{n}": {"pick": "a"} for n in range(4)}
    text = taste.guidance(pairs, picks, 5, "freer")   # four of four isn't clear yet
    assert taste.LEAN["freer"] in text and "They preferred" not in text
    picks["p4"] = {"pick": "a"}
    text = taste.guidance(pairs, picks, 5, "freer")
    assert taste.LEAN["closer"] in text and taste.LEAN["freer"] not in text and "They preferred: A4" in text
    cfg.style = ""
    assert "READER'S TASTE" not in make_stage("translate", cfg, store).prepare(ch).request.user
