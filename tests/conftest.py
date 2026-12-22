"""Shared fixtures. All Chinese text here is invented for the tests; no novel text
ships with this repository."""
from __future__ import annotations

import os
import zipfile

import pytest

from lotmtl.config import Config
from lotmtl.store import Store, Term


def _xhtml(body: str) -> str:
    return ('<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml">'
            f'<head><title>测试书</title></head><body>{body}</body></html>')


DOCS = [
    ("cover.xhtml", '<img src="cover.jpg"/>'),
    ("front.xhtml", "<h1>测试书</h1><p>一本用于测试的小书。</p>"),
    ("part1.xhtml", "<h1>--=[ 第一部 灯匠 ]=--</h1>"),
    ("c1.xhtml", "<h2>第1章　雨夜（感谢某某大佬打赏）</h2>"
                 "<p>雨下了一整夜。</p><p>艾伦.格雷站在窗前，望着灰港的街灯。</p>"
                 "<p>“守灯会的人来了。”他低声说。</p><p>PS：今天两更！</p><p>求月票~</p>"),
    ("c2.xhtml", "<h2>第2章　来客</h2><p>敲门声响起。</p><p>格雷打开门，门外站着一位守灯会的老人。</p>"
                 "<p>（本章完）</p>"),
    ("note1.xhtml", "<h2>明天请假1天</h2><p>各位读者，明天休息。</p>"),
    ("part2.xhtml", "<h1>--=[ 第二部 渡鸦 ]=--</h1>"),
    ("c3.xhtml", "<h2>第1章　新的开始</h2><p>艾伦在灰港醒来。</p>"),
    ("c4.xhtml", "<h2>第2章　终章</h2><p>故事结束了。</p>"),
    ("after.xhtml", "<h2>完本感言</h2><p>谢谢大家。</p>"),
    ("side1.xhtml", "<h2>灯匠的日常（1）</h2><p>艾伦在喝茶。</p>"),
]


def make_epub(path: str) -> str:
    manifest = "".join(f'<item id="d{i}" href="Text/{name}" media-type="application/xhtml+xml"/>'
                       for i, (name, _) in enumerate(DOCS))
    spine = "".join(f'<itemref idref="d{i}"/>' for i in range(len(DOCS)))
    opf = ('<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
           f'<metadata/><manifest>{manifest}</manifest><spine>{spine}</spine></package>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml",
                   '<?xml version="1.0"?><container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>')
        z.writestr("OEBPS/content.opf", opf)
        for name, body in DOCS:
            z.writestr(f"OEBPS/Text/{name}", _xhtml(body))
    return path


@pytest.fixture
def epub(tmp_path):
    return make_epub(str(tmp_path / "book.epub"))


@pytest.fixture
def cfg(tmp_path):
    c = Config(root=str(tmp_path))
    c.db = "t.sqlite"
    c.effort = {"translate": "medium"}
    c.polish = c.review = False   # each has its own tests
    return c


@pytest.fixture
def store(cfg, epub):
    from lotmtl.epub_in import classify, read_epub

    s = Store(cfg.db_path)
    s.replace_chapters(classify(read_epub(epub)))
    for zh, en, note in [("艾伦", "Allen", ""), ("格雷", "Gray", ""),
                         ("灰港", "Ashport", "the harbour city"),
                         ("守灯会", "Lamplighters", "a secret society")]:
        s.upsert_term(Term(zh=zh, en=en, status="confirmed", note=note))
    return s


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    yield
    os.environ.pop("LOTMTL_TEST", None)
