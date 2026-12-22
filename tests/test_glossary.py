from lotmtl.glossary import (Binding, Matcher, clean_zh, composed_name, consistency_problems, english_present,
                             glossary_block)
from lotmtl.store import Term


def T(zh, en, status="confirmed", **kw):
    return Term(zh=zh, en=en, status=status, **kw)


def test_leftmost_longest():
    m = Matcher([T("艾伦", "Allen"), T("艾伦.格雷", "Allen Gray"), T("格雷", "Gray")])
    hits = {h.term.zh: h.count for h in m.hits("艾伦.格雷说，艾伦来了，格雷也来了")}
    assert hits == {"艾伦.格雷": 1, "艾伦": 1, "格雷": 1}


def test_rejected_longer_phrase_shields_shorter():
    from lotmtl.glossary import active_matcher, enforced
    m = active_matcher([T("灯匠", "Lampwright"), T("灯匠铺子", None, status="rejected")])
    assert [h.term.zh for h in enforced(m.hits("他走进灯匠铺子"))] == []


def test_binding_keeps_terms_out_of_longer_words():
    # 绿 is nearly always followed by 灯 (绿灯 as a word); 的 precedes anything.
    book = "绿灯亮了。" * 20 + "他的灯匠朋友。灯匠来了。" * 15 + "绿灯匠气十足。" + "红的伞，她的家，海的风，旧的门。" * 30
    m = Matcher([T("灯匠", "Lampwright")], Binding(book))
    assert [h.count for h in m.hits("他的灯匠朋友")] == [1]
    assert m.hits("绿灯匠气十足") == []
    assert [h.count for h in Matcher([T("灯匠", "Lampwright")]).hits("绿灯匠气十足")] == [1]


def test_binding_does_not_blame_the_term_itself():
    # 小 appears mostly before 艾伦, so it proves nothing about 小艾.
    m = Matcher([T("艾伦", "Allen")], Binding("小艾伦笑了。" * 30 + "艾伦走了。" * 5 + "大小。"))
    assert [h.count for h in m.hits("小艾伦笑了")] == [1]


def test_contextual_terms_are_marked_and_change_the_key():
    from lotmtl.glossary import glossary_fingerprint
    plain, ctx = T("看客", "Watcher"), T("看客", "Watcher", category="contextual")
    a, b = Matcher([plain]).hits("看客"), Matcher([ctx]).hits("看客")
    assert "only as the name or title" in glossary_block(b) and "only" not in glossary_block(a)
    assert glossary_fingerprint(a) != glossary_fingerprint(b)


def test_clean_zh():
    assert clean_zh(" 我们都会走。") == "我们都会走" and clean_zh("《灯》") == "《灯》"


def test_english_present():
    assert english_present("The Fool", "the Fool smiled")
    assert english_present("The Fool", "Mr. Fool smiled")
    assert english_present("Gray", "Gray's coat")
    assert not english_present("Gray", "Grayson left")
    assert english_present("Kingdom of Loen", "the kingdom of loen")


def test_english_present_any_grammatical_form():
    for en, text in [("Beyonder", "two Beyonders came"), ("penny", "five pence"),
                     ("penny", "a few pennies"), ("copper penny", "ten copper pence"),
                     ("Nighthawks", "he was a Nighthawk"), ("losing control", "he lost control"),
                     ("losing control", "they lose control"), ("Sequence 7", "a Sequence Seven"),
                     ("Demonic Wolf", "the Demonic Wolves"), ("Elf", "elves and giants"),
                     ("high-pressure steam gun", "a high pressure steam gun"),
                     ("Mystery Pryer", "Mystery Pryers")]:
        assert english_present(en, text), (en, text)
    # A different word, or a longer one, is still a miss.
    for en, text in [("Tingen City", "in Tingen"), ("Seer", "a Diviner"), ("Klein", "Kleine"),
                     ("Giant", "gigantic"), ("Dragon", "Dragonfly")]:
        assert not english_present(en, text), (en, text)
    assert english_present("spirituality", "his intuition", also=["intuition"])


def test_consistency():
    terms = [T("艾伦", "Allen"), T("格雷", "Gray"), T("艾伦.格雷", "Alan Gray"),
             T("艾伦·格雷", "Allen Gray"), T("灰港", "Ashport"), T("灰色港口", "Ashport")]
    probs = consistency_problems(terms)
    assert "艾伦.格雷 = 'Alan Gray', but its parts give 'Allen Gray'" in probs
    assert any("灰港 / 灰色港口" in p for p in probs)
    assert not any("艾伦·格雷" in p and "render" in p for p in probs)
    assert composed_name("艾伦·格雷", {t.zh: t for t in terms}) == "Allen Gray"


def test_block_has_notes_and_skips_rejected():
    m = Matcher([T("灰港", "Ashport", note="a city"), T("门外", None, status="rejected")])
    assert glossary_block(m.hits("灰港门外")) == "灰港 = Ashport  — a city"
