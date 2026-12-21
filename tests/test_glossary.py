from lotmtl.glossary import (Matcher, composed_name, consistency_problems, english_present,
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
