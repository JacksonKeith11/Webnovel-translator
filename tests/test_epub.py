from lotmtl.epub_in import Doc, classify, numbering_problems, read_epub, split_author_notes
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
    assert cn_to_int("一〇五") == 105
    assert cn_to_int("二〇") == 20
    assert cn_to_int("一○五") == 105


def test_a_note_that_opens_a_chapter_takes_only_itself():
    story = [f"第{n}盏灯亮了。" for n in range(1, 20)]
    assert split_author_notes(["ps：求月票"] + story) == (story, ["ps：求月票"])
    # A second copy of the chapter after its note is still dropped whole.
    assert split_author_notes(story + ["ps：求月票"] + story) == (story, ["ps：求月票"] + story)


def book(*docs):
    """classify() on documents given as "heading|paragraph|..." with # before a heading."""
    made = [Doc(f"{i}.xhtml", [("h2", b[1:]) if b.startswith("#") else ("p", b) for b in d.split("|")], False)
            for i, d in enumerate(docs)]
    return [(c.kind, c.part, c.number, c.title, len(c.paras)) for c in classify(made)]


def test_ways_of_numbering_chapters():
    two = [("chapter", 0, 1, "雨夜", 1), ("chapter", 0, 2, "来客", 1)]
    for a, b in (("第一回 雨夜", "第二回 来客"), ("第1节 雨夜", "第2节 来客"), ("1、雨夜", "2、来客"),
                 ("001 雨夜", "002 来客"), ("第一话：雨夜", "第二话：来客"), ("正文 第一章 雨夜", "正文 第二章 来客"),
                 ("Chapter 1: 雨夜", "Chapter 2: 来客")):
        assert book(f"#{a}|雨下了。", f"#{b}|门响了。") == two, a
    assert book("#第一章 雨夜|雨下了。|#第二章 来客|门响了。") == two            # two in one file
    assert book("第一章 雨夜|雨下了。|第二章 来客|门响了。") == two              # as ordinary paragraphs
    assert book("#第一章 雨夜|雨下了。", "#第二章|#第二章 来客|门响了。") == two    # printed twice


def test_volumes():
    want = [("chapter", 1, 1, "雨夜", 1), ("chapter", 2, 1, "来客", 1)]
    assert book("#第一卷 灯匠", "#第一章 雨夜|雨下了。", "#第二卷 渡鸦", "#第一章 来客|门响了。") == want
    assert book("#第一卷 灯匠 第一章 雨夜|雨下了。", "#第二卷 渡鸦 第一章 来客|门响了。") == want


def test_story_between_and_around_the_chapters():
    assert book("#测试书|一本小书。", "#楔子|很久以前。", "#第一章 雨夜|雨下了。", "#间章 灯塔|灯亮着。",
                "#请假条|今天请假，明天更新。", "#第二章 来客|门响了。", "#尾声|灯灭了。", "#后记|谢谢大家。") == [
        ("extra", 0, None, "楔子", 1), ("chapter", 0, 1, "雨夜", 1), ("extra", 0, None, "间章 灯塔", 1),
        ("note", 0, None, "请假条", 1), ("chapter", 0, 2, "来客", 1), ("extra", 0, None, "尾声", 1),
        ("note", 0, None, "后记", 1)]


def test_a_sentence_about_a_chapter_is_not_a_heading():
    assert book("#第一章 雨夜|他翻到第二章，读了起来。|第二章的标题很怪。") == [("chapter", 0, 1, "雨夜", 2)]
    assert book("#第一章 雨夜|第二回合开始了。", "#第二章 来客|门响了。")[0][4] == 1


def test_no_numbers_at_all():
    text = "雨下了一整夜。" * 40
    assert book(f"#雨夜|{text}", f"#来客|{text}") == [("chapter", 0, 1, "雨夜", 1), ("chapter", 0, 2, "来客", 1)]


def test_project_gutenbergs_licence_is_not_the_book():
    docs = ("*** START OF THE PROJECT GUTENBERG EBOOK 测试 ***|#第一回 雨夜|雨下了。",
            "#第二回 来客|门响了。|*** END OF THE PROJECT GUTENBERG EBOOK 测试 ***|#LICENSE|许可")
    assert book(*docs) == [("chapter", 0, 1, "雨夜", 1), ("chapter", 0, 2, "来客", 1)]
