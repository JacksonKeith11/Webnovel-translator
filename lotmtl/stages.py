"""The per-chapter stages: extract terms, summarize, translate.

Each stage splits its work three ways so the same code serves direct runs and
batch runs:

    prepare(chapter) -> Job        main thread; reads the store; builds the request
    finish(job, reply, backend)    any thread; checks the reply, may send repairs
    save(job, outcome)             main thread; writes the store

`key(chapter)` is the content hash of everything the output depends on. A chapter
is pending for a stage when no output is saved under its current key.

A glossary that has grown since a chapter was done changes its key without always calling for
work. What each output was made from is saved beside it, so `settle` can pass the ones that
already follow the glossary, and `start` can send only the paragraphs of a translation that don't.
"""
from __future__ import annotations

import json
from collections import Counter
from itertools import islice, product
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from . import prompts, taste
from .cast import cast_sheet, parse_recap
from .clean import Cleaned, clean
from .config import Config
from .echoes import lines
from .epub_in import _PS, STORY_TITLE, Chapter, split_author_notes
from .glossary import (CONTEXTUAL, Hit, Matcher, active_matcher, clean_zh, enforced, english_present,
                       glossary_block, glossary_fingerprint, rendered)
from .llm import Backend, BackendSetupError, ModelError, Reply, Request, RetryLater
from .mend import LOST, mend
from .store import Store, Term
from .textutil import has_cjk, sha
from .validate import (OMIT, Issue, check_translation, fixed_line, number_paragraphs,
                       parse_numbered)


@dataclass
class Job:
    seq: int
    key: str
    request: Request
    ctx: dict = field(default_factory=dict)
    made: dict | None = None   # what the key was made from (Stage.made)


@dataclass
class Outcome:
    data: Any
    model: str
    usage: list[dict] = field(default_factory=list)   # one entry per request sent
    warnings: list[str] = field(default_factory=list)


def label(ch: Chapter) -> str:
    if ch.kind == "chapter":
        return f"Chapter {ch.gnum}"
    if ch.kind == "extra" and STORY_TITLE.match(ch.title):
        return ch.title   # a prologue, an interlude
    return f"Side story ({ch.title})" if ch.kind == "extra" else f"Note ({ch.title})"


def add_usage(total: dict, u: dict) -> dict:
    for k, v in u.items():
        total[k] = total.get(k, 0) + v
    return total


class Stage:
    name = ""
    role = ""

    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.model = cfg.model(self.role)
        self.effort = cfg.effort.get(self.role)
        self._matcher: Matcher | None = None
        self._hits: dict[int, list[Hit]] = {}

    @property
    def matcher(self) -> Matcher:
        if self._matcher is None:
            self._matcher = active_matcher(self.store.terms(), self.store.binding)
        return self._matcher

    def system(self, prompt: str) -> str:
        """One of the system prompts, for this book."""
        return prompts.for_book(prompt, self.cfg.title_zh, self.store.meta("about", ""))

    def inputs(self, ch: Chapter) -> list:
        """What the output depends on apart from the glossary."""
        raise NotImplementedError

    def hits(self, ch: Chapter) -> list[Hit]:
        """The glossary's terms in the chapter, for a stage whose output depends on them."""
        if ch.seq not in self._hits:
            self._hits[ch.seq] = self.matcher.hits(ch.title + "\n" + ch.text)
        return self._hits[ch.seq]

    def key(self, ch: Chapter) -> str:
        return sha(*self.inputs(ch), glossary_fingerprint(self.hits(ch)))

    def made(self, ch: Chapter) -> dict:
        """What the key is made from: a hash of the inputs, and the glossary entries themselves."""
        return {"base": sha(*self.inputs(ch)), "terms": glossary_fingerprint(self.hits(ch))}

    def settle(self, chapters: list[Chapter]) -> int:
        """Bring up to date, without asking the model, every output that only an entry added to or
        changed in the glossary made stale and that follows it already. Returns how many."""
        rows, passed = self.store.outputs(self.name), 0
        for ch in chapters:
            row = rows.get(ch.seq)
            if row is None:
                continue
            key = self.key(ch)
            if not row["made"]:   # from before this was kept
                made = self.made(ch) if row["key"] == key else self.recover(ch, row)
                if made:
                    self.store.rekey_output(self.name, ch.seq, row["key"], made)
            else:
                made = json.loads(row["made"])
            if row["key"] == key or not made or made["base"] != sha(*self.inputs(ch)):
                continue
            if self.behind(ch, made, json.loads(row["data"])) == []:
                self.store.rekey_output(self.name, ch.seq, key, self.made(ch))
                passed += 1
        return passed

    def recover(self, ch: Chapter, row) -> dict | None:
        """What a stale output was made from, when that wasn't kept: the glossary without some of
        the entries here that are newer than it, if any choice of them gives its key."""
        text = ch.title + "\n" + ch.text
        newer = {r["zh"] for r in self.store.q("SELECT zh FROM terms WHERE updated_at > ?", (row["created_at"],))}
        here = [t for t in self.store.terms() if t.zh in text]
        sure = [t for t in here if t.zh not in newer]
        was = [[None, t] + ([replace(t, category="other")] if t.category == CONTEXTUAL else [])
               for t in here if t.zh in newer]
        for some in islice(product(*was), 512):
            hits = active_matcher(sure + [t for t in some if t], self.store.binding).hits(text)
            if sha(*self.inputs(ch), glossary_fingerprint(hits)) == row["key"]:
                return {"base": sha(*self.inputs(ch)), "terms": glossary_fingerprint(hits)}
        return None

    def behind(self, ch: Chapter, made: dict, data: dict) -> list[Issue] | None:
        """Where an output made from `made` doesn't follow the glossary as it is now: empty if it
        does everywhere, None if only doing the chapter again would tell."""
        return None

    def pending(self, chapters: list[Chapter], force: bool = False) -> list[Chapter]:
        if force:
            return list(chapters)
        done = self.store.outputs(self.name)
        return [c for c in chapters if c.seq not in done or done[c.seq]["key"] != self.key(c)]

    def prepare(self, ch: Chapter) -> Job:
        raise NotImplementedError

    def start(self, ch: Chapter) -> Job:
        """The work a pending chapter needs, which can be less than all of it (`prepare`)."""
        return self.prepare(ch)

    def finish(self, job: Job, reply: Reply, backend: Backend) -> Outcome:
        raise NotImplementedError

    def save(self, job: Job, out: Outcome) -> None:
        total: dict = {}
        for u in out.usage:
            add_usage(total, u)
        self.store.save_output(self.name, job.seq, job.key, out.data, out.model, total, job.made)

    def after_run(self) -> None:
        """Hook for work that needs every chapter's output (e.g. aggregating terms)."""


# ----------------------------------------------------------------------- extract


class ExtractStage(Stage):
    name = role = "extract"

    def key(self, ch: Chapter) -> str:
        return sha(prompts.EXTRACT_VERSION, self.model, ch.title, ch.paras)

    def made(self, ch: Chapter) -> dict:
        return {}

    def settle(self, chapters: list[Chapter]) -> int:
        return 0   # the glossary isn't in its key

    def prepare(self, ch: Chapter) -> Job:
        known = Matcher(self.store.terms(), self.store.binding).hits(ch.title + "\n" + ch.text)
        known_list = "、".join(h.term.zh for h in known) or "(none)"
        user = (f"KNOWN TERMS (skip these):\n{known_list}\n\n"
                f"CHAPTER:\n{ch.title}\n" + "\n".join(ch.paras))
        req = Request(self.model, self.system(prompts.EXTRACT_SYSTEM), user, max_tokens=16000,
                      effort=self.effort, schema=prompts.EXTRACT_SCHEMA)
        return Job(ch.seq, self.key(ch), req, {"text": ch.title + "\n" + ch.text})

    def finish(self, job: Job, reply: Reply, backend: Backend) -> Outcome:
        items = reply.json().get("terms", [])
        text = job.ctx["text"]
        kept, dropped = [], 0
        for it in items:
            zh = clean_zh(it.get("zh", ""))
            # Only exact strings from the text: a model "correcting" a name would
            # otherwise put a term in the glossary that never matches anything.
            if len(zh) >= 2 and zh in text and LOST not in zh:
                kept.append({"zh": zh, "category": it.get("category", "other"),
                             "gloss": it.get("gloss", "")[:120]})
            else:
                dropped += 1
        warn = [f"dropped {dropped} term(s) not found verbatim"] if dropped else []
        return Outcome({"terms": kept}, reply.model, [reply.usage], warn)

    def after_run(self) -> None:
        rebuild_candidates(self.store)


def rebuild_candidates(store: Store) -> int:
    """Merge every chapter's extracted terms into the glossary as candidates, then
    recount how often each term occurs. Returns the number of new candidates."""
    seen: dict[str, dict] = {}
    for row in store.outputs("extract").values():
        for it in json.loads(row["data"])["terms"]:
            zh = clean_zh(it["zh"])
            if len(zh) < 2:
                continue
            s = seen.setdefault(zh, {"cats": Counter(), "glosses": []})
            s["cats"][it["category"]] += 1
            if it["gloss"] and it["gloss"] not in s["glosses"] and len(s["glosses"]) < 3:
                s["glosses"].append(it["gloss"])
    existing = {t.zh: t for t in store.terms()}
    new = 0
    for zh, s in seen.items():
        if zh in existing:
            t = existing[zh]
            if not t.gloss and s["glosses"]:
                t.gloss = "; ".join(s["glosses"])
                store.upsert_term(t)
            continue
        store.upsert_term(Term(zh=zh, en=None, category=s["cats"].most_common(1)[0][0],
                               status="candidate", gloss="; ".join(s["glosses"])))
        new += 1
    recount_terms(store)
    return new


def recount_terms(store: Store) -> None:
    """Occurrences of every term across the story, counted leftmost-longest so a
    name inside a longer name isn't counted twice."""
    terms = store.terms()
    m = Matcher(terms, store.binding)
    freq: dict[str, int] = {}
    chaps: dict[str, int] = {}
    first: dict[str, int] = {}
    for ch in store.chapters():
        local: dict[str, int] = {}
        for _, t in m.scan(ch.title + "\n" + ch.text):
            local[t.zh] = local.get(t.zh, 0) + 1
        for zh, n in local.items():
            freq[zh] = freq.get(zh, 0) + n
            chaps[zh] = chaps.get(zh, 0) + 1
            first.setdefault(zh, ch.seq)
    with store.tx() as c:
        c.executemany("UPDATE terms SET freq=?, chapters=?, first_seq=? WHERE zh=?",
                      [(freq.get(t.zh, 0), chaps.get(t.zh, 0), first.get(t.zh), t.zh)
                       for t in terms])


# --------------------------------------------------------------------- summarize


class SummarizeStage(Stage):
    name = role = "summarize"

    def inputs(self, ch: Chapter) -> list:
        return [prompts.SUMMARIZE_VERSION, self.model, ch.title, ch.paras]

    def behind(self, ch: Chapter, made: dict, data: dict) -> list[Issue] | None:
        """A recap is short enough to write again, so this only spares the ones no change touches:
        it uses no name that was given up, and leaves out nobody new to the glossary."""
        text = data["summary"] + "\n" + "\n".join(" ".join(p.values()) for p in data.get("people", []))
        old = {t[0]: t[1] for t in made["terms"]}
        for h in enforced(self.hits(ch)):
            t, was = h.term, old.get(h.term.zh)
            gone = (t.avoid or []) + ([was] if was and was != t.en else [])
            if any(english_present(g, text) and not english_present(g, t.en) for g in gone):
                return None
            if was is None and t.category == "person" and not english_present(t.en, text, t.accept):
                return None
        return []

    def prepare(self, ch: Chapter) -> Job:
        hits = self.hits(ch)
        user = (f"GLOSSARY:\n{glossary_block(hits)}\n\n"
                f"{label(ch).upper()}:\n{ch.title}\n" + "\n".join(ch.paras))
        req = Request(self.model, self.system(prompts.SUMMARIZE_SYSTEM), user, max_tokens=8000,
                      effort=self.effort)
        return Job(ch.seq, self.key(ch), req, made=self.made(ch))

    def finish(self, job: Job, reply: Reply, backend: Backend) -> Outcome:
        text, people = parse_recap(reply.text)
        if has_cjk(text):
            raise ModelError("recap contains Chinese characters")
        people = [p for p in people if not has_cjk(" ".join(p.values()))]
        return Outcome({"summary": text, "people": people}, reply.model, [reply.usage])


# --------------------------------------------------------------------- translate


class TranslateStage(Stage):
    """Translate a chapter as numbered paragraphs, check it, and repair what fails.

    The key covers the source, the glossary entries that occur in it, the prompt
    version, model and effort. It deliberately leaves out the recaps of earlier
    chapters, the character sheet made from them and the end of the last one: they
    help, but a reworded recap is no reason to redo a chapter. The polish and the
    meaning review aren't in it either, so switching one on or off applies to
    chapters translated from then on. Nor are the lines an earlier chapter already has,
    or the reader's taste.
    """

    name = role = "translate"
    SECTION = 25   # paragraphs polished at a time: given a whole chapter, an editor changes far less
    CHECKED = 35   # paragraphs compared with the Chinese at a time: given more, it finds fewer mistakes
    AROUND = 6     # paragraphs shown on each side of them
    whole = False  # translate a stale chapter from scratch, even if only the glossary changed
    # What to tell the translator of a chapter about style, asked as the chapter starts; by default,
    # the project's style (cfg.style). Not in the key: it is for the chapters translated from then on.
    style: Callable[[Chapter], str] | None = None

    def source(self, ch: Chapter) -> list[str]:
        return [ch.title] + ch.paras

    def inputs(self, ch: Chapter) -> list:
        return [prompts.TRANSLATE_VERSION, self.model, self.effort, self.source(ch)]

    def behind(self, ch: Chapter, made: dict, data: dict) -> list[Issue] | None:
        """The paragraphs a change to the glossary since `made` calls to have looked at again."""
        src, out = self.source(ch), data["paras"]
        if len(src) != len(out):
            return None
        old = {t[0]: tuple(t[1:]) for t in made["terms"]}
        new = {t[0]: tuple(t[1:]) for t in glossary_fingerprint(self.hits(ch))}
        found = []
        for n, (zh, en) in enumerate(zip(src, out)):
            if en == OMIT or not zh.strip() or fixed_line(zh) is not None:
                continue
            terms = {t.zh: t for _, t in self.matcher.scan(zh)}
            for t in terms.values():
                was = old.get(t.zh)
                if new.get(t.zh) == was:
                    continue
                if t.zh not in new:   # no longer a term; a longer one that took its place is dealt with itself
                    if english_present(was[0], en):
                        found.append(Issue(n, "glossary", f"{t.zh} is no longer a fixed term ({was[0]!r}); "
                                                          "translate it for what it means here", False))
                    continue
                gone = (t.avoid or []) + ([was[0]] if was and was[0] != t.en else [])
                left = next((g for g in gone if english_present(g, en)
                             and not any(o.en and english_present(g, o.en) for o in terms.values())), None)
                same = was is not None and was[0] == t.en
                if left:
                    why = f"{t.zh} is now {t.en!r}, not {left!r}"
                elif same and t.category == CONTEXTUAL and CONTEXTUAL not in was[2:] \
                        or t.category == CONTEXTUAL and not rendered(t.en, en, t.accept):
                    why = (f"{t.zh} is {t.en!r} only as the name or title; where it is the ordinary word, "
                           "the English should say that")
                elif not rendered(t.en, en, t.accept):
                    why = f"{t.zh} is {t.en!r} in the glossary now"
                elif same and t.note and t.note != was[1]:
                    why = f"the note for {t.zh} ({t.en}) is now: {t.note}"
                else:
                    continue
                found.append(Issue(n, "glossary", why, False))
        return found

    def part_name(self, ch: Chapter) -> str:
        t = self.store.term(ch.part_title) if ch.part_title else None
        name = t.en if t and t.en else ch.part_title
        return f"Part {ch.part}" + (f" ({name})" if name else "")

    def recaps(self, ch: Chapter) -> tuple[str, int]:
        lines, missing = [], 0
        for s in self.store.story_seqs_before(ch.seq, self.cfg.context_chapters):
            prev = self.store.chapter(s)
            data = self.store.output_data("summarize", s)
            if data:
                lines.append(f"{label(prev)}: {data['summary']}")
            else:
                missing += 1
        return ("\n\n".join(lines) or "(this is the first chapter, or no recaps yet)"), missing

    def cast(self, ch: Chapter, hits: list) -> str:
        """The character sheet for the people this chapter names, from earlier chapters only."""
        done = self.store.outputs("summarize")
        earlier = []
        for s in sorted(s for s in done if s < ch.seq):
            people = json.loads(done[s]["data"]).get("people")
            if people:
                earlier.append((label(self.store.chapter(s)), people))
        names = [h.term.en for h in sorted(hits, key=lambda h: -h.count) if h.term.en]
        return cast_sheet(earlier, names) or "(nothing yet)"

    def previous_end(self, ch: Chapter, chars: int = 1500) -> str:
        """The last few paragraphs of the chapter before, in English, for its voice and wording."""
        for s in self.store.story_seqs_before(ch.seq, 1):
            data = self.store.output_data("translate", s)
            if data:
                tail: list[str] = []
                for p in reversed([p for p in data["paras"][1:] if p != OMIT]):
                    if tail and sum(map(len, tail)) + len(p) > chars:
                        break
                    tail.insert(0, p)
                return "\n".join(tail)
        return "(not available)"

    def echoes(self, ch: Chapter) -> tuple[str, set[int]]:
        """The sentences an earlier translated chapter has word for word, with its English, and
        the numbers of this chapter's paragraphs that hold them."""
        shown: dict[str, str] = {}
        where: set[int] = set()
        for n, p in enumerate(ch.paras, 1):
            for key, sentence in lines(p):
                for seq, m in self.store.repeats.get(key, []):
                    data = self.store.output_data("translate", seq) if seq < ch.seq else None
                    if not data:
                        continue
                    prev = self.store.chapter(seq)
                    if len(data["paras"]) != len(prev.paras) + 1 or data["paras"][m] == OMIT:
                        continue   # translated from an older copy of the source, so it doesn't line up
                    shown.setdefault(key, f"- {sentence}\n  {label(prev)}: {data['paras'][m]}")
                    where.add(n)
                    break
        return "\n".join(shown.values()), where

    def prepare(self, ch: Chapter, style: str | None = None) -> Job:
        src = self.source(ch)
        if style is None:
            style = self.style(ch) if self.style else taste.guidance([], {}, ch.seq, self.cfg.style)
        hits = self.hits(ch)
        recaps, missing = self.recaps(ch)
        echoes, echoed = self.echoes(ch)
        user = (f"POSITION: {self.part_name(ch)}, {label(ch)}\n\n"
                f"STORY SO FAR (recaps of the chapters just before this one):\n{recaps}\n\n"
                f"WHO'S WHO (from earlier chapters):\n{self.cast(ch, hits)}\n\n"
                f"HOW THE PREVIOUS CHAPTER ENDS IN ENGLISH (for voice and wording; do not output):\n"
                f"{self.previous_end(ch)}\n\n"
                f"GLOSSARY:\n{glossary_block(hits)}\n\n"
                + (f"LINES SEEN BEFORE (and the paragraph each is in there, in English):\n{echoes}\n\n"
                   if echoes else "")
                + (f"{style}\n\n" if style else "")
                + f"CHAPTER (numbered paragraphs, [0] is the title):\n{number_paragraphs(src)}")
        req = Request(self.model, self.system(prompts.TRANSLATE_SYSTEM), user, max_tokens=64000,
                      effort=self.effort)
        terms = [h.term for h in enforced(hits)]
        return Job(ch.seq, self.key(ch), req, {
            "source": src, "glossary": glossary_block(hits), "terms": terms,
            "binding": self.store.binding, "echoes": echoes, "echoed": echoed, "style": style,
            "missing_recaps": missing,
        }, self.made(ch))

    def start(self, ch: Chapter) -> Job:
        """A chapter that is stale only because the glossary changed gets the paragraphs that don't
        follow it put right, and keeps the rest of its English."""
        row = None if self.whole else self.store.output(self.name, ch.seq)
        made = json.loads(row["made"]) if row and row["made"] else None
        if not made or row["key"] == self.key(ch) or made["base"] != sha(*self.inputs(ch)):
            return self.prepare(ch)
        data = json.loads(row["data"])
        issues = self.behind(ch, made, data)
        if not issues:
            return self.prepare(ch)
        hits = self.hits(ch)
        job = Job(ch.seq, self.key(ch), None, {
            "source": self.source(ch), "glossary": glossary_block(hits),
            "terms": [h.term for h in enforced(hits)], "binding": self.store.binding,
            "update": data, "targets": sorted({i.para for i in issues}),
        }, self.made(ch))
        job.request = self.repair_request(job, dict(enumerate(data["paras"])), issues, job.ctx["targets"])
        return job

    def finish_update(self, job: Job, reply: Reply) -> Outcome:
        """Take the paragraphs put right into the chapter's saved English."""
        src, data = job.ctx["source"], dict(job.ctx["update"])
        matcher = Matcher(job.ctx["terms"], job.ctx["binding"])
        stray: list[int] = []
        new, dups = parse_numbered(reply.text, stray)
        if not set(new) & set(job.ctx["targets"]):
            raise ModelError("the reply had none of the paragraphs asked for")
        out = dict(enumerate(data["paras"]))
        for n in job.ctx["targets"]:
            if n in new and n not in dups and n not in stray and new[n] != OMIT \
                    and self.no_worse(src[n], new[n], out[n], matcher):
                out[n] = new[n]
        data["paras"] = [out[n] for n in range(len(src))]
        data["warnings"] = [str(i) for i in check_translation(src, out, matcher).issues] \
            + [w for w in data.get("warnings", []) if not w.startswith("[")]
        return Outcome(data, reply.model, [reply.usage], data["warnings"])

    def finish(self, job: Job, reply: Reply, backend: Backend) -> Outcome:
        if "update" in job.ctx:
            return self.finish_update(job, reply)
        src: list[str] = job.ctx["source"]
        matcher = Matcher(job.ctx["terms"], job.ctx.get("binding"))
        fixed_lines = {n: line for n, p in enumerate(src) if n and (line := fixed_line(p))}
        fixed_lines.update({n: "" for n, p in enumerate(src) if not p.strip()})   # no title

        def read(text: str) -> tuple[dict[int, str], list[int], list[int]]:
            stray: list[int] = []
            out, dups = parse_numbered(text, stray)
            out.update(fixed_lines)
            return out, dups, stray

        out, *odd = read(reply.text)
        usage = [reply.usage]
        check = check_translation(src, out, matcher, *odd)
        retried = False
        if any(i.kind == "extra" for i in check.issues):
            # A number past the end usually means a paragraph was split and every later one
            # shifted, which repairing single paragraphs can't put right (and dropping the extra
            # line would lose the real last paragraph). Translate the whole chapter once more.
            retried = True
            again = backend.complete(replace(job.request, user=job.request.user + prompts.RENUMBER_NOTE))
            usage.append(again.usage)
            out, *odd = read(again.text)
            check = check_translation(src, out, matcher, *odd)
        rounds = 0
        while check.issues and rounds < self.cfg.repair_rounds:
            # Soft issues (a glossary term missed) get one try; hard ones get every round.
            targets = check.paras(hard_only=rounds > 0)
            if not targets:
                break
            rounds += 1
            fix = backend.complete(self.repair_request(job, out, check.issues, targets))
            usage.append(fix.usage)
            fixed = read(fix.text)[0]
            for n in targets:
                if n in fixed:
                    out[n] = fixed[n]
            check = check_translation(src, out, matcher)
        for n in [n for n in out if n >= len(src)]:
            del out[n]
        if check.hard:
            shown = "; ".join(str(i) for i in check.hard[:5])
            raise ModelError(f"{len(check.hard)} paragraph problem(s) left after "
                             + ("a full retry and " if retried else "")
                             + f"{rounds} repair round(s): {shown}")
        polished = reviewed = 0
        skipped: list[str] = []
        plain = dict(out)
        if self.cfg.polish:
            for first, last in self.sections(len(src) - 1, self.SECTION):
                try:
                    polished += self.polish(job, out, first, last, matcher, backend, usage)
                except (RetryLater, BackendSetupError):
                    raise
                except ModelError as e:
                    skipped.append(f"the English of [{first}] to [{last}] wasn't polished: {e}")
        if self.cfg.review:
            found: list[Issue] = []
            for first, last in self.sections(len(src) - 1, self.CHECKED):
                try:
                    found += self.review(job, out, 0 if first == 1 else first, last, backend, usage)
                except (RetryLater, BackendSetupError):
                    raise
                except ModelError as e:
                    # Nobody has compared the polished wording here with the Chinese, so don't keep it.
                    for n in range(first, last + 1):
                        polished -= out[n] != plain[n]
                        out[n] = plain[n]
                    skipped.append(f"the meaning of [{first}] to [{last}] wasn't checked: {e}")
            if found:
                try:
                    reviewed = self.correct(job, out, found, matcher, backend, usage)
                except (RetryLater, BackendSetupError):
                    raise
                except ModelError as e:
                    skipped.append("mistakes of meaning were found in " + ", ".join(f"[{i.para}]" for i in found)
                                   + f" but not put right: {e}")
        if polished or reviewed:
            check = check_translation(src, out, matcher)
        warnings = [str(i) for i in check.issues] + skipped
        if job.ctx.get("missing_recaps"):
            warnings.append(f"translated without {job.ctx['missing_recaps']} earlier recap(s)")
        data = {"paras": [out[n] for n in range(len(src))], "repairs": rounds,
                "retried": retried, "polished": polished, "reviewed": reviewed, "warnings": warnings}
        return Outcome(data, reply.model, usage, warnings)

    @staticmethod
    def side_by_side(job: Job, out: dict[int, str], first: int = 0, last: int | None = None) -> str:
        """The finished chapter or a stretch of it, each Chinese paragraph with its English, for
        an editor's prompt."""
        src: list[str] = job.ctx["source"]
        stop = len(src) if last is None else min(last + 1, len(src))
        pairs = "\n".join(f"[{n}] {src[n]}\n    {out[n]}" for n in range(max(0, first), stop) if n in out)
        return (f"GLOSSARY:\n{job.ctx['glossary']}\n\nCHAPTER (each Chinese paragraph, then its "
                f"English):\n{pairs}")

    @staticmethod
    def no_worse(src: str, new: str, old: str, matcher: Matcher) -> bool:
        """Whether a reworded paragraph passes the checks at least as well as the one it replaces."""
        one = check_translation([src], {0: new}, matcher)
        return not one.hard and len(one.issues) <= len(check_translation([src], {0: old}, matcher).issues)

    @classmethod
    def sections(cls, paras: int, size: int) -> list[tuple[int, int]]:
        """Paragraphs 1 to `paras` in even stretches of about `size`, as (first, last)."""
        parts = max(1, round(paras / size))
        ends = [round(paras * i / parts) for i in range(parts + 1)]
        return [(a + 1, b) for a, b in zip(ends, ends[1:]) if b > a]

    def polish(self, job: Job, out: dict[int, str], first: int, last: int, matcher: Matcher,
               backend: Backend, usage: list[dict]) -> int:
        """Have a section of the finished chapter edited to read like a novel. Returns how many
        paragraphs changed. An edit that fails the checks, loses much of a paragraph's length or
        rewords a line an earlier chapter has is dropped for the wording it was to replace."""
        src: list[str] = job.ctx["source"]
        user = (self.side_by_side(job, out, first - self.AROUND, last + self.AROUND)
                + (f"\n\n{job.ctx['style']}" if job.ctx["style"] else "")
                + f"\n\nEdit only paragraphs [{first}] to [{last}]. The others are there for context.")
        edit = backend.complete(Request(self.model, self.system(prompts.POLISH_SYSTEM), user, max_tokens=32000,
                                        effort=self.effort))
        usage.append(edit.usage)
        stray: list[int] = []
        new, dups = parse_numbered(edit.text, stray)
        changed = 0
        for n, text in new.items():
            if not first <= n <= last or n in dups or n in stray or n in job.ctx["echoed"]:
                continue
            if out[n] == OMIT or fixed_line(src[n]) is not None:
                continue
            words = len(out[n].split())
            if text in (out[n], "", OMIT) or (words >= 12 and len(text.split()) < 0.6 * words):
                continue
            if self.no_worse(src[n], text, out[n], matcher):
                out[n] = text
                changed += 1
        return changed

    def passage(self, job: Job, first: int, last: int, backend: Backend,
                usage: list[dict]) -> list[str]:
        """Translate only paragraphs first to last of a prepared chapter, and polish them if that
        is on, for comparing versions. Nothing is saved. Raises ModelError if it can't be read."""
        src: list[str] = job.ctx["source"]
        want = range(first, last + 1)
        matcher = Matcher(job.ctx["terms"], job.ctx.get("binding"))

        def problems() -> list[Issue]:
            found = check_translation([src[n] for n in want],
                                      {n - first: out[n] for n in want if n in out}, matcher)
            return [replace(i, para=i.para + first) for i in found.issues]

        reply = backend.complete(replace(job.request, max_tokens=16000, user=job.request.user
                                         + f"\n\nTranslate only paragraphs [{first}] to [{last}]. "
                                           "The others are there for context."))
        usage.append(reply.usage)
        out = {n: t for n, t in parse_numbered(reply.text)[0].items() if n in want}
        issues = problems()
        if issues:
            targets = sorted({i.para for i in issues})
            fix = backend.complete(self.repair_request(job, out, issues, targets))
            usage.append(fix.usage)
            out.update({n: t for n, t in parse_numbered(fix.text)[0].items() if n in targets})
            bad = [i for i in problems() if i.hard or i.kind == "omit"]
            if bad:
                raise ModelError("; ".join(map(str, bad[:3])))
        if self.cfg.polish:
            self.polish(job, out, first, last, matcher, backend, usage)
        return [out[n] for n in want]

    def review(self, job: Job, out: dict[int, str], first: int, last: int, backend: Backend,
               usage: list[dict]) -> list[Issue]:
        """Have a section of the finished chapter compared with the Chinese. Returns the mistakes of
        meaning found. A reply that can't be read is asked for once more, then raises ModelError."""
        src: list[str] = job.ctx["source"]
        req = Request(self.model, self.system(prompts.REVIEW_SYSTEM),
                      self.side_by_side(job, out, first - self.AROUND, last + self.AROUND)
                      + f"\n\nCheck only paragraphs [{first}] to [{last}]. The others are there for context.",
                      max_tokens=16000, effort=self.effort, schema=prompts.REVIEW_SCHEMA)
        for tried in (False, True):
            look = backend.complete(req)
            usage.append(look.usage)
            try:
                notes = {int(m["paragraph"]): str(m["problem"]).strip() for m in look.json()["mistakes"]}
                break
            except (KeyError, TypeError, ValueError, ModelError) as e:
                if tried:
                    raise ModelError(f"the check's reply couldn't be read ({e})") from None
        return [Issue(n, "meaning", why, False) for n, why in sorted(notes.items())
                if first <= n <= last and why and fixed_line(src[n]) is None]

    def correct(self, job: Job, out: dict[int, str], found: list[Issue], matcher: Matcher,
                backend: Backend, usage: list[dict]) -> int:
        """Redo the paragraphs a review found wrong. Returns how many changed. One that then fails
        the checks is dropped for the one it was to replace, so a review never costs a chapter."""
        src: list[str] = job.ctx["source"]
        targets = [i.para for i in found]
        fix = backend.complete(self.repair_request(job, out, found, targets))
        usage.append(fix.usage)
        stray: list[int] = []
        fixed, dups = parse_numbered(fix.text, stray)
        changed = 0
        for n in targets:
            if n not in fixed or n in dups or n in stray or fixed[n] in (out[n], OMIT):
                continue
            if self.no_worse(src[n], fixed[n], out[n], matcher):
                out[n] = fixed[n]
                changed += 1
        return changed

    def repair_request(self, job: Job, out: dict[int, str], issues: list[Issue],
                       targets: list[int]) -> Request:
        src: list[str] = job.ctx["source"]
        problems = "\n".join(f"- {i}" for i in issues if i.para in targets)
        now = "\n".join(f"[{n}] {out[n]}" for n in targets if n in out and n < len(src)) or "(none)"
        redo = "\n".join(f"[{n}] {src[n]}" for n in targets if n < len(src))
        around = sorted({m for n in targets for m in (n - 1, n + 1)
                         if 0 <= m < len(src) and m not in targets and m in out
                         and out[m] != OMIT})
        context = "\n".join(f"[{m}] {out[m]}" for m in around) or "(none)"
        user = (f"PROBLEMS FOUND:\n{problems}\n\n"
                f"GLOSSARY:\n{job.ctx['glossary']}\n\n"
                f"SOURCE PARAGRAPHS TO TRANSLATE AGAIN:\n{redo}\n\n"
                f"THEIR ENGLISH NOW:\n{now}\n\n"
                f"ENGLISH AROUND THEM (for continuity; do not output these):\n{context}\n\n"
                + (f"LINES SEEN BEFORE (and the paragraph each is in there, in English):\n{job.ctx['echoes']}\n\n"
                   if set(targets) & job.ctx.get("echoed", set()) else "")
                + (f"{job.ctx['style']}\n\n" if job.ctx.get("style") else "") +
                f"Output only paragraphs {', '.join(f'[{n}]' for n in targets)}.")
        return Request(self.model, self.system(prompts.REPAIR_SYSTEM), user, max_tokens=32000,
                       effort=self.effort)


def recheck_warnings(store: Store) -> int:
    """Recompute the warnings saved with every translation under the current checks and
    glossary, without asking the model; outputs keep their keys. Returns how many
    chapters' warnings changed."""
    matcher = active_matcher(store.terms(), store.binding)
    rows = store.outputs("translate")
    changed = 0
    for ch in store.chapters(list(rows)):
        data = json.loads(rows[ch.seq]["data"])
        out = dict(enumerate(data["paras"]))
        found = [str(i) for i in check_translation([ch.title] + ch.paras, out, matcher).issues]
        found += [w for w in data.get("warnings", []) if not w.startswith("[")]   # notes, not checks
        if found != data.get("warnings", []):
            data["warnings"] = found
            store.update_output_data("translate", ch.seq, data)
            changed += 1
    return changed


OPENING = 8000   # characters of a book's opening that describe() shows


def clean_store(cfg: Config, store: Store) -> Cleaned:
    """Clean the source text of a store that already has work in it, and carry the work over. A
    translation loses the paragraphs its source lost, so the two still line up. A chapter that lost
    only whole paragraphs stays current; one with a paragraph trimmed is left to be redone, since
    its English may have the debris in it."""
    chapters = store.chapters(kinds=("chapter", "extra", "note"))
    done = clean(chapters)
    if not done:
        return done
    trimmed = {t[0] for t in done.trimmed}
    lost: dict[int, set[int]] = {}
    for seq, n, _ in done.dropped:
        lost.setdefault(seq, set()).add(n)

    _replace_source(cfg, store, chapters, trimmed)
    for seq, gone in lost.items():
        data = store.output_data("translate", seq)
        if data:
            data["paras"] = [p for n, p in enumerate(data["paras"]) if n not in gone]
            store.update_output_data("translate", seq, data)
    return done


def _replace_source(cfg: Config, store: Store, chapters: list[Chapter], redo: set[int]) -> None:
    """Put a changed source in the store. Work that was up to date stays so, but for the chapters
    in `redo`: where words end is judged from the whole text, so any chapter's key can move with it."""
    was = {}
    for name in STAGES:
        stage, rows = make_stage(name, cfg, store), store.outputs(name)
        was[name] = [c.seq for c in store.chapters([s for s in rows if s not in redo])
                     if rows[c.seq]["key"] == stage.key(c)]
    store.replace_chapters(chapters)
    for name, seqs in was.items():
        stage = make_stage(name, cfg, store)
        for c in store.chapters(seqs):
            store.rekey_output(name, c.seq, stage.key(c), stage.made(c))


def restore_story(cfg: Config, store: Store) -> list[Chapter]:
    """Put back story that an earlier version took for an author's postscript, in a store that
    already has work in it. Only the chapters it returns have to be done again."""
    chapters = store.chapters(kinds=("chapter", "extra", "note"))
    back = []
    for c in chapters:
        if c.kind != "note" and c.stripped and _PS.match(c.stripped[0]):
            paras, gone = split_author_notes(c.paras + c.stripped)
            if len(paras) > len(c.paras):
                c.paras, c.stripped = paras, gone
                back.append(c)
    if back:
        mend(chapters)    # what came back is as the file has it; the rest is done already, and doing
        clean(chapters)   # it again changes nothing
        _replace_source(cfg, store, chapters, {c.seq for c in back})
        recount_terms(store)
    return back


def describe(cfg: Config, store: Store, backend: Backend) -> str:
    """Have a book other than Lord of the Mysteries described for the prompts, once, from its opening."""
    if prompts.is_lotm(cfg.title_zh) or store.meta("about"):
        return store.meta("about", "")
    opening = ""
    for c in store.chapters():
        opening += f"{c.title}\n{c.text}\n\n"
        if len(opening) > OPENING:
            break
    req = Request(cfg.model("decide"), prompts.ABOUT_SYSTEM, f"TITLE: {cfg.title_zh}\n\nOPENING:\n{opening[:OPENING]}",
                  max_tokens=4000, effort="low", schema=prompts.ABOUT_SCHEMA)
    reply = backend.complete(req)
    store.log_usage("decide", reply.model, reply.usage, batch=False)
    about = " ".join(str(reply.json().get("about", "")).split())
    store.set_meta("about", about)
    return about


STAGES = {"extract": ExtractStage, "summarize": SummarizeStage, "translate": TranslateStage}


def make_stage(name: str, cfg: Config, store: Store) -> Stage:
    return STAGES[name](cfg, store)
