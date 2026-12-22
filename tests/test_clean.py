"""Taking reader-site debris out of the source. The story lines are invented."""
from lotmtl.clean import clean
from lotmtl.epub_in import Chapter
from lotmtl.llm import FakeBackend
from lotmtl.runner import run_direct
from lotmtl.stages import clean_store, make_stage


def book(*paras: str, title: str = "雨夜") -> list[Chapter]:
    return [Chapter(1, "chapter", 1, "灯", 1, 1, title, ["雨下了一整夜。", "老人没有说话。", *paras])]


def cleaned(*paras: str, **kw) -> list[str]:
    chs = book(*paras, **kw)
    clean(chs)
    once = list(chs[0].paras)
    assert not clean(chs) and chs[0].paras == once   # twice changes nothing
    return once[2:]


def test_adverts_are_dropped():
    assert cleaned("请记住本书首发域名：。手机版阅读网址：", "他走了。", "搜索()，看更新最快的书！", "https:",
                   "亲,点击进去,给个好评呗,分数越高更新越快!", "一秒记住【】", "try{content1;}catch(ex){}",
                   'data-ad-slot="123">', "最新网址：", "灯匠传奇第八章雨夜有声小说在线收听", "<content>") == ["他走了。"]


def test_a_stuck_advert_leaves_its_sentence():
    assert cleaned("“现在就开始。”到本站看书请使用最新域名", "最新网址： 灯亮了。", "他抬起头。手机端 https://",
                   "“走吧。 https://”", "“一杯茶。【wWw.,新,思,路,中,文,网,】”", "八点。☆☆WWW.!!.om新~思~路~中~文~网~☆☆",
                   "“灯[顶点 fo]塔……”", "他点头。&1t;i>&1t;/i>", "（） 雨停了。", "灯匠传奇第十二章雨夜老人提着灯。") == [
        "“现在就开始。”", "灯亮了。", "他抬起头。", "“走吧。”", "“一杯茶。”", "八点。", "“灯塔……”", "他点头。", "雨停了。", "老人提着灯。"]


def test_the_story_is_left_alone():
    story = ["……", "“%#@&&*（（）（）……”", "* * *", "“下午好~”", "他在网上看过这本小说。", "他一秒记住了她的脸。",
             "【灯塔已熄灭】", "XXXX！", "“拜托，老板……”", "灯匠传奇", "PS是一种修图软件，他心想，这时灯灭了。"]
    chs = book(*story, *["雨还在下。"] * 20)
    assert not clean(chs)


def test_a_link_takes_its_label_with_it():
    assert cleaned("他走了。", "灯匠传奇", "https:") == ["他走了。"]
    assert cleaned("他走了。", "灯匠传奇 https://") == ["他走了。"]


def test_notes_whose_ps_was_mangled():
    for note in ("ps先更后改。", "s周一求月票~", "PS1：双倍期间求月票~", "：第二更求月票~", "p:2：求推荐票"):
        chs = book("他走了。", note, "新书上架了。")
        clean(chs)
        assert chs[0].paras[2:] == ["他走了。"] and chs[0].stripped == [note, "新书上架了。"]
    # One that introduces a scene the author wrote is left for the translator to judge.
    assert cleaned("他走了。", "PS1：写得不错。", "PS2：也可以这样写：", "灯灭了。") == [
        "他走了。", "PS1：写得不错。", "PS2：也可以这样写：", "灯灭了。"]


def test_cleaning_a_store_keeps_the_work_done(cfg, store):
    chs = store.chapters([1, 2, 5])
    whole, stuck, plain = chs
    whole.paras.insert(1, "请记住本书首发域名：。手机版阅读网址：")
    stuck.paras[0] += "到本站看书请使用最新域名"
    store.replace_chapters(chs)

    def translate(req):
        rows = req.user.split("[0] is the title):\n")[1].splitlines()
        return "\n".join(f"[{n}] Line {n}, Allen Gray, Ashport, Lamplighters" for n in range(len(rows)))
    tr = make_stage("translate", cfg, store)
    run_direct(tr, chs, FakeBackend(translate), log=lambda *a: None)
    assert not tr.pending(chs)
    done = clean_store(cfg, store)
    assert [d[:2] for d in done.dropped] == [(whole.seq, 2)] and [d[:2] for d in done.trimmed] == [(stuck.seq, 1)]
    paras = store.output_data("translate", whole.seq)["paras"]
    assert len(paras) == len(store.chapter(whole.seq).paras) + 1 and [p[:6] for p in paras[:3]] == ["Line 0", "Line 1", "Line 3"]
    assert [c.seq for c in make_stage("translate", cfg, store).pending(store.chapters())] == [stuck.seq]
    assert not clean_store(cfg, store)
