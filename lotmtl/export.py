"""Write the translation out as an EPUB 3 (with an EPUB 2 table of contents too,
for older readers). Optionally bilingual: each Chinese paragraph followed by its
English, which the one-to-one paragraph numbering makes exact."""
from __future__ import annotations

import html
import json
import re
import uuid
import zipfile
from dataclasses import dataclass

from .epub_in import STORY_TITLE, Chapter
from .store import TERM_ACTIVE, Store
from .validate import OMIT

# Part of what a caller compares to know its copy is current; bump when the layout changes.
EXPORT_VERSION = "export-4"

CSS = """\
body { font-family: serif; line-height: 1.5; margin: 0 4%; }
h1, h2 { text-align: center; font-weight: normal; margin: 2em 0 1em; }
h1.part { margin-top: 30%; }
p { text-indent: 1.4em; margin: 0 0 0.35em; }
p.zh { text-indent: 0; color: #666; font-size: 0.9em; margin-top: 0.8em; }
p.en { text-indent: 0; }
dl dt { font-weight: bold; margin-top: 0.6em; }
dl dd { margin: 0 0 0 1.2em; }
"""


def inline(text: str) -> str:
    """Escape text and turn *asterisk italics* into <em>."""
    s = html.escape(text, quote=False)
    return re.sub(r"\*(\S(?:[^*]*?\S)?)\*", r"<em>\1</em>", s)


def joins_next(src: str, en: str, next_src: str, next_en: str) -> bool:
    """Whether a lead-in and the quote after it belong in one paragraph. Chinese novels put
    他说道： and the speech on separate lines; English sets them together, or the speech seems to be
    someone else's. The Chinese colon decides it, however the English lead-in ends (She nodded.)."""
    return bool(src.rstrip().endswith(("：", ":")) and next_src.lstrip()[:1] in tuple("“‘「『\"'")
                and en.strip() and next_en.lstrip()[:1] in tuple("\"“'‘*"))


def _page(title: str, body: str) -> str:
    return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"'
            ' lang="en" xml:lang="en">\n<head><meta charset="utf-8"/>'
            f'<title>{html.escape(title)}</title>'
            '<link rel="stylesheet" type="text/css" href="style.css"/></head>\n'
            f'<body>\n{body}\n</body>\n</html>\n')


@dataclass
class Item:
    id: str
    href: str
    title: str
    part: int
    is_part: bool = False


def heading(ch: Chapter, title_en: str) -> str:
    if ch.kind == "chapter":
        return f"Chapter {ch.gnum}: {title_en}" if title_en else f"Chapter {ch.gnum}"
    if title_en and STORY_TITLE.match(ch.title):
        return title_en   # Prologue, Epilogue, Interlude
    return f"Side Story: {title_en}" if title_en else "Side Story"


def write_epub(store: Store, path: str, seqs: list[int], *, title: str, author: str,
               bilingual: bool = False, with_glossary: bool = True) -> tuple[int, list[int]]:
    """Write the translated chapters among `seqs`. Returns (written, untranslated seqs)."""
    chapters = store.chapters(seqs)
    trans = store.outputs("translate")
    items: list[Item] = []
    files: dict[str, str] = {}
    skipped: list[int] = []
    current_part = None
    for ch in chapters:
        row = trans.get(ch.seq)
        if row is None:
            skipped.append(ch.seq)
            continue
        paras = json.loads(row["data"])["paras"]
        if ch.part != current_part:
            current_part = ch.part
        if ch.part and f"part{ch.part}.xhtml" not in files:   # part 0 is a book, or a stretch, without parts
            t = store.term(ch.part_title)
            pname = f"Part {ch.part}" + (f": {t.en}" if t and t.en else
                                          (f": {ch.part_title}" if ch.part_title else ""))
            pid = f"part{ch.part}"
            files[f"{pid}.xhtml"] = _page(pname, f'<h1 class="part">{html.escape(pname)}</h1>')
            items.append(Item(pid, f"{pid}.xhtml", pname, ch.part, is_part=True))
        title_en = paras[0] if paras and paras[0] != OMIT else ""
        head = heading(ch, title_en)
        body = [f"<h2>{inline(head)}</h2>"]
        src = [ch.title] + ch.paras
        lead = ""
        for n in range(1, len(paras)):
            if paras[n] == OMIT:
                continue
            if not bilingual and n + 1 < len(paras) and joins_next(src[n], paras[n], src[n + 1], paras[n + 1]):
                lead += paras[n].rstrip() + " "
                continue
            if bilingual:
                body.append(f'<p class="zh" lang="zh">{html.escape(src[n])}</p>')
                body.append(f'<p class="en">{inline(paras[n])}</p>')
            else:
                body.append(f"<p>{inline(lead + paras[n])}</p>")
                lead = ""
        cid = f"c{ch.seq:04d}"
        files[f"{cid}.xhtml"] = _page(head, "\n".join(body))
        items.append(Item(cid, f"{cid}.xhtml", head, ch.part))

    if with_glossary and items:
        terms = [t for t in store.terms(TERM_ACTIVE) if t.en]
        text = "\n".join(c.title + "\n" + c.text for c in chapters if c.seq in trans)
        terms = [t for t in terms if t.zh in text]
        terms.sort(key=lambda t: t.en.lower())
        # No notes: they are written for the translator, and say who is really whom.
        rows = [f"<dt>{html.escape(t.en)}</dt><dd>{html.escape(t.zh)}</dd>" for t in terms]
        files["glossary.xhtml"] = _page("Glossary", "<h1>Glossary</h1>\n<dl>\n"
                                        + "\n".join(rows) + "\n</dl>")
        items.append(Item("glossary", "glossary.xhtml", "Glossary", 10**6))

    _zip(path, files, items, title=title, author=author)
    return sum(1 for i in items if not i.is_part and i.id != "glossary"), skipped


def _zip(path: str, files: dict[str, str], items: list[Item], *, title: str, author: str) -> None:
    book_id = f"urn:uuid:{uuid.uuid4()}"
    manifest = "\n".join(
        f'<item id="{i.id}" href="{i.href}" media-type="application/xhtml+xml"/>' for i in items)
    spine = "\n".join(f'<itemref idref="{i.id}"/>' for i in items)
    opf = f"""<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:identifier id="bookid">{book_id}</dc:identifier>
<dc:title>{html.escape(title)}</dc:title>
<dc:creator>{html.escape(author)}</dc:creator>
<dc:language>en</dc:language>
<meta property="dcterms:modified">2000-01-01T00:00:00Z</meta>
</metadata>
<manifest>
<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
<item id="css" href="style.css" media-type="text/css"/>
{manifest}
</manifest>
<spine toc="ncx">
{spine}
</spine>
</package>
"""
    # Nested table of contents: parts, with their chapters under them.
    nav_items, open_part = [], False
    for i in items:
        link = f'<a href="{i.href}">{html.escape(i.title)}</a>'
        if i.is_part:
            if open_part:
                nav_items.append("</ol></li>")
            nav_items.append(f"<li>{link}<ol>")
            open_part = True
        elif i.id == "glossary":
            if open_part:
                nav_items.append("</ol></li>")
                open_part = False
            nav_items.append(f"<li>{link}</li>")
        else:
            nav_items.append(f"<li>{link}</li>")
    if open_part:
        nav_items.append("</ol></li>")
    nav = _page("Contents", '<nav epub:type="toc" id="toc"><h1>Contents</h1><ol>\n'
                + "\n".join(nav_items) + "\n</ol></nav>")
    points = "\n".join(
        f'<navPoint id="np{n}" playOrder="{n}"><navLabel><text>{html.escape(i.title)}</text>'
        f'</navLabel><content src="{i.href}"/></navPoint>' for n, i in enumerate(items, 1))
    ncx = f"""<?xml version="1.0" encoding="utf-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
<head><meta name="dtb:uid" content="{book_id}"/></head>
<docTitle><text>{html.escape(title)}</text></docTitle>
<navMap>
{points}
</navMap>
</ncx>
"""
    container = ('<?xml version="1.0" encoding="utf-8"?>\n'
                 '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                 '<rootfiles><rootfile full-path="OEBPS/content.opf" '
                 'media-type="application/oebps-package+xml"/></rootfiles></container>\n')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", container, zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/content.opf", opf, zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/nav.xhtml", nav, zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/toc.ncx", ncx, zipfile.ZIP_DEFLATED)
        z.writestr("OEBPS/style.css", CSS, zipfile.ZIP_DEFLATED)
        for name, content in files.items():
            z.writestr(f"OEBPS/{name}", content, zipfile.ZIP_DEFLATED)
