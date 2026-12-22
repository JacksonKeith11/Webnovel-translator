"""Reading and checking a numbered translation.

Paragraphs go in numbered and must come back numbered one-to-one. That single
constraint turns "did the model skip or truncate anything?" from a guess based
on length into an exact check, lets a fix target just the broken paragraphs,
and keeps source and translation aligned for a side-by-side edition.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .glossary import CONTEXTUAL, Matcher, english_present
from .mend import LOST
from .textutil import cjk_chars

OMIT = "<omit>"
SCENE_BREAK = "* * *"
_BREAK = re.compile(r"^(?:[…]{3,}|\.{7,}|[*＊※◇◆☆★\-—=~～](?:\s*[*＊※◇◆☆★\-—=~～]){2,})$")
_SILENCE = re.compile(r"^(?:…{1,2}|\.{3,6})$")
_TAG = re.compile(r"</?[A-Za-z][\w-]*(?:\s[^<>]*)?>")
_LINE = re.compile(r"^\s*\[(\d+)\]\s?(.*)$")


def fixed_line(src: str) -> str | None:
    """The English of a source line that is only marks, always the same: a row of dots or
    symbols is a scene break, and a lone ellipsis is a silence. None for anything else."""
    s = src.strip()
    return SCENE_BREAK if _BREAK.match(s) else "…" if _SILENCE.match(s) else None


def number_paragraphs(paras: list[str]) -> str:
    return "\n".join(f"[{i}] {p}" for i, p in enumerate(paras))


def parse_numbered(text: str, stray: list[int] | None = None) -> tuple[dict[int, str], list[int]]:
    """Parse `[n] text` lines. Returns ({n: text}, duplicate numbers).

    A line without a number continues the paragraph above it (a model sometimes
    breaks a long paragraph or a verse across lines), unless it stands apart from it or is a
    tag: that is the model talking, and doesn't belong in the book. The numbers of paragraphs
    with such lines under them are added to `stray`."""
    out: dict[int, str] = {}
    dups: list[int] = []
    cur: int | None = None
    apart = False
    for line in text.splitlines():
        m = _LINE.match(line)
        if m:
            cur = int(m.group(1))
            if cur in out:
                dups.append(cur)
            out[cur] = m.group(2).strip()
            apart = False
        elif cur is not None and not line.strip():
            apart = True
        elif cur is not None and (apart or _TAG.match(line.strip())):
            apart = True
            if stray is not None and cur not in stray:
                stray.append(cur)
        elif cur is not None:
            out[cur] = (out[cur] + " " + line.strip()).strip()
    return out, dups


@dataclass
class Issue:
    para: int
    kind: str      # missing | extra | duplicate | chinese | empty | omit | term | avoid | meaning | markup | stray | glossary
    detail: str
    hard: bool     # hard issues must be fixed; soft ones are repaired once, then reported

    def __str__(self) -> str:
        return f"[{self.para}] {self.kind}: {self.detail}"


@dataclass
class Check:
    issues: list[Issue] = field(default_factory=list)

    @property
    def hard(self) -> list[Issue]:
        return [i for i in self.issues if i.hard]

    @property
    def ok(self) -> bool:
        return not self.issues

    def paras(self, hard_only: bool = False) -> list[int]:
        src = self.hard if hard_only else self.issues
        return sorted({i.para for i in src if i.kind != "extra"})


# Bump when the checks change, so a caller can recompute saved warnings (stages.recheck_warnings).
CHECK_VERSION = "check-4"


def check_translation(source: list[str], out: dict[int, str], matcher: Matcher,
                      dups: list[int] | None = None, stray: list[int] | None = None) -> Check:
    """Check a parsed translation against its source paragraphs (index 0 = title)."""
    c = Check()
    for n in dups or []:
        c.issues.append(Issue(n, "duplicate", "number used more than once", True))
    for n in stray or []:
        c.issues.append(Issue(n, "stray", "lines that aren't part of it followed the paragraph", False))
    for n in sorted(set(out) - set(range(len(source)))):
        c.issues.append(Issue(n, "extra", "no such paragraph in the source", True))
    for n, src in enumerate(source):
        en = out.get(n)
        if not src.strip():
            continue   # a chapter without a title
        if en is None:
            c.issues.append(Issue(n, "missing", "paragraph not in the output", True))
            continue
        if en == OMIT:
            # Right for a note to readers, but nothing leaves the book unseen.
            c.issues.append(Issue(n, "omit", f"left out as an author's note: {src[:60]}"
                                             + ("…" if len(src) > 60 else ""), False))
            continue
        if not en.strip():
            c.issues.append(Issue(n, "empty", "paragraph is empty", True))
            continue
        left = cjk_chars(en) + [ch for ch in en if ch == LOST]
        if left:
            c.issues.append(Issue(n, "chinese", f"untranslated: {''.join(left)[:20]}", True))
        if "<" not in src and (tag := _TAG.search(en)):
            c.issues.append(Issue(n, "markup", f"has {tag.group()[:30]} in it, which isn't part of the book", True))
        found = [t for _, t in matcher.scan(src)]
        for t in found:
            # "contextual" terms are a title in some places and an ordinary word in
            # others (正义 is the codename Justice, or just justice); the translator
            # sees them with their note, but they can't be checked mechanically.
            if t.status == "rejected" or not t.en or t.category == CONTEXTUAL:
                continue
            if not english_present(t.en, en, t.accept):
                c.issues.append(Issue(n, "term", f"source has {t.zh}, which must be rendered "
                                                 f"{t.en!r} (in any grammatical form)", False))
            for bad in t.avoid or []:
                # Another term here may rightly use the words this one gave up.
                if english_present(bad, en) and not any(
                        o.en and o is not t and english_present(bad, o.en) for o in found):
                    c.issues.append(Issue(n, "avoid", f"{bad!r} must not be used for {t.zh}; "
                                                      f"use {t.en!r}", False))
    # one term issue per (paragraph, term) is enough
    seen, uniq = set(), []
    for i in c.issues:
        k = (i.para, i.kind, i.detail)
        if k not in seen:
            seen.add(k)
            uniq.append(i)
    c.issues = uniq
    return c


def length_outliers(source: list[str], out: dict[int, str], min_ratio: float = 0.9) -> list[int]:
    """Paragraphs whose English is suspiciously short for their Chinese.

    English runs roughly 2.5–4 characters per Chinese character, so less than
    about one-to-one on a paragraph of any length usually means something was
    dropped. A report, not a hard check: terse lines can be legitimately short."""
    flagged = []
    for n, src in enumerate(source):
        en = out.get(n, "")
        if n == 0 or en == OMIT or len(src) < 25:
            continue
        if len(en) < min_ratio * len(src):
            flagged.append(n)
    return flagged
