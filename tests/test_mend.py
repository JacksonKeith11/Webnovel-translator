"""Repairing damaged source text. The damage is made here, the way it happens in the wild."""
from lotmtl.epub_in import Chapter
from lotmtl.mend import LOST, MIN_BOOK, mend


def garble(text: str) -> str:
    """Drop the first byte, read the rest two bytes at a time, and lose what isn't GB2312."""
    raw, out = text.encode("gbk")[1:], ""
    for i in range(0, len(raw), 2):
        try:
            out += raw[i:i + 2].decode("gb2312")
        except UnicodeDecodeError:
            out += "?"
    return out


COMMON = "老人点了点头，没有说话，提着灯走向了海边的灯塔。雨下了一整夜，街上很安静。"


def book(*paras: str) -> list[Chapter]:
    filler = COMMON * (MIN_BOOK // len(COMMON) + 1)
    return [Chapter(1, "chapter", 1, "灯", 1, 1, "雨夜", [filler, "真的吗？" * 50, *paras])]


def test_lone_lost_characters_are_marked():
    chs = book("老人向?点头。?们走了。", "他问：“真的吗？?也在？”", "看a?b=1")
    done = mend(chs)
    assert chs[0].paras[2:] == [f"老人向{LOST}点头。{LOST}们走了。", f"他问：“真的吗？{LOST}也在？”",
                                "看a?b=1"]
    assert done.lost == 3 and not done.garbled


def test_garbled_run_is_put_back_in_step():
    good, bad = "老人点了点头，", "提着灯走向了海边的灯塔。"
    slipped = garble(bad)
    assert slipped.count("?") >= 2 and "灯塔" not in slipped
    chs = book(good + "?" + slipped + "br />", good + "?" + slipped + "p>雨下了一整夜。")
    done = mend(chs)
    assert done.garbled == [(1, 3), (1, 4)]
    a, b = chs[0].paras[2:]
    assert a.startswith(good) and "br" not in a and "?" not in a
    assert sum(c in a for c in bad) >= len(bad) // 2      # most of it is readable again
    assert b.endswith("雨下了一整夜。") and "p>" not in b


def test_mending_twice_changes_nothing():
    chs = book("老人向?点头。")
    mend(chs)
    once = list(chs[0].paras)
    assert mend(chs).lost == 0 and chs[0].paras == once


def test_a_book_that_uses_ascii_question_marks_is_left_alone():
    chs = [Chapter(1, "chapter", 1, "灯", 1, 1, "雨夜", ["真的吗?", "是你?"])]
    assert mend(chs).lost == 0 and chs[0].paras == ["真的吗?", "是你?"]
