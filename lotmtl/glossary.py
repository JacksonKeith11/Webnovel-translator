"""Glossary matching and consistency checks.

The unit of consistency is the surface string, not the entity. Klein Moretti,
Sherlock Moriarty and Gehrman Sparrow are one person, but they are three names
the reader must see as three names; each surface string gets exactly one English
rendering. Who-is-who is carried in a term's note, which the translator sees.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .store import Term
from .textutil import NAME_DOTS


@dataclass
class Hit:
    term: Term
    count: int


class Matcher:
    """Leftmost-longest, non-overlapping matching of glossary terms in text.

    Naive substring tests over-report: 愚者 is inside 不属于这个时代的愚者, and
    克莱恩 is inside 克莱恩.莫雷蒂. Scanning left to right and taking the longest
    term at each position counts each stretch of text once, as a reader would.
    """

    def __init__(self, terms: list[Term]):
        self.by_first: dict[str, list[Term]] = {}
        for t in terms:
            if t.zh:
                self.by_first.setdefault(t.zh[0], []).append(t)
        for lst in self.by_first.values():
            lst.sort(key=lambda t: -len(t.zh))

    def scan(self, text: str) -> list[tuple[int, Term]]:
        out = []
        i, n = 0, len(text)
        while i < n:
            for t in self.by_first.get(text[i], ()):
                if text.startswith(t.zh, i):
                    out.append((i, t))
                    i += len(t.zh)
                    break
            else:
                i += 1
        return out

    def hits(self, text: str) -> list[Hit]:
        """Terms found in `text`, in order of first appearance, with counts."""
        counts: dict[str, int] = {}
        first: dict[str, Term] = {}
        for _, t in self.scan(text):
            counts[t.zh] = counts.get(t.zh, 0) + 1
            first.setdefault(t.zh, t)
        return [Hit(first[zh], counts[zh]) for zh in first]


def active_matcher(terms: list[Term]) -> Matcher:
    """Matcher over terms whose renderings are enforced. Rejected terms take part
    too, so that a rejected longer phrase shields the shorter term inside it."""
    return Matcher([t for t in terms if (t.en and t.status != "candidate") or t.status == "rejected"])


def enforced(hits: list[Hit]) -> list[Hit]:
    return [h for h in hits if h.term.status != "rejected" and h.term.en]


def glossary_block(hits: list[Hit]) -> str:
    """The lines injected into a prompt: `源 = English  — note`."""
    lines = []
    for h in enforced(hits):
        line = f"{h.term.zh} = {h.term.en}"
        if h.term.note:
            line += f"  — {h.term.note}"
        lines.append(line)
    return "\n".join(lines) if lines else "(no glossary terms in this text)"


def glossary_fingerprint(hits: list[Hit]) -> list:
    """What, about the glossary, a stage's output depends on (goes into its key)."""
    return sorted((h.term.zh, h.term.en, h.term.note) for h in enforced(hits))


def english_present(en: str, text: str) -> bool:
    """Whether a required rendering appears in English text. Case-insensitive, and
    a leading "The" is optional so "the Fool" and "The Fool" both count."""
    pattern = re.escape(en.strip())
    pattern = re.sub(r"^(?i:the)\\ ", "(?:the )?", pattern)
    return re.search(rf"(?<![A-Za-z]){pattern}(?![A-Za-z])", text, re.IGNORECASE) is not None


def split_dotted(zh: str) -> list[str] | None:
    parts = re.split(f"[{re.escape(NAME_DOTS)}]", zh)
    return parts if len(parts) > 1 and all(parts) else None


def consistency_problems(terms: list[Term]) -> list[str]:
    """Glossary-wide checks that need no model.

    * A dotted full name must agree with its parts: if 克莱恩 = Klein and
      莫雷蒂 = Moretti, then 克莱恩.莫雷蒂 must be "Klein Moretti".
    * Two different source strings with the same rendering are flagged, since
      that is either an alias (fine, but worth a note) or a collision.
    """
    active = {t.zh: t for t in terms if t.status in ("decided", "confirmed", "seed") and t.en}
    problems = []
    for t in active.values():
        parts = split_dotted(t.zh)
        if parts and all(p in active for p in parts):
            expected = " ".join(active[p].en for p in parts)
            if t.en != expected:
                problems.append(f"{t.zh} = {t.en!r}, but its parts give {expected!r}")
    by_en: dict[str, list[str]] = {}
    for t in active.values():
        by_en.setdefault(t.en.lower(), []).append(t.zh)
    # Spellings that differ only in the dot between name parts are one name.
    undot = str.maketrans({d: "." for d in NAME_DOTS})
    for en in list(by_en):
        if len({zh.translate(undot) for zh in by_en[en]}) == 1:
            del by_en[en]
    for en, zhs in sorted(by_en.items()):
        if len(zhs) > 1:
            problems.append(f"{' / '.join(sorted(zhs))} all render as {active[zhs[0]].en!r}")
    return problems


def composed_name(zh: str, terms: dict[str, Term]) -> str | None:
    """The rendering a dotted name gets from already-decided parts, if all are known."""
    parts = split_dotted(zh)
    if not parts:
        return None
    ens = [terms[p].en for p in parts if p in terms and terms[p].en]
    return " ".join(ens) if len(ens) == len(parts) else None
