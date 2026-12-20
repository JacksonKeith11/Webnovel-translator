from lotmtl.epub_in import classify, numbering_problems, read_epub, split_author_notes
from lotmtl.textutil import cn_to_int


def test_classify(epub):
    chs = classify(read_epub(epub))
    kinds = [(c.kind, c.part, c.number, c.gnum, c.title) for c in chs]
    assert kinds == [
        ("chapter", 1, 1, 1, "雨夜"),          # thank-you note stripped from the title
        ("chapter", 1, 2, 2, "来客"),
        ("note", 1, None, None, "明天请假1天"),  # unnumbered mid-book: author note
        ("chapter", 2, 1, 3, "新的开始"),        # numbering restarts, running number doesn't
        ("chapter", 2, 2, 4, "终章"),
        ("note", 2, None, None, "完本感言"),     # afterword
        ("extra", 2, None, None, "灯匠的日常（1）"),  # side story after the ending
    ]
    c1 = chs[0]
    assert c1.paras[-1] == "“守灯会的人来了。”他低声说。"
    assert c1.stripped == ["PS：今天两更！", "求月票~"]
    assert chs[1].paras[-1] != "（本章完）"
    assert chs[0].part_title == "灯匠"
    assert numbering_problems(chs) == []


def test_numbering_problems_per_part(epub):
    chs = classify(read_epub(epub))
    chs[1].number = 1
    assert numbering_problems(chs) == ["part 1: chapter 1 appears more than once"]
    chs[1].number = 3
    assert numbering_problems(chs) == ["part 1: 1 chapter number(s) missing: 2"]


def test_author_notes():
    assert split_author_notes(["a", "ps：谢谢", "b"]) == (["a"], ["ps：谢谢", "b"])
    assert split_author_notes(["a", "PSP游戏机"]) == (["a", "PSP游戏机"], [])


def test_cn_to_int():
    assert cn_to_int("十二") == 12
    assert cn_to_int("一百零五") == 105
    assert cn_to_int("二千零一十八") == 2018
    assert cn_to_int("３２") == 32
    assert cn_to_int("abc") is None
