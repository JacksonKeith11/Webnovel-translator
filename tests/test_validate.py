from lotmtl.glossary import Matcher
from lotmtl.store import Term
from lotmtl.validate import (check_translation, length_outliers, number_paragraphs,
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
    assert check_translation(["标题", "谢谢打赏", "他追求正义。"], out, m).ok


def test_length_outliers():
    src = ["t", "这是一段相当长的中文段落，用来测试译文是不是短得可疑，如果太短就要报告出来。"]
    assert length_outliers(src, {0: "T", 1: "Short."}) == [1]
