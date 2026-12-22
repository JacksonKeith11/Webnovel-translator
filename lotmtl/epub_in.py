"""Read a Chinese web-novel EPUB into a clean list of chapters.

The EPUB is only a container. What the pipeline needs is, per spine document:
what kind of thing it is (part divider, numbered chapter, side story, author's
note), its chapter number, its title, and its paragraphs with reader-site and
author-note debris removed. Everything here is deterministic; no model is used.
"""
from __future__ import annotations

import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

from .textutil import cn_to_int, has_cjk, normalize_space

_BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre"}
_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


@dataclass
class Doc:
    href: str
    blocks: list[tuple[str, str]]  # (tag, text) in reading order
    is_nav: bool = False


@dataclass
class Chapter:
    seq: int                 # position among kept documents, 1-based, stable for this EPUB
    kind: str                # chapter | extra | note
    part: int                # part (部) index, 0 before the first divider
    part_title: str          # e.g. 小丑
    number: int | None       # 第N章 number as printed; it restarts in every part
    gnum: int | None         # running number across the whole book, None for extras and notes
    title: str               # descriptive title, number prefix and thank-you notes removed
    paras: list[str]
    href: str = ""
    stripped: list[str] = field(default_factory=list)  # author-note paragraphs removed

    @property
    def text(self) -> str:
        return "\n".join(self.paras)


class _BlockParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, str]] = []
        self._stack: list[str] = []
        self._buf: list[str] = []
        self._skip = 0  # inside <script>/<style>/<head>

    def _flush(self, tag: str) -> None:
        text = normalize_space("".join(self._buf))
        self._buf = []
        if text:
            self.blocks.append((tag, text))

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head", "title"):
            self._skip += 1
            return
        if tag in _BLOCK_TAGS:
            self._flush(self._stack[-1] if self._stack else "p")
            self._stack.append(tag)
        elif tag == "br":
            # A <br> inside a block separates paragraphs in many scraped EPUBs.
            self._flush(self._stack[-1] if self._stack else "p")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head", "title"):
            self._skip = max(0, self._skip - 1)
            return
        if tag in _BLOCK_TAGS:
            self._flush(tag)
            if tag in self._stack:
                while self._stack and self._stack.pop() != tag:
                    pass

    def handle_data(self, data):
        if not self._skip:
            self._buf.append(data)

    def close(self):
        super().close()
        self._flush(self._stack[-1] if self._stack else "p")


def read_epub(path: str) -> list[Doc]:
    """Return the spine documents of an EPUB, in reading order."""
    with zipfile.ZipFile(path) as z:
        container = ET.fromstring(z.read("META-INF/container.xml"))
        rootfile = container.find(".//{*}rootfile")
        if rootfile is None:
            raise ValueError("EPUB has no rootfile in META-INF/container.xml")
        opf_path = rootfile.attrib["full-path"]
        opf_dir = posixpath.dirname(opf_path)
        opf = ET.fromstring(z.read(opf_path))
        manifest = {}
        for item in opf.iterfind(".//{*}manifest/{*}item"):
            manifest[item.attrib["id"]] = (
                posixpath.normpath(posixpath.join(opf_dir, item.attrib["href"])),
                "nav" in item.attrib.get("properties", "").split(),
            )
        docs = []
        for ref in opf.iterfind(".//{*}spine/{*}itemref"):
            href, is_nav = manifest[ref.attrib["idref"]]
            raw = z.read(href).decode("utf-8", errors="replace")
            p = _BlockParser()
            p.feed(raw)
            p.close()
            docs.append(Doc(href=href, blocks=p.blocks, is_nav=is_nav))
        return docs


_NUM = r"[0-9０-９零〇○一二三四五六七八九十百千万两兩萬]+"
_PART = re.compile(rf"第\s*({_NUM})\s*(?:部|卷|冊|册)\s*[：:·\s]*([^\s\]=\-—]*)")
# How a book numbers its chapters. The one that fits the most headings is used for the whole book.
_SCHEMES = [re.compile(p, re.I) for p in (
    rf"第\s*(?P<n>{_NUM})\s*章\s*[：:、.\s]*(?P<title>.*)$",
    rf"第\s*(?P<n>{_NUM})\s*回(?!合)\s*[：:、.\s]*(?P<title>.*)$",
    rf"第\s*(?P<n>{_NUM})\s*[节節](?![课課日目])\s*[：:、.\s]*(?P<title>.*)$",
    rf"第\s*(?P<n>{_NUM})\s*[话話]\s*[：:、.\s]*(?P<title>.*)$",
    rf"第\s*(?P<n>{_NUM})\s*[集幕]\s*[：:、.\s]*(?P<title>.*)$",
    r"chapter\s+(?P<n>\d+)\s*[：:、.\-\s]*(?P<title>.*)$",
)]
# "12、雨夜", "003 夜行", "（十二）": too like a list to trust outside a heading, or only once in a book.
_BARE = re.compile(r"\s*[（(【\[]?(?P<n>\d{1,4}|[一二三四五六七八九十百]+)[】）)\]]?(?:\s*[、.．:：\-—_]\s*|\s+|$)(?P<title>.*)$")
# What may stand before the number in a heading: a volume, "正文", or anything set off by a space or mark.
_BEFORE = re.compile(r"(?:正文|.*[\s：:\-—_·|])?")
# Notes to readers that sit where a chapter would: leave notices, part wrap-ups,
# the afterword, "new book is out". Matched on the title of an unnumbered document.
_NOTE_TITLE = re.compile(r"请假|感言|总结|新书|上架|月票|通知|说明|公告|抽奖|致谢|感谢|诈尸|单章|更新|休息|暂停|推迟"
                         r"|后记|後記|[说聊]\S{0,2}几句|版权|版權|目录|目錄|简介|簡介|封面|作者")
_NOTE_WORDS = ("更新", "月票", "请假", "读者", "书友", "订阅", "码字", "存稿", "推荐票", "加更", "断更", "打赏",
               "新书", "卡文", "盟主")
# Side stories, kept for translation wherever they appear.
_EXTRA_TITLE = re.compile(r"番外|外传|外傳|日常")
# Parts of the story itself that books leave unnumbered. They need no "Side Story" before them.
STORY_TITLE = re.compile(r"^\s*[【\[（(]?(?:楔子|序章|序幕|序曲|引子|尾声|尾聲|终章|終章|终幕|終幕|末章|间章|間章|幕间|幕間|"
                         r"插曲|过场|過場|前传|前傳|后传|後傳)")
# Parenthetical thank-you or bonus-update notes appended to chapter titles.
_TITLE_NOTE = re.compile(r"\s*[（(][^（）()]*(感谢|打赏|加更|盟主|月票|万赏|求票|补更)[^（）()]*[）)]")
_RULE = re.compile(r"\s*[—\-=_*~]{3,}\s*")    # a line drawn under a heading, or run into it
# The start of an author's postscript; it and everything after it is dropped.
_PS = re.compile(r"^\s*(PS|ps|Ps|ＰＳ|Ｐｓ|P\.S\.?)\s*[：:．.，,]")
_JUNK_PARA = re.compile(r"^[（(]?\s*(本章完|未完待续|待续)\s*[）)]?[。.!！]*$")
_GUTENBERG = re.compile(r"\*\*\* ?(START|END) OF TH")
# Bumped when split_author_notes improves, so a caller can look again at what a stored book had left out.
NOTES_VERSION = "notes-2"
NOTE_MAX = 12   # paragraphs a postscript can run to; the longest seen in a 1,400-chapter book is 10


def clean_title(title: str) -> str:
    return normalize_space(_RULE.sub(" ", _TITLE_NOTE.sub("", title)))


def split_author_notes(paras: list[str]) -> tuple[list[str], list[str]]:
    """Split off an author's postscript: a "PS：" paragraph and what follows it. An author can also
    open a chapter with one, so when more follows than a note has, only the line itself goes,
    unless what follows is the chapter over again, as a bad scrape can have it."""
    kept, gone = [], []
    for i, p in enumerate(paras):
        if _PS.match(p):
            rest = paras[i:]
            before = set(kept)
            if len(rest) <= NOTE_MAX or sum(q in before for q in rest) * 2 > len(rest):
                return kept, gone + rest
            gone.append(p)
        else:
            kept.append(p)
    return kept, gone


@dataclass
class _Section:
    """A stretch of the book under one heading."""
    href: str
    heading: str
    body: list[str]
    number: int | None = None     # set when the heading is a chapter's
    title: str = ""
    before: str = ""              # what stood before the number, or in headings above it: a volume, perhaps

    @property
    def is_chapter(self) -> bool:
        return self.number is not None


class _Numbering:
    """How this book numbers its chapters, and whether as headings or as ordinary paragraphs."""

    def __init__(self, docs: list[Doc]):
        heads = [t for d in docs for tag, t in d.blocks if tag in _HEADING_TAGS]
        paras = [t for d in docs for tag, t in d.blocks if tag not in _HEADING_TAGS and tag != "li"]

        def best(texts, schemes, match):
            counts = [(sum(match(s, t) is not None for t in texts), -i) for i, s in enumerate(schemes)]
            n, i = max(counts)
            return n, schemes[-i]
        in_heads, scheme = best(heads, _SCHEMES, self._heading)
        in_paras, other = best(paras, _SCHEMES, self._line)
        self.in_paras = in_paras > 2 * in_heads
        self.scheme = other if self.in_paras else scheme if in_heads else None
        if self.scheme is None and best(heads, [_BARE], self._heading)[0] > 1:
            self.scheme = _BARE

    @staticmethod
    def _heading(scheme: re.Pattern, text: str) -> re.Match | None:
        if scheme is _BARE:
            return scheme.match(text)
        m = scheme.search(text)
        return m if m and _BEFORE.fullmatch(text[:m.start()]) else None

    @staticmethod
    def _line(scheme: re.Pattern, text: str) -> re.Match | None:
        """A paragraph that can only be a heading: short, no sentence, the number first."""
        text = _RULE.sub(" ", text).strip()
        m = scheme.match(text)
        if not m or len(text) > 45 or re.search(r"[。！？；…”」;]", text):
            return None
        apart = m["title"] == "" or text[:m.start("title")][-1:] in tuple(" ：:、.")
        return m if apart or (scheme is _SCHEMES[0] and len(text) <= 25 and "，" not in text) else None

    def match(self, tag: str, text: str) -> re.Match | None:
        if self.scheme is None or (tag in _HEADING_TAGS) == self.in_paras or tag == "li":
            return None
        return (self._line if self.in_paras else self._heading)(self.scheme, text)


def _sections(docs: list[Doc], numbering: _Numbering) -> list[_Section]:
    """Cut the documents at the book's headings. Usually each is a chapter, but a file can hold
    several, or break off in the middle of one that the next file goes on with."""
    out: list[_Section] = []
    for doc in docs:
        if doc.is_nav or not any(has_cjk(t) for _, t in doc.blocks):
            continue
        marks = [(i, m) for i, (tag, t) in enumerate(doc.blocks) if (m := numbering.match(tag, t))]
        first = marks[0][0] if marks else len(doc.blocks)
        lead = doc.blocks[:first]
        head = next((i for i, (tag, _) in enumerate(lead) if tag in _HEADING_TAGS), None)
        body = [t for i, (_, t) in enumerate(lead) if i != head]
        if head is None and lead and STORY_TITLE.match(lead[0][1]) and len(lead[0][1]) <= 20:
            head, body = 0, body[1:]
        opening: list[str] = []
        above = ""
        if not marks or numbering.in_paras:
            if head is not None:
                out.append(_Section(doc.href, lead[head][1], body))
            elif out:
                out[-1].body += body
        else:   # what stands over the first chapter's heading: the book's title, a volume's, or some text
            above = " ".join(t for tag, t in lead if tag in _HEADING_TAGS)
            opening = [t for tag, t in lead if tag not in _HEADING_TAGS]
        for k, (i, m) in enumerate(marks):
            end = marks[k + 1][0] if k + 1 < len(marks) else len(doc.blocks)
            text = doc.blocks[i][1]
            sec = _Section(doc.href, text, opening + [t for _, t in doc.blocks[i + 1:end]],
                           cn_to_int(m["n"]) or 0, m["title"], f"{above} {text[:m.start()]}".strip())
            opening, above = [], ""
            last = out[-1] if out else None
            if last and last.is_chapter and not last.body and last.number == sec.number:
                sec.title, sec.before = sec.title or last.title, sec.before or last.before
                out.pop()   # the same heading twice
            out.append(sec)
    # A list of contents is headings with nothing under them.
    return [s for s in out if s.body or not (s.is_chapter and numbering.in_paras)]


def _is_note(title: str, paras: list[str]) -> bool:
    """Whether an unnumbered document between chapters is the author talking to readers."""
    text = title + "\n".join(paras)
    words = sum(w in text for w in _NOTE_WORDS)
    return bool(_NOTE_TITLE.search(title)) or words > 1 or (words == 1 and len(text) < 400)


def _without_licence(docs: list[Doc]) -> list[Doc]:
    """The documents without what Project Gutenberg prints before and after a book."""
    marks = {m[1]: (d, b) for d, doc in enumerate(docs) for b, (_, t) in enumerate(doc.blocks)
             if (m := _GUTENBERG.match(t))}
    if set(marks) != {"START", "END"}:
        return docs
    return [Doc(doc.href, [x for b, x in enumerate(doc.blocks) if marks["START"] < (d, b) < marks["END"]], doc.is_nav)
            for d, doc in enumerate(docs)]


def classify(docs: list[Doc]) -> list[Chapter]:
    """Turn spine documents into chapters, dropping covers, navigation and front matter."""
    docs = [d for d in _without_licence(docs) if d.blocks]
    sections = _sections(docs, _Numbering(docs))
    if not any(s.is_chapter for s in sections):
        # No numbering to go by: every document with a chapter's worth of text is one.
        for s in sections:
            if sum(map(len, s.body)) >= 200 and not (_NOTE_TITLE.search(s.heading) or STORY_TITLE.match(s.heading)):
                s.number, s.title = 1 + sum(x.is_chapter for x in sections), s.heading
    first = next((i for i, s in enumerate(sections) if s.is_chapter), len(sections))
    last = max((i for i, s in enumerate(sections) if s.is_chapter), default=0)
    out: list[Chapter] = []
    part, part_title = 0, ""
    for i, s in enumerate(sections):
        pm = _PART.search(s.before if s.is_chapter else s.heading)
        if pm and (s.is_chapter or len(s.body) <= 1 or sum(map(len, s.body)) <= 100 and not _NOTE_TITLE.search(s.heading)):
            index, name = cn_to_int(pm.group(1)) or part + 1, pm.group(2).strip()
            if (index, name) != (part, part_title):
                part, part_title = index, name
            if not s.is_chapter:
                continue
        paras = [p for p in s.body if not _JUNK_PARA.match(p)]
        if paras and _RULE.fullmatch(paras[0]):
            paras = paras[1:]
        if s.is_chapter:
            kind, title = "chapter", s.title
        else:
            title = s.heading
            if STORY_TITLE.match(title):
                kind = "extra"
            elif i < first:
                continue  # front matter: the book's own title page and blurb
            elif _EXTRA_TITLE.search(title):
                kind = "extra"
            elif i > last:   # after the ending: side stories, and the author's farewells
                kind = "note" if _NOTE_TITLE.search(title) else "extra"
            else:
                kind = "note" if _is_note(title, paras) else "extra"
            if not paras:
                continue
        kept, stripped = split_author_notes(paras)
        gnum = sum(1 for c in out if c.kind == "chapter") + 1 if kind == "chapter" else None
        out.append(Chapter(
            seq=len(out) + 1, kind=kind, part=part, part_title=part_title,
            number=s.number, gnum=gnum, title=clean_title(title), paras=kept,
            href=s.href, stripped=stripped,
        ))
    return out


def numbering_problems(chapters: list[Chapter]) -> list[str]:
    """Gaps and duplicates in 第N章 numbering within each part, which usually mean a
    bad source. Numbering restarts at 1 in every part, so parts are checked apart."""
    problems = []
    for part in sorted({c.part for c in chapters}):
        nums = [c.number for c in chapters
                if c.part == part and c.kind == "chapter" and c.number is not None]
        seen: set[int] = set()
        for n in nums:
            if n in seen:
                problems.append(f"part {part}: chapter {n} appears more than once")
            seen.add(n)
        if nums:
            missing = sorted(set(range(min(nums), max(nums) + 1)) - seen)
            if missing:
                shown = ", ".join(map(str, missing[:20])) + (" ..." if len(missing) > 20 else "")
                problems.append(f"part {part}: {len(missing)} chapter number(s) missing: {shown}")
    return problems
