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


_PART = re.compile(r"第\s*([一二三四五六七八九十百零两\d０-９]+)\s*部\s*[：:·\s]*([^\s\]=\-—]*)")
_CHAPTER = re.compile(r"^\s*第\s*([0-9０-９零〇一二三四五六七八九十百千万两]+)\s*章\s*[：:、.\s]*(.*)$")
# Notes to readers that sit where a chapter would: leave notices, part wrap-ups,
# the afterword, "new book is out". Matched on the title of an unnumbered document.
_NOTE_TITLE = re.compile(r"请假|感言|总结|新书|上架|月票|通知|说明|公告|抽奖|致谢|感谢|诈尸|单章|更新|休息|暂停|推迟")
# Side stories, kept for translation wherever they appear.
_EXTRA_TITLE = re.compile(r"番外|外传|日常")
# Parenthetical thank-you or bonus-update notes appended to chapter titles.
_TITLE_NOTE = re.compile(r"\s*[（(][^（）()]*(感谢|打赏|加更|盟主|月票|万赏|求票|补更)[^（）()]*[）)]")
# The start of an author's postscript; it and everything after it is dropped.
_PS = re.compile(r"^\s*(PS|ps|Ps|ＰＳ|Ｐｓ|P\.S\.?)\s*[：:．.，,]")
_JUNK_PARA = re.compile(r"^[（(]?\s*(本章完|未完待续|待续)\s*[）)]?[。.!！]*$")


def clean_title(title: str) -> str:
    return normalize_space(_TITLE_NOTE.sub("", title))


def split_author_notes(paras: list[str]) -> tuple[list[str], list[str]]:
    """Split off a trailing author's postscript (a "PS：" paragraph and what follows)."""
    for i, p in enumerate(paras):
        if _PS.match(p):
            return paras[:i], paras[i:]
    return paras, []


def classify(docs: list[Doc]) -> list[Chapter]:
    """Turn spine documents into chapters, dropping covers, navigation and front matter."""
    out: list[Chapter] = []
    part, part_title = 0, ""
    for doc in docs:
        if doc.is_nav or not any(has_cjk(t) for _, t in doc.blocks):
            continue
        heading_idx = next((i for i, (tag, _) in enumerate(doc.blocks) if tag in _HEADING_TAGS), 0)
        heading = doc.blocks[heading_idx][1]
        body = [t for i, (_, t) in enumerate(doc.blocks) if i != heading_idx]

        pm = _PART.search(heading)
        if pm and len(body) <= 1:
            part = cn_to_int(pm.group(1)) or part + 1
            part_title = pm.group(2).strip()
            continue

        cm = _CHAPTER.match(heading)
        if cm:
            kind, number, title = "chapter", cn_to_int(cm.group(1)), cm.group(2)
        elif part == 0:
            continue  # front matter: the book's own title page and blurb
        else:
            # Unnumbered documents in the middle of a serial are almost always the
            # author talking to readers; side stories come after the ending or say so.
            kind, number, title = "unnumbered", None, heading

        paras = [p for p in body if not _JUNK_PARA.match(p)]
        kept, stripped = split_author_notes(paras)
        gnum = sum(1 for c in out if c.kind == "chapter") + 1 if kind == "chapter" else None
        out.append(Chapter(
            seq=len(out) + 1, kind=kind, part=part, part_title=part_title,
            number=number, gnum=gnum, title=clean_title(title), paras=kept,
            href=doc.href, stripped=stripped,
        ))
    last_chapter = max((c.seq for c in out if c.kind == "chapter"), default=0)
    for c in out:
        if c.kind == "unnumbered":
            after_end = c.seq > last_chapter
            if _EXTRA_TITLE.search(c.title) or (after_end and not _NOTE_TITLE.search(c.title)):
                c.kind = "extra"
            else:
                c.kind = "note"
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
