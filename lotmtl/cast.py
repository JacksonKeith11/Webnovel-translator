"""The character sheet: how each person speaks, what they call each other, and what they know.

Every recap (see SUMMARIZE_SYSTEM) also carries a line for each person in its chapter with something
worth remembering. The sheet for a chapter is put together from those lines, and only from chapters
before it, so it can't give away what is still to come. Nothing here asks the model anything.
"""
from __future__ import annotations

import re

PEOPLE = 12          # at most this many people on a sheet, those the chapter names most first
FACTS = 8            # the latest things each has learned
FIELDS = ("speech", "calls", "learns")
_TITLES = re.compile(r"^(?:the|mr|mrs|ms|miss|madam|sir|lord|lady|captain|old|dr)\.?\s+", re.I)
_EMPTY = {"", "-", "—", "none", "n/a", "nothing"}


def parse_recap(text: str) -> tuple[str, list[dict]]:
    """Split a recap reply into the recap and its people lines. A reply without the
    PEOPLE part, or with lines that don't parse, is still a good recap."""
    said = re.split(r"(?m)^\W*RECAP\W*$", text)[-1]   # and nothing the model said before it
    recap, *rest = re.split(r"\n\W*PEOPLE\W*(?=\n|$)", said.strip(), maxsplit=1)
    people = []
    for line in "".join(rest).splitlines():
        name, *parts = [p.strip() for p in line.strip().lstrip("-•* ").split("|")]
        person = {}
        for p in parts:
            field, sep, value = p.partition(":")
            field, value = field.strip().lower(), value.strip()
            if sep and field in FIELDS and value.lower().rstrip(".") not in _EMPTY:
                person[field] = value
        if name and person:
            people.append({"name": name, **person})
    return recap.strip(), people


def _short(name: str) -> str:
    return _TITLES.sub("", name.strip()).casefold()


def _same(name: str, other: str) -> bool:
    """Whether two names can be one person's: the same, or one the other's first name(s)."""
    a, b = sorted((_short(name).split(), _short(other).split()), key=len)
    return bool(a) and b[:len(a)] == a


def _calls(text: str) -> dict[str, str]:
    found = {}
    for part in text.split(";"):
        who, sep, what = part.partition("=")
        if sep and who.strip() and what.strip():
            found[who.strip()] = what.strip()
    return found


def cast_sheet(earlier: list[tuple[str, list[dict]]], names: list[str]) -> str:
    """The sheet for a chapter that mentions `names` (their glossary English, most frequent
    first), from the people lines of the chapters before it, given oldest first as
    (chapter label, lines)."""
    everyone = {p["name"] for _, people in earlier for p in people}

    def full(name: str) -> str:
        """Klein is Klein Moretti when only one longer name starts that way."""
        longer = {o for o in everyone if _same(name, o) and len(_short(o).split()) > len(_short(name).split())}
        return longer.pop() if len(longer) == 1 else name

    sheet: dict[str, dict] = {}
    for where, people in earlier:
        for p in people:
            s = sheet.setdefault(full(p["name"]), {"speech": "", "calls": {}, "learns": []})
            s["speech"] = p.get("speech") or s["speech"]
            s["calls"].update({full(k): v for k, v in _calls(p.get("calls", "")).items()})
            if p.get("learns"):
                s["learns"].append(f"{p['learns'].rstrip('.')} ({where})")

    here: list[str] = []
    for n in names:
        here += [p for p in sheet if p not in here and _same(n, p)]
    lines = []
    for name in here[:PEOPLE]:
        s = sheet[name]
        calls = "; ".join(f"{k} = {v}" for k, v in s["calls"].items() if any(_same(k, o) for o in here + names))
        parts = [f"speaks: {s['speech'].rstrip('.')}" if s["speech"] else "",
                 f"calls people: {calls}" if calls else "",
                 "has learned: " + "; ".join(s["learns"][-FACTS:]) if s["learns"] else ""]
        if any(parts):
            lines.append(f"- {name}. " + ". ".join(x for x in parts if x))
    return "\n".join(lines)
