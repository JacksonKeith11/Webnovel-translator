"""Glossary matching and consistency checks.

The unit of consistency is the surface string, not the entity. Klein Moretti,
Sherlock Moriarty and Gehrman Sparrow are one person, but they are three names
the reader must see as three names; each surface string gets exactly one English
rendering. Who-is-who is carried in a term's note, which the translator sees.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache

from .store import Term
from .textutil import NAME_DOTS, is_cjk


@dataclass
class Hit:
    term: Term
    count: int


class Binding:
    """Where words end, judged from the book's own statistics (Chinese has no spaces).

    红月 (red moon) is inside 绯红月光, but there 红 belongs to 绯红 (crimson): in the whole
    book, 绯 is nearly always followed by 红. So a match is refused when the character beside
    it is bound to the term's edge: most of that character's uses, not counting the ones
    next to this very term, pair it with that edge character. This needs no dictionary, so
    it can't cut an unfamiliar name in two the way a word segmenter can.
    """

    SHARE, MIN = 0.5, 10

    def __init__(self, text: str):
        self.text = text
        chars, pairs = Counter(text), Counter(zip(text, text[1:]))
        # Only pairs that could pass are kept: a few thousand of several hundred thousand.
        self.pairs = {a + b: n for (a, b), n in pairs.items()
                      if n >= self.MIN and is_cjk(a) and is_cjk(b)
                      and n >= self.SHARE * min(chars[a], chars[b])}
        self.chars = {c: chars[c] for p in self.pairs for c in p}
        self._bound: dict[tuple[str, str, bool], bool] = {}

    def _binds(self, beside: str, zh: str, before: bool) -> bool:
        k = (beside, zh, before)
        if k not in self._bound:
            n = self.pairs.get(beside + zh[0] if before else zh[-1] + beside, 0)
            bound = n >= self.SHARE * self.chars.get(beside, 0) and n >= self.MIN
            if bound:
                here = self.text.count(beside + zh if before else zh + beside)
                n, total = n - here, self.chars[beside] - here
                bound = n >= self.MIN and n >= self.SHARE * total
            self._bound[k] = bound
        return self._bound[k]

    def splits_word(self, text: str, i: int, zh: str) -> bool:
        """Whether matching `zh` at `i` would cut a word of the text in two."""
        j = i + len(zh)
        return (i > 0 and self._binds(text[i - 1], zh, True)) \
            or (j < len(text) and self._binds(text[j], zh, False))


class Matcher:
    """Leftmost-longest, non-overlapping matching of glossary terms in text.

    Naive substring tests over-report: 愚者 is inside 不属于这个时代的愚者, and
    克莱恩 is inside 克莱恩.莫雷蒂. Scanning left to right and taking the longest
    term at each position counts each stretch of text once, as a reader would. With a
    Binding, a match that would cut a longer word in two is passed over.
    """

    def __init__(self, terms: list[Term], binding: Binding | None = None):
        self.binding = binding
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
                if text.startswith(t.zh, i) and not (
                        self.binding and self.binding.splits_word(text, i, t.zh)):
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


def active_matcher(terms: list[Term], binding: Binding | None = None) -> Matcher:
    """Matcher over terms whose renderings are enforced. Rejected terms take part
    too, so that a rejected longer phrase shields the shorter term inside it."""
    return Matcher([t for t in terms if (t.en and t.status != "candidate") or t.status == "rejected"],
                   binding)


CONTEXTUAL = "contextual"   # category of a term that is also an ordinary word (观众: Spectator, audience)
ORDINARY = "only as the name or title; where the text uses the ordinary word, translate that"


def enforced(hits: list[Hit]) -> list[Hit]:
    return [h for h in hits if h.term.status != "rejected" and h.term.en]


def glossary_block(hits: list[Hit]) -> str:
    """The lines injected into a prompt: `源 = English  — note`."""
    lines = []
    for h in enforced(hits):
        line = f"{h.term.zh} = {h.term.en}"
        if h.term.category == CONTEXTUAL:
            line += f"  ({ORDINARY})"
        if h.term.note:
            line += f"  — {h.term.note}"
        lines.append(line)
    return "\n".join(lines) if lines else "(no glossary terms in this text)"


def glossary_fingerprint(hits: list[Hit]) -> list:
    """What, about the glossary, a stage's output depends on (goes into its key)."""
    return sorted((h.term.zh, h.term.en, h.term.note)
                  + ((CONTEXTUAL,) if h.term.category == CONTEXTUAL else ()) for h in enforced(hits))


# Forms that no suffix rule gives, both ways round.
IRREGULAR = {
    "penny": ["pence", "pennies"], "man": ["men"], "woman": ["women"], "child": ["children"],
    "person": ["people", "persons"], "foot": ["feet"], "tooth": ["teeth"], "mouse": ["mice"],
    "goose": ["geese"], "die": ["dice"], "ox": ["oxen"], "louse": ["lice"],
    "lose": ["lost"], "fall": ["fell", "fallen"], "break": ["broke", "broken"],
    "take": ["took", "taken"], "give": ["gave", "given"], "bind": ["bound"], "find": ["found"],
    "lead": ["led"], "hold": ["held"], "steal": ["stole", "stolen"], "rise": ["rose", "risen"],
    "fight": ["fought"], "fly": ["flew", "flown"], "see": ["saw", "seen"], "speak": ["spoke", "spoken"],
    "awaken": ["awoke"], "go": ["went", "gone"], "seek": ["sought"], "bring": ["brought"],
}
_BACK = {f: base for base, forms in IRREGULAR.items() for f in forms}
NUMBERS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]
_VOWELS = "aeiou"


def _bases(w: str) -> set[str]:
    """The word itself and the forms it may have come from (Beyonders -> Beyonder,
    pennies -> penny, losing -> lose, lost -> lose)."""
    out = {w}
    if w in _BACK:
        out.add(_BACK[w])
    if len(w) > 3:
        if w.endswith("ies"):
            out.add(w[:-3] + "y")
        if w.endswith("ves"):
            out |= {w[:-3] + "f", w[:-3] + "fe"}
        if w.endswith("es"):
            out.add(w[:-2])
        if w.endswith("s") and not w.endswith("ss"):
            out.add(w[:-1])
        for end in ("ing", "ed"):
            if w.endswith(end) and len(w) - len(end) >= 2:
                stem = w[:-len(end)]
                out |= {stem, stem + "e"}
                if len(stem) > 2 and stem[-1] == stem[-2]:   # stopping -> stop
                    out.add(stem[:-1])
    return out


def _forms(base: str) -> set[str]:
    """A base word in the forms English grammar puts it in."""
    out = {base, base + "s", base + "es", base + "ed", base + "d", base + "ing"}
    out |= set(IRREGULAR.get(base, ()))
    if base.endswith("y") and len(base) > 2 and base[-2] not in _VOWELS:
        out |= {base[:-1] + "ies", base[:-1] + "ied"}
    if base.endswith("f"):
        out.add(base[:-1] + "ves")
    if base.endswith("fe"):
        out.add(base[:-2] + "ves")
    if base.endswith("e"):
        out.add(base[:-1] + "ing")
    if len(base) > 2 and base[-1] not in _VOWELS + "wxy" and base[-2] in _VOWELS \
            and base[-3] not in _VOWELS:
        out |= {base + base[-1] + "ing", base + base[-1] + "ed"}   # stop -> stopping
    return out


def _word_pattern(word: str) -> str:
    w = word.lower()
    if w.isdigit() and int(w) < len(NUMBERS):
        return f"(?:{w}|{NUMBERS[int(w)]})"
    if w in NUMBERS:
        return f"(?:{w}|{NUMBERS.index(w)})"
    if not w.isalpha():
        return re.escape(w)
    forms = set()
    for b in _bases(w):
        forms |= _forms(b)
    return "(?:" + "|".join(re.escape(f) for f in sorted(forms, key=len, reverse=True)) + ")"


@lru_cache(maxsize=8192)
def rendering_pattern(en: str) -> str:
    """A regex for a rendering in any grammatical form: each word may be inflected
    (Beyonder/Beyonders, penny/pennies, losing/lost control, Sequence 7/Seven), words
    may be joined by spaces or hyphens, and a leading "The" is optional."""
    words = re.findall(r"[A-Za-z]+|\d+|[^A-Za-z\d\s-]+", en.strip())
    lead = ""
    if len(words) > 1 and words[0].lower() == "the":
        lead, words = "(?:the\\s+)?", words[1:]
    body = r"[\s-]*".join(_word_pattern(w) for w in words)
    return rf"(?<![A-Za-z]){lead}{body}(?![A-Za-z])"


def english_present(en: str, text: str, also=()) -> bool:
    """Whether a required rendering (or one of the other forms accepted for it) appears in
    English text, in any grammatical form. Case-insensitive."""
    return any(re.search(rendering_pattern(r), text, re.IGNORECASE)
               for r in (en, *(also or ())) if r and r.strip())


def rendered(en: str, text: str, also=()) -> bool:
    """Whether a rendering appears with its capitals (Storm, not storm), or in another accepted form."""
    if english_present("", text, also):
        return True
    def capitals(s: str) -> list[bool]:
        words = re.findall(r"[A-Za-z]+", s)
        return [w[0].isupper() for w in (words[1:] if len(words) > 1 and words[0].lower() == "the" else words)]
    want = capitals(en)
    return any(all(h or not w for w, h in zip(want, capitals(m.group())))
               for m in re.finditer(rendering_pattern(en), text, re.IGNORECASE))


def split_dotted(zh: str) -> list[str] | None:
    parts = re.split(f"[{re.escape(NAME_DOTS)}]", zh)
    return parts if len(parts) > 1 and all(parts) else None


# Sentence punctuation caught at the end of a term, which would stop it matching the same
# words quoted mid-sentence. A half-width "?" is left: it may be a lost character.
_TRAILING = "。，、；：！？…"


def clean_zh(zh: str) -> str:
    return zh.strip().rstrip(_TRAILING)


def shared_renderings(terms: list[Term]) -> list[list[Term]]:
    """Groups of different source strings that render the same, most used first. Spellings
    that differ only in the dot between name parts are one name, and don't count."""
    undot = str.maketrans({d: "." for d in NAME_DOTS})
    by_en: dict[str, list[Term]] = {}
    for t in terms:
        if t.status in ("decided", "confirmed", "seed") and t.en:
            by_en.setdefault(t.en.lower(), []).append(t)
    return [sorted(ts, key=lambda t: (-t.freq, t.zh)) for _, ts in sorted(by_en.items())
            if len({t.zh.translate(undot) for t in ts}) > 1]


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
    for group in shared_renderings(terms):
        problems.append(f"{' / '.join(sorted(t.zh for t in group))} all render as {group[0].en!r}")
    return problems


def composed_name(zh: str, terms: dict[str, Term]) -> str | None:
    """The rendering a dotted name gets from already-decided parts, if all are known."""
    parts = split_dotted(zh)
    if not parts:
        return None
    ens = [terms[p].en for p in parts if p in terms and terms[p].en]
    return " ".join(ens) if len(ens) == len(parts) else None
