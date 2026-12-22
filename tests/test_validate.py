from lotmtl.glossary import Matcher
from lotmtl.store import Term
from lotmtl.validate import (SCENE_BREAK, check_translation, fixed_line, length_outliers, number_paragraphs,
                             parse_numbered)

SRC = ["雨夜", "雨下了一整夜。", "艾伦站在窗前。"]
M = Matcher([Term(zh="艾伦", en="Allen", status="confirmed", avoid=["Alan"])])


def test_roundtrip_numbering():
    assert number_paragraphs(SRC).splitlines()[1] == "[1] 雨下了一整夜。"
    out, dups = parse_numbered("[0] Rainy Night\n[1] It rained\nall night.\n[2] Allen stood.")
    assert out == {0: "Rainy Night", 1: "It rained all night.", 2: "Allen stood."}
    assert dups == []


def test_clean():
    out, _ = parse_numbered("[0] Night\n[1] It rained.\n[2] Allen stood at the window.")
    assert check_translation(SRC, out, M).ok


def test_problems():
    out, dups = parse_numbered("[0] Night\n[0] Night\n[2] Alan stood 窗.\n[5] extra")
    c = check_translation(SRC, out, M, dups)
    kinds = sorted((i.para, i.kind) for i in c.issues)
    assert kinds == [(0, "duplicate"), (1, "missing"), (2, "avoid"), (2, "chinese"),
                     (2, "term"), (5, "extra")]
    assert c.paras(hard_only=True) == [0, 1, 2]


def test_omit_and_contextual():
    m = Matcher([Term(zh="正义", en="Justice", status="seed", category="contextual")])
    out, _ = parse_numbered("[0] T\n[1] <omit>\n[2] He wanted fairness.")
    c = check_translation(["标题", "谢谢打赏", "他追求正义。"], out, m)
    # The ordinary use passes; the omission is reported, but isn't an error.
    assert [str(i) for i in c.issues] == ["[1] omit: left out as an author's note: 谢谢打赏"]
    assert not c.hard


def test_lost_character_left_in_is_an_error():
    c = check_translation(["标题", "□来了。"], {0: "T", 1: "□ came."}, Matcher([]))
    assert [i.kind for i in c.hard] == ["chinese"]


def test_given_up_rendering_may_belong_to_another_term():
    m = Matcher([Term(zh="灵光", en="insight", status="confirmed", avoid=["spirit light"]),
                 Term(zh="魂灯", en="spirit light", status="confirmed")])
    out = {0: "T", 1: "Insight came by the spirit light."}
    assert check_translation(["题", "灵光来自魂灯。"], out, m).ok
    assert not check_translation(["题", "灵光来了。"], out, m).ok


def test_fixed_lines():
    assert [fixed_line(s) for s in ("…………", "* * * * *", "———", "……", "...", "“……”", "……雨", "雨")] \
        == [SCENE_BREAK] * 3 + ["…"] * 2 + [None] * 3


def test_length_outliers():
    src = ["t", "这是一段相当长的中文段落，用来测试译文是不是短得可疑，如果太短就要报告出来。"]
    assert length_outliers(src, {0: "T", 1: "Short."}) == [1]
