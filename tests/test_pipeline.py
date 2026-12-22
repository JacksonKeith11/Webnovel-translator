"""End-to-end runs against a scripted backend: no network, no real model."""
import json
import re
import zipfile

import pytest

from lotmtl import prompts
from lotmtl.decide import audit, decide, snippets
from lotmtl.export import write_epub
from lotmtl.llm import FakeBackend, ModelError, UnreachableError, UsageLimitError
from lotmtl.runner import UNREACHABLE_WAIT, collect, run_direct, submit_batch
from lotmtl.stages import describe, label, make_stage, restore_story
from lotmtl.store import Term

# A tiny "translation dictionary" so the fake can translate the invented test text.
WORDS = {"艾伦": "Allen", "格雷": "Gray", "灰港": "Ashport", "守灯会": "Lamplighters"}


NO_MISTAKES = json.dumps({"mistakes": []})


def mistakes(**found) -> str:
    """A review's reply: mistakes(p3="wrong") says so of paragraph 3."""
    return json.dumps({"mistakes": [{"paragraph": int(k[1:]), "problem": v} for k, v in found.items()]})


def fake_translate(user: str, drop: set[int] = frozenset(), misname: bool = False) -> str:
    chapter = user.split("CHAPTER (numbered paragraphs, [0] is the title):\n", 1)[1]
    chapter = chapter.split("\n\n", 1)[0]   # a retry note may follow the chapter
    lines = []
    for line in chapter.splitlines():
        n, text = re.match(r"\[(\d+)\] (.*)", line).groups()
        if int(n) in drop:
            continue
        names = [WORDS[k] for k in WORDS if k in text]
        if misname:
            names = ["Alan" if x == "Allen" else x for x in names]
        lines.append(f"[{n}] English for paragraph {n}" + (f" with {', '.join(names)}" if names else ""))
    return "\n".join(lines)


def fake_repair(user: str) -> str:
    redo = user.split("SOURCE PARAGRAPHS TO TRANSLATE AGAIN:\n", 1)[1].split("\n\n", 1)[0]
    out = []
    for line in redo.splitlines():
        n, text = re.match(r"\[(\d+)\] (.*)", line).groups()
        names = [WORDS[k] for k in WORDS if k in text]
        out.append(f"[{n}] Fixed paragraph {n}" + (f" with {', '.join(names)}" if names else ""))
    return "\n".join(out)


def handler(req):
    if req.system == prompts.EXTRACT_SYSTEM:
        return json.dumps({"terms": [
            {"zh": "艾伦.格雷", "category": "person", "gloss": "the hero"},
            {"zh": "老人", "category": "other", "gloss": "an old man"},
            {"zh": "不存在的名字", "category": "person", "gloss": "made up"},  # not in text
        ]})
    if req.system == prompts.DECIDE_SYSTEM:
        zhs = re.findall(r"^- (\S+)  \(occurs", req.user, re.M)
        return json.dumps({"decisions": [
            {"zh": zh, "is_term": zh != "老人", "category": "person", "reasoning": "r",
             "alternatives": ["Alan Grey"], "en": "Alan Grey", "contextual": False, "note": "",
             "review": 2}
            for zh in zhs]})
    if req.system == prompts.SUMMARIZE_SYSTEM:
        return "Allen watches the rain in Ashport."
    if req.system == prompts.REPAIR_SYSTEM:
        return fake_repair(req.user)
    return fake_translate(req.user)


def test_extract_then_decide(cfg, store):
    fake = FakeBackend(handler)
    st = run_direct(make_stage("extract", cfg, store), store.chapters(), fake, log=lambda *a: None)
    assert st.done == 5 and not st.failed
    assert store.term("不存在的名字") is None             # not verbatim in the text: dropped
    t = store.term("艾伦.格雷")
    assert t.status == "candidate" and t.freq == 1 and t.first_seq == 1
    # Already-decided terms are passed to the extractor as known.
    assert "艾伦" in fake.requests[0].user.split("CHAPTER")[0]

    store.upsert_term(Term(zh="老人", en=None, status="candidate", freq=2))
    with store.tx() as c:
        c.execute("UPDATE terms SET freq=2 WHERE zh='艾伦.格雷'")
    stats = decide(cfg, store, fake, min_freq=2, log=lambda *a: None)
    # The model said "Alan Grey"; the parts (艾伦 = Allen, 格雷 = Gray) win.
    t = store.term("艾伦.格雷")
    assert (t.status, t.en) == ("decided", "Allen Gray") and "Alan Grey" in t.alternatives
    assert store.term("老人").status == "rejected"
    assert stats.composed == 1 and stats.rejected == 1
    assert "艾伦 = Allen" in fake.requests[-1].user  # related decided terms were shown


def test_summarize_and_translate_direct(cfg, store):
    fake = FakeBackend(handler)
    run_direct(make_stage("summarize", cfg, store), store.chapters(), fake, log=lambda *a: None)
    tr = make_stage("translate", cfg, store)
    st = run_direct(tr, store.chapters(), fake, log=lambda *a: None)
    assert st.done == 5 and not st.failed
    data = store.output_data("translate", 1)
    assert data["paras"][0] == "English for paragraph 0"
    assert data["paras"][2].endswith("with Allen, Gray, Ashport")
    # Chapter 2's prompt carries chapter 1's recap and only the glossary terms it uses.
    req = next(r for r in fake.requests if "POSITION: Part 1 (灯匠), Chapter 2" in r.user)
    assert "Chapter 1: Allen watches the rain" in req.user
    assert "守灯会 = Lamplighters" in req.user and "灰港" not in req.user.split("CHAPTER (")[0]
    assert tr.pending(store.chapters()) == []


def test_repair_fixes_missing_and_misnamed(cfg, store):
    fake = FakeBackend(lambda r: fake_repair(r.user) if r.system == prompts.REPAIR_SYSTEM
                       else fake_translate(r.user, drop={1}, misname=True))
    tr = make_stage("translate", cfg, store)
    run_direct(tr, store.chapters([1]), fake, log=lambda *a: None)
    data = store.output_data("translate", 1)
    assert data["paras"][1] == "Fixed paragraph 1"
    assert data["paras"][2] == "Fixed paragraph 2 with Allen, Gray, Ashport"
    assert data["repairs"] == 1 and data["warnings"] == []
    assert len(fake.requests) == 2


def test_unfixable_chapter_fails_and_is_not_saved(cfg, store):
    fake = FakeBackend(lambda r: "[0] Only a title")
    st = run_direct(make_stage("translate", cfg, store), store.chapters([1]), fake,
                    log=lambda *a: None)
    assert len(st.failed) == 1 and store.output("translate", 1) is None
    assert len(fake.requests) == 1 + cfg.repair_rounds


def test_extra_paragraph_gets_a_full_retry(cfg, store):
    answers = []

    def h(req):
        answers.append(req)
        text = fake_translate(req.user)
        # The first answer splits a paragraph: one number too many at the end.
        return text + f"\n[{len(text.splitlines())}] A stray line" if len(answers) == 1 else text
    tr = make_stage("translate", cfg, store)
    st = run_direct(tr, store.chapters([1]), FakeBackend(h), log=lambda *a: None)
    assert st.done == 1 and not st.failed
    assert len(answers) == 2 and prompts.RENUMBER_NOTE in answers[1].user
    data = store.output_data("translate", 1)
    assert data["retried"] and data["repairs"] == 0 and "A stray line" not in data["paras"]


def test_extra_paragraph_twice_fails(cfg, store):
    def h(req):
        text = fake_translate(req.user)
        return text + f"\n[{len(text.splitlines())}] A stray line"
    fake = FakeBackend(h)
    st = run_direct(make_stage("translate", cfg, store), store.chapters([1]), fake,
                    log=lambda *a: None)
    assert len(st.failed) == 1 and "a full retry" in st.failed[0]
    assert len(fake.requests) == 2 and store.output("translate", 1) is None


def test_recheck_warnings_without_the_model(cfg, store):
    fake = FakeBackend(handler)
    run_direct(make_stage("translate", cfg, store), store.chapters([1]), fake, log=lambda *a: None)
    data = store.output_data("translate", 1)
    data["warnings"] = ["[2] term: an old warning", "translated without 1 earlier recap(s)"]
    store.update_output_data("translate", 1, data)
    from lotmtl.stages import recheck_warnings
    calls = len(fake.requests)
    assert recheck_warnings(store) == 1 and len(fake.requests) == calls
    assert store.output_data("translate", 1)["warnings"] == ["translated without 1 earlier recap(s)"]
    tr = make_stage("translate", cfg, store)
    assert tr.pending(store.chapters([1])) == []        # still current: no retranslation
    # Accepted forms aren't part of the key either.
    t = store.term("灰港")
    t.accept = ["Greyport"]
    store.upsert_term(t)
    assert store.term("灰港").accept == ["Greyport"]
    assert make_stage("translate", cfg, store).pending(store.chapters([1])) == []


def test_old_store_gets_new_columns(tmp_path):
    import sqlite3

    from lotmtl.store import Store
    path = str(tmp_path / "old.sqlite")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE terms (zh TEXT PRIMARY KEY, en TEXT, category TEXT NOT NULL DEFAULT 'other', "
                "status TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', avoid TEXT NOT NULL DEFAULT '[]', "
                "alternatives TEXT NOT NULL DEFAULT '[]', gloss TEXT NOT NULL DEFAULT '', "
                "reasoning TEXT NOT NULL DEFAULT '', review INTEGER NOT NULL DEFAULT 0, "
                "freq INTEGER NOT NULL DEFAULT 0, chapters INTEGER NOT NULL DEFAULT 0, first_seq INTEGER, "
                "updated_at TEXT NOT NULL DEFAULT (datetime('now')))")
    con.execute("INSERT INTO terms (zh, en, status) VALUES ('便士', 'penny', 'decided')")
    con.commit()
    con.close()
    s = Store(path)
    assert s.term("便士").accept == []


def test_glossary_change_makes_only_affected_chapters_stale(cfg, store):
    fake = FakeBackend(handler)
    tr = make_stage("translate", cfg, store)
    run_direct(tr, store.chapters(), fake, log=lambda *a: None)
    store.upsert_term(Term(zh="守灯会", en="Lampkeepers", status="confirmed"))
    tr = make_stage("translate", cfg, store)  # fresh matcher
    stale = [c.seq for c in tr.pending(store.chapters())]
    assert stale == [1, 2]  # the two chapters that mention 守灯会


def test_batch_submit_collect_and_stale(cfg, store):
    fake = FakeBackend(handler)
    tr = make_stage("translate", cfg, store)
    bid = submit_batch(tr, store.chapters(), fake)
    store.upsert_term(Term(zh="灰港", en="Grayport", status="confirmed"))  # after submission
    res = collect(store, fake, cfg, log=lambda *a: None)[bid]
    assert res.stale == 2 and res.done == 3  # chapters with 灰港 answered an old question
    assert store.batches("collected")[0]["id"] == bid
    tr = make_stage("translate", cfg, store)
    assert sorted(c.seq for c in tr.pending(store.chapters())) == [1, 4]


def test_refusal_is_a_failure(cfg, store):
    def refuse(req):
        raise ModelError("model declined the request (category: None)")
    st = run_direct(make_stage("translate", cfg, store), store.chapters([1]), FakeBackend(refuse),
                    log=lambda *a: None)
    assert st.failed and "declined" in st.failed[0]


@pytest.mark.parametrize("bilingual", [False, True])
def test_export(cfg, store, tmp_path, bilingual):
    run_direct(make_stage("translate", cfg, store), store.chapters([1, 2, 4]),
               FakeBackend(handler), log=lambda *a: None)
    path = str(tmp_path / "out.epub")
    n, skipped = write_epub(store, path, [c.seq for c in store.chapters()], title="Test",
                            author="A", bilingual=bilingual)
    assert n == 3 and skipped == [5, 7]
    with zipfile.ZipFile(path) as z:
        assert z.namelist()[0] == "mimetype"
        assert z.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
        c1 = z.read("OEBPS/c0001.xhtml").decode()
        nav = z.read("OEBPS/nav.xhtml").decode()
        gl = z.read("OEBPS/glossary.xhtml").decode()
    assert "<h2>Chapter 1: English for paragraph 0</h2>" in c1
    assert ("雨下了一整夜。" in c1) == bilingual
    assert "Part 1: 灯匠" in nav and "Part 2" in nav
    assert "Lamplighters" in gl and "Allen" in gl
    assert "a secret society" not in gl      # notes are for the translator, and give things away


def test_previous_chapters_end_goes_with_the_next(cfg, store):
    fake = FakeBackend(handler)
    run_direct(make_stage("translate", cfg, store), store.chapters([1, 2]), fake, log=lambda *a: None)
    first, second = [r.user.split("HOW THE PREVIOUS CHAPTER ENDS", 1)[1].split("GLOSSARY:")[0]
                     for r in fake.requests]
    assert "(not available)" in first
    # Chapter 1 was only translated in this same run.
    assert "English for paragraph 3 with Lamplighters" in second


def test_scene_breaks_are_always_the_same(cfg, store):
    ch = store.chapter(1)
    ch.paras.insert(1, "…………")
    store.replace_chapters([ch])
    run_direct(make_stage("translate", cfg, store), store.chapters([1]), FakeBackend(handler),
               log=lambda *a: None)
    assert store.output_data("translate", 1)["paras"][2] == "* * *"


def test_omission_gets_a_second_opinion_then_a_warning(cfg, store):
    def h(req, answer="<omit>"):
        if req.system == prompts.REPAIR_SYSTEM:
            return f"[1] {answer}"
        return re.sub(r"\[1\] .*", "[1] <omit>", fake_translate(req.user))
    tr = make_stage("translate", cfg, store)
    run_direct(tr, store.chapters([1]), FakeBackend(h), log=lambda *a: None)
    assert store.output_data("translate", 1)["warnings"] == [
        "[1] omit: left out as an author's note: 雨下了一整夜。"]
    fake = FakeBackend(lambda r: h(r, "It rained all night."))
    run_direct(tr, store.chapters([1]), fake, log=lambda *a: None)
    data = store.output_data("translate", 1)
    assert data["paras"][1] == "It rained all night." and data["warnings"] == []
    assert "THEIR ENGLISH NOW:\n[1] <omit>" in fake.requests[1].user


def test_review_redoes_only_what_it_finds(cfg, store):
    cfg.review = True

    def h(req):
        if req.system == prompts.REVIEW_SYSTEM:
            return mistakes(p1="says it was dry; the Chinese says it rained all night", p2="fine wording, wrong name")
        if req.system == prompts.REPAIR_SYSTEM:
            return "[1] It rained all night.\n[2] Someone stood there."   # [2] loses its names
        return fake_translate(req.user)
    fake = FakeBackend(h)
    run_direct(make_stage("translate", cfg, store), store.chapters([1]), fake, log=lambda *a: None)
    data = store.output_data("translate", 1)
    assert len(fake.requests) == 3 and "[1] meaning: says it was dry" in fake.requests[2].user
    assert data["paras"][1] == "It rained all night." and data["reviewed"] == 1
    assert data["paras"][2].endswith("with Allen, Gray, Ashport") and data["warnings"] == []
    # Nothing found: one extra request, nothing changed.
    fake = FakeBackend(lambda r: NO_MISTAKES if r.system == prompts.REVIEW_SYSTEM else fake_translate(r.user))
    run_direct(make_stage("translate", cfg, store), store.chapters([2]), fake, log=lambda *a: None)
    assert len(fake.requests) == 2 and store.output_data("translate", 2)["reviewed"] == 0


def test_lead_in_joins_its_quote(cfg, store, tmp_path):
    ch = store.chapter(1)
    ch.paras = ["老人说道：", "“灯灭了。”", "他说：", "雨停了。", "他点头：", "“走吧。”", "他站起来。", "“好。”"]
    store.replace_chapters([ch])
    english = "[0] Rain\n[1] The old man said,\n[2] \"The lamp is out.\"\n[3] He said:\n[4] The rain stopped."
    english += "\n[5] He nodded.\n[6] \"Let's go.\"\n[7] He stood up.\n[8] \"All right.\""
    run_direct(make_stage("translate", cfg, store), store.chapters([1]), FakeBackend(lambda r: english),
               log=lambda *a: None)
    path = str(tmp_path / "out.epub")
    write_epub(store, path, [1], title="Test", author="A")
    with zipfile.ZipFile(path) as z:
        c1 = z.read("OEBPS/c0001.xhtml").decode()
    assert '<p>The old man said, "The lamp is out."</p>' in c1
    assert "<p>He said:</p>\n<p>The rain stopped.</p>" in c1
    # The Chinese colon says whose line it is, even when the English lead-in is a sentence.
    assert "<p>He nodded. &quot;Let&#x27;s go.&quot;</p>" in c1.replace('"', "&quot;").replace("'", "&#x27;")
    assert "<p>He stood up.</p>" in c1


def test_snippets_come_from_across_the_book():
    texts = [(i, f"第{i}天灯匠来了") for i in range(1, 101)]
    assert [re.search(r"\d+", s).group() for s in snippets("灯匠", texts, None)] == ["1", "34", "67", "100"]


def test_audit(cfg, store):
    def add(zh, en, freq, status="decided", **kw):
        store.upsert_term(Term(zh=zh, en=en, freq=freq, status=status, **kw))
    add("灯塔", "beacon", 50)
    add("烽火", "beacon", 9)                       # a different thing with the same English
    add("看客", "Watcher", 20, note="a rank; otherwise an onlooker")
    add("我们都会走。", "We will all go.", 3)        # caught with its full stop
    add("艾伦.格雷", "Alan Grey", 5)               # its parts are Allen and Gray now
    asked = []

    def h(req):
        asked.append(req)
        if req.system == prompts.CONTEXTUAL_SYSTEM:
            return json.dumps({"contextual": ["看客", "没有的词"]})
        zhs = re.findall(r"^- (\S+)  \(occurs", req.user, re.M)
        assert zhs == ["烽火"]                     # the most used one keeps its rendering
        return json.dumps({"decisions": [{"zh": "烽火", "is_term": True, "category": "item",
                                          "reasoning": "r", "alternatives": [], "en": "signal fire",
                                          "contextual": False, "note": "", "review": 2}]})
    fake = FakeBackend(h)
    a = audit(cfg, store, fake)
    assert store.term("我们都会走。") is None and store.term("我们都会走").en == "We will all go"
    assert store.term("艾伦.格雷").en == "Allen Gray"
    assert store.term("看客").category == "contextual" and a.contextual == ["看客"]
    assert store.term("烽火").en == "signal fire" and store.term("灯塔").en == "beacon"
    assert len(asked) == 2 and a.settled == 1
    again = audit(cfg, store, fake)
    assert len(asked) == 2 and not again.renamed and not again.settled


def test_shared_rendering_kept_is_not_asked_about_again(cfg, store):
    for zh, freq in (("灯塔", 50), ("灯楼", 9)):
        store.upsert_term(Term(zh=zh, en="lighthouse", freq=freq, status="decided",
                               version=prompts.DECIDE_VERSION))
    fake = FakeBackend(lambda r: json.dumps({"decisions": [
        {"zh": "灯楼", "is_term": True, "category": "place", "reasoning": "same thing", "alternatives": [],
         "en": "lighthouse", "contextual": False, "note": "", "review": 1}]}))
    assert audit(cfg, store, fake).settled == 1 and audit(cfg, store, fake).settled == 0
    assert len(fake.requests) == 1


def test_newer_seeds_never_override_a_person(store, tmp_path):
    from lotmtl.cli import load_tsv
    path = tmp_path / "seed.tsv"
    path.write_text("zh\ten\tstatus\tcategory\tnote\taccept\n灰港\tGreyport\tseed\tplace\n"
                    "灯塔\tbeacon\tseed\tcontextual\ta note\tlight | lamp\n", encoding="utf-8")
    store.upsert_term(Term(zh="灯塔", en="lighthouse", status="decided"))
    assert load_tsv(store, str(path), "seed", keep=("confirmed",)) == 1
    t = store.term("灯塔")
    assert (t.en, t.status, t.category, t.accept) == ("beacon", "seed", "contextual", ["light", "lamp"])
    assert store.term("灰港").en == "Ashport"


def test_polish_then_review(cfg, store):
    cfg.polish = cfg.review = True
    seen = []

    def h(req):
        if req.system == prompts.POLISH_SYSTEM:
            seen.append("polish")
            # [1] is a good edit, [2] drops the names, [9] isn't in the chapter
            return "[1] Rain fell the whole night through.\n[2] Somebody stood there.\n[9] Extra."
        if req.system == prompts.REVIEW_SYSTEM:
            seen.append("review")
            assert "[1] 雨下了一整夜。\n    Rain fell the whole night through." in req.user
            return NO_MISTAKES
        return fake_translate(req.user)
    run_direct(make_stage("translate", cfg, store), store.chapters([1]), FakeBackend(h), log=lambda *a: None)
    data = store.output_data("translate", 1)
    assert seen == ["polish", "review"] and data["polished"] == 1 and data["warnings"] == []
    assert data["paras"][1] == "Rain fell the whole night through."
    assert data["paras"][2].endswith("with Allen, Gray, Ashport")


def test_polish_is_dropped_when_the_review_fails(cfg, store):
    cfg.polish = cfg.review = True

    def h(req):
        if req.system == prompts.POLISH_SYSTEM:
            return "[1] Rain fell the whole night through."
        if req.system == prompts.REVIEW_SYSTEM:
            raise ModelError("declined")
        return fake_translate(req.user)
    st = run_direct(make_stage("translate", cfg, store), store.chapters([1]), FakeBackend(h), log=lambda *a: None)
    data = store.output_data("translate", 1)
    assert st.done == 1 and data["polished"] == 0 and data["paras"][1] == "English for paragraph 1"
    assert any("wasn't checked" in w for w in data["warnings"])

    # A usage limit isn't a failed check: the chapter waits and is done whole later.
    def limited(req):
        if req.system == prompts.POLISH_SYSTEM:
            raise UsageLimitError("limit", 1.0)
        return fake_translate(req.user)
    st = run_direct(make_stage("translate", cfg, store), store.chapters([2]), FakeBackend(limited),
                    log=lambda *a: None, wait_on_limit=False)
    assert st.stopped and store.output_data("translate", 2) is None


def test_character_sheet_only_looks_back(cfg, store):
    recaps = {
        1: "RECAP\nAllen waits.\nPEOPLE\n- Allen Gray | speech: dry, clipped | calls: Mary = \"Sis\"; Bob = Bobby | "
           "learns: the lamp is a trap.\n- Bob | speech: none",
        2: "**RECAP**\nA caller.\n**PEOPLE**\n- Allen | learns: the caller lied",
        3: "Only a recap, in the old form.",
    }

    def h(req):
        if req.system == prompts.SUMMARIZE_SYSTEM:
            n = next((n for n, c in ((c.gnum, c) for c in store.chapters() if c.gnum) if c.paras[0] in req.user), 3)
            return recaps.get(n, "Nothing.")
        return fake_translate(req.user)
    fake = FakeBackend(h)
    run_direct(make_stage("summarize", cfg, store), store.chapters(), fake, log=lambda *a: None)
    chapters = [c for c in store.chapters() if c.gnum]
    assert store.output_data("summarize", chapters[0].seq)["summary"] == "Allen waits."
    assert store.output_data("summarize", chapters[2].seq) == {"summary": recaps[3], "people": []}
    tr = make_stage("translate", cfg, store)

    def sheet(ch):
        return tr.prepare(ch).request.user.split("WHO'S WHO (from earlier chapters):\n")[1].split("\n\n")[0]
    assert sheet(chapters[0]) == "(nothing yet)"
    assert "the caller lied" not in tr.prepare(chapters[1]).request.user
    assert sheet(chapters[2]) == ("- Allen Gray. speaks: dry, clipped. has learned: the lamp is a trap (Chapter 1); "
                                  "the caller lied (Chapter 2)")


def test_polish_goes_section_by_section(cfg, store):
    cfg.polish = True
    stage = make_stage("translate", cfg, store)
    assert stage.sections(3, 25) == [(1, 3)] and stage.sections(0, 25) == []
    parts = stage.sections(92, 25)
    assert parts[0][0] == 1 and parts[-1][1] == 92 and len(parts) == 4
    assert all(b + 1 == c for (_, b), (c, _) in zip(parts, parts[1:]))
    ch = store.chapter(1)
    ch.paras = [f"雨下了{'很' * n}久。" for n in range(1, 51)]
    store.replace_chapters([ch])
    asked = []

    def h(req):
        if req.system != prompts.POLISH_SYSTEM:
            return fake_translate(req.user)
        asked.append(req.user)
        if len(asked) == 2:
            raise ModelError("declined")
        return "[1] It rained and rained.\n[30] Outside its section, so not taken."
    run_direct(stage, store.chapters([1]), FakeBackend(h), log=lambda *a: None)
    data = store.output_data("translate", 1)
    assert len(asked) == 2 and "[31] " in asked[0] and "[32] " not in asked[0]
    assert "[19] " not in asked[1] and "[20] " in asked[1] and "Edit only paragraphs [26] to [50]" in asked[1]
    assert data["paras"][1] == "It rained and rained." and data["paras"][30] == "English for paragraph 30"
    assert data["polished"] == 1 and data["warnings"] == ["the English of [26] to [50] wasn't polished: declined"]


def test_a_line_that_comes_back_keeps_its_english(cfg, store):
    prayer = "照看海港的无名之灯啊，请为迷路的人留下最后一点光。"
    chapters = [store.chapter(1), store.chapter(2)]
    chapters[0].paras = ["老人低声念道：", f"“{prayer}”"]
    chapters[1].paras = ["艾伦想起了那句话。", f"“{prayer.replace('，', '!')}”", "雨停了。"]
    store.replace_chapters(chapters)
    cfg.polish = True

    def h(req):
        if req.system == prompts.POLISH_SYSTEM:
            return "[2] A reworded prayer."
        return fake_translate(req.user)
    tr = make_stage("translate", cfg, store)
    assert "LINES SEEN BEFORE" not in tr.prepare(chapters[0]).request.user
    assert "LINES SEEN BEFORE" not in tr.prepare(chapters[1]).request.user   # not translated yet
    key = tr.key(chapters[1])
    run_direct(tr, chapters, FakeBackend(h), log=lambda *a: None)
    assert store.output_data("translate", 1)["paras"][2] == "A reworded prayer."   # its first time
    assert store.output_data("translate", 2)["paras"][2] == "English for paragraph 2"
    assert "\n  Chapter 1: A reworded prayer." in tr.prepare(chapters[1]).request.user
    assert tr.key(chapters[1]) == key
    # An earlier chapter translated from a source that has changed since doesn't line up.
    chapters[0].paras.insert(0, "雨夜。")
    store.replace_chapters(chapters)
    assert "LINES SEEN BEFORE" not in make_stage("translate", cfg, store).prepare(chapters[1]).request.user


def translate(cfg, store, seqs, h, **kw):
    fake = FakeBackend(h)
    st = run_direct(make_stage("translate", cfg, store), store.chapters(seqs), fake, log=lambda *a: None, **kw)
    return st, fake


def test_a_late_name_costs_only_the_paragraphs_that_lack_it(cfg, store):
    translate(cfg, store, None, handler)
    before = store.output_data("translate", 1)["paras"]

    # The English already says it: nothing is asked.
    store.upsert_term(Term(zh="窗前", en="paragraph", status="decided"))
    tr = make_stage("translate", cfg, store)
    assert [c.seq for c in tr.pending(store.chapters())] == [1]
    assert tr.settle(store.chapters()) == 1 and tr.pending(store.chapters()) == []

    # It doesn't: one request, for that paragraph alone, and the rest of the chapter stays.
    store.upsert_term(Term(zh="街灯", en="streetlamps", status="decided"))
    tr = make_stage("translate", cfg, store)
    assert tr.settle(store.chapters()) == 0

    def h(req):
        assert req.system == prompts.REPAIR_SYSTEM and "[2] glossary: 街灯 is 'streetlamps'" in req.user
        assert "Output only paragraphs [2]." in req.user and "[1] 雨" not in req.user
        return "[1] Not asked for.\n[2] In paragraph two Allen Gray saw the streetlamps of Ashport."
    fake = FakeBackend(h)
    run_direct(tr, tr.pending(store.chapters()), fake, log=lambda *a: None)
    data = store.output_data("translate", 1)
    assert len(fake.requests) == 1 and data["warnings"] == []
    assert data["paras"] == before[:2] + ["In paragraph two Allen Gray saw the streetlamps of Ashport."] + before[3:]
    assert make_stage("translate", cfg, store).pending(store.chapters()) == []


def test_glossary_changes_that_call_for_a_look(cfg, store):
    translate(cfg, store, None, handler)
    tr = make_stage("translate", cfg, store)
    ch = store.chapter(1)
    made = json.loads(store.output("translate", 1)["made"])

    def issues(*terms):
        for t in terms:
            store.upsert_term(t)
        stage = make_stage("translate", cfg, store)
        return [str(i) for i in stage.behind(ch, made, store.output_data("translate", 1))]
    assert issues() == []
    assert issues(Term(zh="灰港", en="Ashport", status="confirmed", note="a harbour town")) == \
        ["[2] glossary: the note for 灰港 (Ashport) is now: a harbour town"]
    assert "now 'Greyport', not 'Ashport'" in issues(Term(zh="灰港", en="Greyport", status="confirmed"))[0]
    assert "no longer a fixed term" in issues(Term(zh="灰港", en=None, status="rejected"))[0]
    assert "only as the name" in issues(
        Term(zh="灰港", en="Ashport", status="confirmed", category="contextual", note="the harbour city"))[0]
    # A name with capitals isn't there because the ordinary word is.
    issues(Term(zh="灰港", en="Ashport", status="confirmed", note="the harbour city"))
    assert issues(Term(zh="雨下", en="Paragraph", status="decided")) == \
        ["[1] glossary: 雨下 is 'Paragraph' in the glossary now"]
    assert tr.behind(ch, made, {"paras": ["one"]}) is None


def test_a_changed_model_still_does_the_whole_chapter_again(cfg, store):
    translate(cfg, store, [1], handler)
    cfg.models["translate"] = "claude-other"
    store.upsert_term(Term(zh="窗前", en="paragraph", status="decided"))
    tr = make_stage("translate", cfg, store)
    assert tr.settle(store.chapters()) == 0
    assert tr.start(store.chapter(1)).request.system == prompts.TRANSLATE_SYSTEM


def test_chapters_from_before_the_record_was_kept(cfg, store):
    translate(cfg, store, [1, 2], handler)
    with store.tx() as c:
        c.execute("UPDATE outputs SET made='', created_at='2020-01-01 00:00:00'")
        c.execute("UPDATE terms SET updated_at='2019-01-01 00:00:00'")
    store.upsert_term(Term(zh="窗前", en="paragraph", status="decided"))   # found since
    tr = make_stage("translate", cfg, store)
    assert tr.settle(store.chapters()) == 1 and tr.pending(store.chapters([1, 2])) == []
    assert all(json.loads(r["made"])["terms"] for r in store.outputs("translate").values())
    # One that nothing newer explains (another version's prompt, say) is done again whole.
    with store.tx() as c:
        c.execute("UPDATE outputs SET made='', key='old' WHERE seq=2")
    tr = make_stage("translate", cfg, store)
    assert tr.settle(store.chapters()) == 0
    assert tr.start(store.chapter(2)).request.system == prompts.TRANSLATE_SYSTEM


def test_recaps_are_redone_only_when_a_name_in_them_changed(cfg, store):
    run_direct(make_stage("summarize", cfg, store), store.chapters([1]), FakeBackend(handler), log=lambda *a: None)

    def settled(**kw):
        store.upsert_term(Term(status="decided", **kw))
        return make_stage("summarize", cfg, store).settle(store.chapters([1])) == 1
    assert settled(zh="街灯", en="streetlamps")                             # not somebody
    assert not settled(zh="窗前", en="Mr. Window", category="person")       # nobody the recap mentions
    assert settled(zh="窗前", en="Allen", category="person")
    assert not settled(zh="灰港", en="Greyport")                            # the recap says Ashport


def test_an_outage_is_waited_out(cfg, store):
    state = {"down": True}
    slept = []

    def h(req):
        if state["down"]:
            raise UnreachableError("ECONNREFUSED")
        return handler(req)

    def sleep(s):
        slept.append(s)
        state["down"] = len(slept) < 2
    st, _ = translate(cfg, store, [1, 2], h, sleep=sleep, now=lambda: 1000.0)
    assert st.done == 2 and st.failed == [] and slept == [UNREACHABLE_WAIT + 60] * 2
    state["down"] = True
    st, _ = translate(cfg, store, [4], h, wait_on_limit=False)
    assert isinstance(st.later, UnreachableError) and st.later_seq == 4 and st.failed == []


def test_a_reply_that_is_not_json_costs_one_chapter(cfg, store):
    fake = FakeBackend(lambda r: "I can't do that" if "敲门声" in r.user else handler(r))
    st = run_direct(make_stage("extract", cfg, store), store.chapters(), fake, log=lambda *a: None)
    assert st.done == 4 and len(st.failed) == 1 and "Chapter 2" in st.failed[0]
    # A decision is asked for once more, and what came back is kept.
    replies = iter(["oops", None])
    store.upsert_term(Term(zh="街灯", en=None, status="candidate", freq=3))
    fake = FakeBackend(lambda r: next(replies) or handler(r))
    assert decide(cfg, store, fake, log=lambda *a: None).decided == 1 and len(fake.requests) == 2


def test_talk_under_a_paragraph_stays_out_of_the_book(cfg, store):
    def h(req):
        if req.system == prompts.REPAIR_SYSTEM:
            assert "[3] stray" in req.user
            return "[3] Fixed, with Lamplighters.\n\nThat should do it."
        return fake_translate(req.user) + "\n\nI hope this helps!\n</chapter>"
    translate(cfg, store, [1], h)
    data = store.output_data("translate", 1)
    assert data["paras"][3] == "Fixed, with Lamplighters." and data["warnings"] == []


def test_an_unreadable_check_is_not_a_clean_one(cfg, store):
    cfg.polish = cfg.review = True
    ch = store.chapter(1)
    ch.paras = [f"雨下了{'很' * n}久。" for n in range(1, 71)]
    store.replace_chapters([ch])
    asked = []

    def h(req):
        if req.system == prompts.POLISH_SYSTEM:
            return "[1] It rained and rained.\n[60] It rained on and on."
        if req.system == prompts.REVIEW_SYSTEM:
            asked.append(req)
            assert req.schema == prompts.REVIEW_SCHEMA
            if "Check only paragraphs [0] to [35]" in req.user:
                return "Looks good to me."
            return mistakes(p2="out of its section", p40="it says snow")
        if req.system == prompts.REPAIR_SYSTEM:
            return "[40] It rained for ages."
        return fake_translate(req.user)
    translate(cfg, store, [1], h)
    data = store.output_data("translate", 1)
    assert len(asked) == 3 and "[41] " in asked[0].user and "[42] " not in asked[0].user
    assert data["paras"][1] == "English for paragraph 1"        # its polish was never checked
    assert data["paras"][60] == "It rained on and on." and data["paras"][40] == "It rained for ages."
    assert data["paras"][2] == "English for paragraph 2"
    assert len(data["warnings"]) == 1 and "[1] to [35] wasn't checked" in data["warnings"][0]


def test_repairs_know_the_style_and_the_repeated_lines(cfg, store):
    line = "照看海港的无名之灯啊，请为迷路的人留下最后一点光。"
    chs = store.chapters([1, 2])
    for c in chs:
        c.paras = ["雨下了一整夜。", line]
    store.replace_chapters(chs)
    asked = []

    def h(req):
        if req.system == prompts.REPAIR_SYSTEM:
            asked.append(req.user)
            return fake_repair(req.user)
        return "[0] Title\n[1] Rain\n[2] Nameless lamp" if "Chapter 1\n" in req.user.split("STORY")[0] else "[0] T\n[1] Rain"
    translate(cfg, store, [1, 2], h)
    assert len(asked) == 1 and "LINES SEEN BEFORE" in asked[0] and "Nameless lamp" in asked[0]
    assert make_stage("translate", cfg, store).prepare(chs[0]).ctx["style"] in asked[0]


def test_story_taken_for_a_postscript_comes_back(cfg, store):
    chs = store.chapters(kinds=("chapter", "extra", "note"))
    story = [f"第{n}盏灯亮了。" for n in range(1, 20)]
    chs[0].paras, chs[0].stripped = chs[0].paras[:1], ["PS：求月票~"] + story
    chs[1].stripped = ["PS：谢谢大家。", "明天见。"]
    chs[3].stripped = ["ps：求保底月票"] + chs[3].paras * 15      # a second copy of the chapter
    store.replace_chapters(chs)
    translate(cfg, store, None, handler)
    keys = {s: r["key"] for s, r in store.outputs("translate").items()}
    assert [c.seq for c in restore_story(cfg, store)] == [chs[0].seq]
    back = store.chapter(chs[0].seq)
    assert back.paras[1:] == story and back.stripped == ["PS：求月票~"]
    tr = make_stage("translate", cfg, store)
    assert [c.seq for c in tr.pending(store.chapters())] == [chs[0].seq]
    assert {s: r["key"] for s, r in store.outputs("translate").items()} == keys
    assert restore_story(cfg, store) == []


def test_another_book_is_not_described_as_this_one(cfg, store):
    asked = []

    def h(req):
        asked.append(req)
        return json.dumps({"about": "A quiet mystery\nin a harbour town."})
    assert describe(cfg, store, FakeBackend(h)) == "" and not asked
    assert make_stage("translate", cfg, store).prepare(store.chapter(1)).request.system == prompts.TRANSLATE_SYSTEM
    cfg.title_zh = "测试书"
    for _ in range(2):
        assert describe(cfg, store, FakeBackend(h)) == "A quiet mystery in a harbour town."
    assert len(asked) == 1 and "雨下了一整夜" in asked[0].user
    for name in ("TRANSLATE", "REPAIR", "REVIEW", "POLISH", "EXTRACT", "DECIDE", "SUMMARIZE", "CONTEXTUAL"):
        text = prompts.for_book(getattr(prompts, name + "_SYSTEM"), cfg.title_zh, "A quiet mystery.")
        assert "The book is 测试书, a Chinese novel. A quiet mystery." in text
        assert not re.search("Lord of the Mysteries|Beyonder|tarot|Sequence|Victorian|Moriarty|Dunn", text, re.I)


def test_every_line_swapped_for_other_books_is_still_in_the_prompts():
    texts = [v for k, v in vars(prompts).items() if k.endswith("_SYSTEM")]
    assert all(any(ours in t for t in texts) for ours, _ in prompts._ELSEWHERE)


def test_a_prologue_goes_by_its_own_name(cfg, store, tmp_path):
    ch = store.chapter(1)
    ch.kind, ch.gnum, ch.number, ch.title = "extra", None, None, "楔子"
    store.replace_chapters([ch] + store.chapters([2]))
    assert label(ch) == "楔子"
    translate(cfg, store, None, lambda r: fake_translate(r.user).replace("[0] English for paragraph 0", "[0] Prologue"))
    path = str(tmp_path / "out.epub")
    write_epub(store, path, None, title="Test", author="A")
    with zipfile.ZipFile(path) as z:
        nav = z.read("OEBPS/nav.xhtml").decode()
    assert "Prologue" in nav and "Side Story" not in nav
