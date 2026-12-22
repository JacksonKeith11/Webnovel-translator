"""The taste test: a reader picks between two versions of a passage without knowing which is which.

The versions come from the same model and differ in the direction it was given: stay near the Chinese, or
put natural English first. The picks then go to the translator as examples, with the reader's reasons, for
the chapters that follow. Until they clearly favor one style, the translator keeps to a default.
Nothing here asks the model anything: TranslateStage.passage writes a version, and the caller keeps the
pairs and the picks.

A pair is a dict: id, seq (its chapter), first and last (paragraphs), zh, a
and b (the two versions, each a list of printed paragraphs), a_is and b_is (keys of STYLES; a pair from
when the test also compared models has model names there, and serves only as an example).
A pick is a dict: pick ("a", "b" or "same") and why (the reader's words, may be empty).
"""
from __future__ import annotations

import random
from math import comb

from .epub_in import Chapter
from .export import joins_next
from .mend import LOST
from .textutil import cjk_chars
from .validate import OMIT, fixed_line

STYLES = {
    "closer": "FOR THIS PASSAGE, stay close to the Chinese: keep the author's images, set phrases and order "
              "of ideas wherever the English is still correct, even if a turn of phrase sounds a little foreign.",
    "freer": "FOR THIS PASSAGE, put natural English first: recast sentences freely, and use the phrase an "
             "English novelist would, even where the Chinese image is lost. Every action, line of dialogue "
             "and fact still stays.",
}
LEAN = {
    "closer": "They want English that stays close to the Chinese: keep the author's images, set phrases and "
              "order of ideas wherever the English is still correct, even if a turn of phrase sounds a little "
              "foreign.",
    "freer": "They want natural English first: recast sentences freely, and use the phrase an English novelist "
             "would, even where a Chinese image is lost. Every action, line of dialogue and fact still stays.",
}
PARAS = (4, 9)        # paragraphs in a passage
CHARS = (150, 350)    # and Chinese characters
SENTENCE_END = tuple("。！？…”’")   # how a passage may end, so none stops mid-list or before a speech
EXAMPLES = 3          # picks shown to the translator
CHANCE = 0.06         # a lead this likely from guessing alone is too close to call


def choose(chapters: list[tuple[Chapter, list[str]]], used: list[dict],
           rng: random.Random) -> tuple[Chapter, int, int] | None:
    """A passage (chapter, first, last) from translated chapters, each given with its English. It
    holds nothing damaged, left out or only marks, stops at the end of a sentence, and
    overlaps none of the `used` pairs. None if it finds no such passage."""
    for _ in range(300 if chapters else 0):
        ch, english = rng.choice(chapters)
        if len(english) != len(ch.paras) + 1 or len(ch.paras) < PARAS[0]:
            continue
        src = [ch.title] + ch.paras
        first = rng.randint(1, len(ch.paras) - PARAS[0] + 1)
        chars, last = 0, first - 1
        while last < len(ch.paras) and last - first + 1 < PARAS[1] and chars < CHARS[0]:
            last += 1
            chars += len(cjk_chars(src[last]))
        while src[last].endswith("：") and last < len(ch.paras):
            last += 1
            chars += len(cjk_chars(src[last]))
        size = last - first + 1
        if not (PARAS[0] <= size <= PARAS[1] and CHARS[0] <= chars <= CHARS[1]):
            continue
        if src[last][-1:] not in SENTENCE_END or (first > 1 and src[first - 1].endswith("：")):
            continue
        if any(LOST in src[n] or english[n] == OMIT or fixed_line(src[n]) for n in range(first, last + 1)):
            continue
        if any(u["seq"] == ch.seq and first <= u["last"] and u["first"] <= last for u in used):
            continue
        return ch, first, last
    return None


def printed(src: list[str], english: list[str]) -> list[str]:
    """A passage's paragraphs as the book prints them, with a lead-in and its speech together."""
    out, lead = [], ""
    for n, en in enumerate(english):
        if n + 1 < len(english) and joins_next(src[n], en, src[n + 1], english[n + 1]):
            lead += en.rstrip() + " "
            continue
        out.append(lead + en)
        lead = ""
    return out


def tally(pairs: list[dict], picks: dict[str, dict]) -> dict[str, int]:
    """How often each style was picked, and "same"."""
    count = {"same": 0, **{name: 0 for name in STYLES}}
    for p in pairs:
        pick = picks.get(p["id"], {}).get("pick")
        if pick and p["a_is"] in STYLES:
            count["same" if pick == "same" else p[f"{pick}_is"]] += 1
    return count


def winner(count: dict[str, int]) -> str | None:
    """The version clearly ahead (5 of 5, 8 of 10), or None if guessing could have done it."""
    ranked = sorted(((n, name) for name, n in count.items() if name != "same"), reverse=True)
    if len(ranked) < 2:
        return None
    n, won = ranked[0][0] + ranked[1][0], ranked[0][0]
    by_chance = sum(comb(n, k) for k in range(won, n + 1)) / 2 ** n
    return ranked[0][1] if by_chance <= CHANCE else None


def guidance(pairs: list[dict], picks: dict[str, dict], seq: int, default: str = "") -> str:
    """What to tell the translator of chapter `seq` about style: the one the picks clearly favor,
    or else `default` (a key of STYLES, or ""), and a few of the picks. Passages come only from
    chapters before it, so an example can't give away what's to come."""
    lean = winner(tally(pairs, picks)) or default
    judged = [(p, picks[p["id"]]) for p in pairs
              if p["seq"] < seq and picks.get(p["id"], {}).get("pick") in ("a", "b")]

    def fits(p: dict, pick: dict) -> bool:
        return not lean or p[f"{pick['pick']}_is"] == lean

    # A pick against the style in use, with no reason given, would only blur it.
    fit = [(i, (p, pick)) for i, (p, pick) in enumerate(judged) if pick.get("why") or fits(p, pick)]
    best = sorted(fit, key=lambda x: (bool(x[1][1].get("why")), fits(*x[1]), x[0]), reverse=True)[:EXAMPLES]
    if not lean and not best:
        return ""
    lines = ["THE READER'S TASTE"]
    if lean:
        lines.append(LEAN[lean])
    if best:
        lines.append("They compared two versions of passages from earlier chapters, not knowing which was which:")
    for _, (p, pick) in sorted(best, key=lambda x: x[0]):
        yes, no = (p["a"], p["b"]) if pick["pick"] == "a" else (p["b"], p["a"])
        lines.append(f"- Chinese: {' / '.join(p['zh'])}\n  They preferred: {' / '.join(yes)}\n"
                     f"  To: {' / '.join(no)}" + (f"\n  Because: {pick['why']}" if pick.get("why") else ""))
    lines.append("Let this guide wording and rhythm wherever the meaning is safe; the glossary and every other "
                 "rule still hold." + (" The passages are examples of style only: take no facts from them."
                                       if best else ""))
    return "\n".join(lines)
