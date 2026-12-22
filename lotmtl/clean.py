"""Taking reader-site debris out of a scraped source text.

A scraped EPUB carries more than the novel: "remember this site's address" as a paragraph of its own
or stuck to the end of a sentence, a site's name spliced into the middle of one, leftover HTML and
script, and the author's vote requests with their "PS" half eaten. Left in, each is an advert the
translator has to notice.

Every rule names something no novel says, and what is left of a paragraph is kept. Everything here
is deterministic, and running it twice changes nothing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .epub_in import Chapter

# Bumped when the rules improve, so a caller can clean an already-stored book again.
CLEAN_VERSION = "clean-1"

# A paragraph with one of these in it is an advert from end to end.
_ADVERT = re.compile(
    r"手机版阅读网址|本书首发域名|记住本站|本站地址|全新改版升级地址|给个好评呗|防盗错误内容|收藏本站"
    r"|更新最快的书|无弹窗|[一1]秒记住\s*(?:[：:【]|$)|^txt下载地址|^最新网址：?\s*$|最快更新.{0,20}最新章节"
    r"|^欢迎阅读《.*最新章节|^高速文字手打|^百度搜索小说|^推荐都市大神|有声小说在线收听$")
_ADVERT_MAX = 90    # longer than any of them; a real paragraph that long is not dropped whole

_SITE = r"(?:[wW]{3}|中\W?文\W?网|看书网|小说网)"
_PIECES = re.compile("|".join((
    r"&1t;/?[a-z1]+[^&>\u3400-\u9fff]*>",                    # &lt;/p> with its l read as a 1
    r"try\{.*?\}catch\(\w*\)\{\}", r"data-ad-\w+=\"[^\"]*\"", r"ahref=\"[^\"]*\"\s*target=\"[^\"]*\"/a",
    r"到本站看书请使用最新域名", r"更新最快电脑端\S*", r"^最新网址：\s*", r"）?书友们快关注起来吧！?", r"看。毛线、中文网",
    r"\s*(?:手机端\s*)?https?:[!-~]*",
    rf"[★☆]+[^★☆]*{_SITE}[^★☆]*(?:[★☆]+|$)", r"[★☆]+[wW]{3}\W*$",
    rf"【[^】]*{_SITE}[^】]*】", rf"\{{[^}}]*{_SITE}[^}}]*\}}",
    r"\[(?:顶点|男人|随_?梦)[^\]]{0,6}\](?:a|[\u0400-\u04ff]+)?",
    r"[□~]*随\W?梦\W{0,2}小\W?说\S*$", r"□?U看书\s*[wWｗ]{3}\S*\s?",
    r"^(?:（\s*）|\(\s*\)|【\s*】)\s*|(?:（\s*）|\(\s*\)|【\s*】)$",   # what an advert's link leaves behind
    r"(?<=[。！？”])\.\.$",
)))
_CODE = re.compile(r"(?=.*[{}_=/<>;])[\x20-\x7e]+|[a-z]{8,}\d?")
_LINK = re.compile(r"https?:[!-~]*")
_ENDS = tuple("。！？…”’」』：；—）~～.!?*")

# An author's note whose "PS：" lost a letter or its colon, or gained a number.
_NOTE = re.compile(r"\s*(?:[pP][sS]\s*\d?|[ps]\s*[:：]?\s*\d?)\s*(?:[：:]|(?=[\u3400-\u9fff]))"
                   r"|\s*：.*(?:月票|推荐票)")


@dataclass
class Cleaned:
    # Paragraphs count from 1, as they stood before the cleaning.
    dropped: list[tuple[int, int, str]] = field(default_factory=list)        # (seq, paragraph, text)
    trimmed: list[tuple[int, int, str, str]] = field(default_factory=list)   # (seq, paragraph, before, after)

    def __bool__(self) -> bool:
        return bool(self.dropped or self.trimmed)


def clean_paragraph(p: str, title: str = "") -> str:
    """The paragraph without its debris; empty if it was nothing else."""
    if len(p) <= _ADVERT_MAX and _ADVERT.search(p) or _CODE.fullmatch(p):
        return ""
    kept = p
    if title:   # the book's name, the chapter's number and its title, run into the first sentence
        kept = re.sub(rf"^(?:\S{{2,8}}?|第[一二三四五六七八九十]+部\s*)?第[零〇一二三四五六七八九十百千两\d]+章\s*{re.escape(title)}\s*", "", kept)
    kept = _PIECES.sub("", kept).replace(".asxs.", "起点")   # a site's code for its rival's name
    if kept == p:
        return p
    kept = kept.strip()
    return "" if kept in ("", "。") or is_label(kept) else kept


def is_label(p: str) -> bool:
    """Whether a line beside a link is only its label (the book's name, a site's), not a sentence."""
    return len(p) < 10 and not p.endswith(_ENDS)


def clean(chapters: list[Chapter]) -> Cleaned:
    """Clean the chapters in place."""
    done = Cleaned()
    for c in chapters:
        paras: list[tuple[int, str]] = []
        for n, p in enumerate(c.paras, 1):
            kept = clean_paragraph(p, c.title)
            if _LINK.fullmatch(p) and paras and is_label(paras[-1][1]):
                done.dropped.append((c.seq, *paras.pop()))
            if not kept:
                done.dropped.append((c.seq, n, p))
                continue
            paras.append((n, kept))
            if kept != p:
                done.trimmed.append((c.seq, n, p, kept))
        # A note runs to the end of its chapter, so only look for one near there.
        near = max(len(paras) // 2, len(paras) - 12)
        note = next((i for i in range(near, len(paras)) if _NOTE.match(paras[i][1])), len(paras))
        if any(_NOTE.match(p) and p.endswith("：") for _, p in paras[note:]):
            note = len(paras)   # it introduces something the author wrote: the translator's call
        done.dropped += [(c.seq, n, p) for n, p in paras[note:]]
        c.stripped = c.stripped + [p for _, p in paras[note:]]
        c.paras = [p for _, p in paras[:note]]
    return done
