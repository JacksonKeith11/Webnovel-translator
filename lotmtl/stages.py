"""The per-chapter stages: extract terms, summarize, translate.

Each stage splits its work three ways so the same code serves direct runs and
batch runs:

    prepare(chapter) -> Job        main thread; reads the store; builds the request
    finish(job, reply, backend)    any thread; checks the reply, may send repairs
    save(job, outcome)             main thread; writes the store

`key(chapter)` is the content hash of everything the output depends on. A chapter
is pending for a stage when no output is saved under its current key.
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any

from . import prompts
from .cast import cast_sheet, parse_recap
from .config import Config
from .epub_in import Chapter
from .glossary import (Matcher, active_matcher, clean_zh, enforced, glossary_block,
                       glossary_fingerprint)
from .llm import (Backend, BackendSetupError, ModelError, Reply, Request, UsageLimitError)
from .mend import LOST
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


@dataclass
class Outcome:
    data: Any
    model: str
    usage: list[dict] = field(default_factory=list)   # one entry per request sent
    warnings: list[str] = field(default_factory=list)


def label(ch: Chapter) -> str:
    if ch.kind == "chapter":
        return f"Chapter {ch.gnum}"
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

    @property
    def matcher(self) -> Matcher:
        if self._matcher is None:
            self._matcher = active_matcher(self.store.terms(), self.store.binding)
        return self._matcher

    def key(self, ch: Chapter) -> str:
        raise NotImplementedError

    def pending(self, chapters: list[Chapter], force: bool = False) -> list[Chapter]:
        if force:
            return list(chapters)
        done = self.store.outputs(self.name)
        return [c for c in chapters if c.seq not in done or done[c.seq]["key"] != self.key(c)]

    def prepare(self, ch: Chapter) -> Job:
        raise NotImplementedError

    def finish(self, job: Job, reply: Reply, backend: Backend) -> Outcome:
        raise NotImplementedError

    def save(self, job: Job, out: Outcome) -> None:
        total: dict = {}
        for u in out.usage:
            add_usage(total, u)
        self.store.save_output(self.name, job.seq, job.key, out.data, out.model, total)

    def after_run(self) -> None:
        """Hook for work that needs every chapter's output (e.g. aggregating terms)."""


# ----------------------------------------------------------------------- extract


class ExtractStage(Stage):
    name = role = "extract"

    def key(self, ch: Chapter) -> str:
        return sha(prompts.EXTRACT_VERSION, self.model, ch.title, ch.paras)

    def prepare(self, ch: Chapter) -> Job:
        known = Matcher(self.store.terms(), self.store.binding).hits(ch.title + "\n" + ch.text)
        known_list = "、".join(h.term.zh for h in known) or "(none)"
        user = (f"KNOWN TERMS (skip these):\n{known_list}\n\n"
                f"CHAPTER:\n{ch.title}\n" + "\n".join(ch.paras))
        req = Request(self.model, prompts.EXTRACT_SYSTEM, user, max_tokens=16000,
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

    def key(self, ch: Chapter) -> str:
        hits = self.matcher.hits(ch.title + "\n" + ch.text)
        return sha(prompts.SUMMARIZE_VERSION, self.model, ch.title, ch.paras,
                   glossary_fingerprint(hits))

    def prepare(self, ch: Chapter) -> Job:
        hits = self.matcher.hits(ch.title + "\n" + ch.text)
        user = (f"GLOSSARY:\n{glossary_block(hits)}\n\n"
                f"{label(ch).upper()}:\n{ch.title}\n" + "\n".join(ch.paras))
        req = Request(self.model, prompts.SUMMARIZE_SYSTEM, user, max_tokens=8000,
                      effort=self.effort)
        return Job(ch.seq, self.key(ch), req)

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
    chapters translated from then on.
    """

    name = role = "translate"

    def source(self, ch: Chapter) -> list[str]:
        return [ch.title] + ch.paras

    def key(self, ch: Chapter) -> str:
        src = self.source(ch)
        hits = self.matcher.hits("\n".join(src))
        return sha(prompts.TRANSLATE_VERSION, self.model, self.effort, src,
                   glossary_fingerprint(hits))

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

    def prepare(self, ch: Chapter) -> Job:
        src = self.source(ch)
        hits = self.matcher.hits("\n".join(src))
        recaps, missing = self.recaps(ch)
        user = (f"POSITION: {self.part_name(ch)}, {label(ch)}\n\n"
                f"STORY SO FAR (recaps of the chapters just before this one):\n{recaps}\n\n"
                f"WHO'S WHO (from earlier chapters):\n{self.cast(ch, hits)}\n\n"
                f"HOW THE PREVIOUS CHAPTER ENDS IN ENGLISH (for voice and wording; do not output):\n"
                f"{self.previous_end(ch)}\n\n"
                f"GLOSSARY:\n{glossary_block(hits)}\n\n"
                f"CHAPTER (numbered paragraphs, [0] is the title):\n{number_paragraphs(src)}")
        req = Request(self.model, prompts.TRANSLATE_SYSTEM, user, max_tokens=64000,
                      effort=self.effort)
        terms = [h.term for h in enforced(hits)]
        return Job(ch.seq, self.key(ch), req, {
            "source": src, "glossary": glossary_block(hits), "terms": terms,
            "binding": self.store.binding,
            "missing_recaps": missing,
        })

    def finish(self, job: Job, reply: Reply, backend: Backend) -> Outcome:
        src: list[str] = job.ctx["source"]
        matcher = Matcher(job.ctx["terms"], job.ctx.get("binding"))
        fixed_lines = {n: line for n, p in enumerate(src) if n and (line := fixed_line(p))}

        def read(text: str) -> tuple[dict[int, str], list[int]]:
            out, dups = parse_numbered(text)
            out.update(fixed_lines)
            return out, dups

        out, dups = read(reply.text)
        usage = [reply.usage]
        check = check_translation(src, out, matcher, dups)
        retried = False
        if any(i.kind == "extra" for i in check.issues):
            # A number past the end usually means a paragraph was split and every later one
            # shifted, which repairing single paragraphs can't put right (and dropping the extra
            # line would lose the real last paragraph). Translate the whole chapter once more.
            retried = True
            again = backend.complete(replace(job.request, user=job.request.user + prompts.RENUMBER_NOTE))
            usage.append(again.usage)
            out, dups = read(again.text)
            check = check_translation(src, out, matcher, dups)
        rounds = 0
        while check.issues and rounds < self.cfg.repair_rounds:
            # Soft issues (a glossary term missed) get one try; hard ones get every round.
            targets = check.paras(hard_only=rounds > 0)
            if not targets:
                break
            rounds += 1
            fix = backend.complete(self.repair_request(job, out, check.issues, targets))
            usage.append(fix.usage)
            fixed, _ = read(fix.text)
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
            try:
                polished = self.polish(job, out, matcher, backend, usage)
            except (UsageLimitError, BackendSetupError):
                raise
            except ModelError as e:
                skipped.append(f"the English wasn't polished: {e}")
        if self.cfg.review:
            try:
                reviewed = self.review(job, out, matcher, backend, usage, read)
            except (UsageLimitError, BackendSetupError):
                raise
            except ModelError as e:
                # Nobody has compared the polished wording with the Chinese, so don't keep it.
                out, polished = plain, 0
                skipped.append(f"the meaning wasn't checked: {e}")
        if polished or reviewed:
            check = check_translation(src, out, matcher)
        warnings = [str(i) for i in check.issues] + skipped
        if job.ctx.get("missing_recaps"):
            warnings.append(f"translated without {job.ctx['missing_recaps']} earlier recap(s)")
        data = {"paras": [out[n] for n in range(len(src))], "repairs": rounds,
                "retried": retried, "polished": polished, "reviewed": reviewed, "warnings": warnings}
        return Outcome(data, reply.model, usage, warnings)

    @staticmethod
    def side_by_side(job: Job, out: dict[int, str]) -> str:
        """The finished chapter, each Chinese paragraph with its English, for an editor's prompt."""
        src: list[str] = job.ctx["source"]
        pairs = "\n".join(f"[{n}] {src[n]}\n    {out[n]}" for n in range(len(src)))
        return (f"GLOSSARY:\n{job.ctx['glossary']}\n\nCHAPTER (each Chinese paragraph, then its "
                f"English):\n{pairs}")

    @staticmethod
    def no_worse(src: str, new: str, old: str, matcher: Matcher) -> bool:
        """Whether a reworded paragraph passes the checks at least as well as the one it replaces."""
        one = check_translation([src], {0: new}, matcher)
        return not one.hard and len(one.issues) <= len(check_translation([src], {0: old}, matcher).issues)

    def polish(self, job: Job, out: dict[int, str], matcher: Matcher, backend: Backend,
               usage: list[dict]) -> int:
        """Have the finished chapter's English edited to read like a novel. Returns how many
        paragraphs changed. An edit that fails the checks, or loses much of a paragraph's
        length, is dropped for the wording it was to replace."""
        src: list[str] = job.ctx["source"]
        edit = backend.complete(Request(self.model, prompts.POLISH_SYSTEM, self.side_by_side(job, out),
                                        max_tokens=32000, effort=self.effort))
        usage.append(edit.usage)
        new, dups = parse_numbered(edit.text)
        changed = 0
        for n, text in new.items():
            if not 0 < n < len(src) or n in dups or out[n] == OMIT or fixed_line(src[n]) is not None:
                continue
            words = len(out[n].split())
            if text in (out[n], "", OMIT) or (words >= 12 and len(text.split()) < 0.6 * words):
                continue
            if self.no_worse(src[n], text, out[n], matcher):
                out[n] = text
                changed += 1
        return changed

    def review(self, job: Job, out: dict[int, str], matcher: Matcher, backend: Backend,
               usage: list[dict], read) -> int:
        """Have the finished chapter compared with the Chinese for meaning, and redo the
        paragraphs found wrong. Returns how many changed. A redone paragraph that fails the
        checks is dropped for the one it was to replace, so a review never costs a chapter."""
        src: list[str] = job.ctx["source"]
        look = backend.complete(Request(
            self.model, prompts.REVIEW_SYSTEM, self.side_by_side(job, out), max_tokens=16000, effort=self.effort))
        usage.append(look.usage)
        notes, _ = parse_numbered(look.text)
        found = [Issue(n, "meaning", why, False) for n, why in sorted(notes.items())
                 if n < len(src) and why and fixed_line(src[n]) is None]
        if not found:
            return 0
        targets = [i.para for i in found]
        fix = backend.complete(self.repair_request(job, out, found, targets))
        usage.append(fix.usage)
        fixed, _ = read(fix.text)
        changed = 0
        for n in targets:
            if n not in fixed or fixed[n] == out[n] or fixed[n] == OMIT:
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
                f"Output only paragraphs {', '.join(f'[{n}]' for n in targets)}.")
        return Request(self.model, prompts.REPAIR_SYSTEM, user, max_tokens=32000,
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
        found += [w for w in data.get("warnings", []) if w.startswith("translated without")]
        if found != data.get("warnings", []):
            data["warnings"] = found
            store.update_output_data("translate", ch.seq, data)
            changed += 1
    return changed


STAGES = {"extract": ExtractStage, "summarize": SummarizeStage, "translate": TranslateStage}


def make_stage(name: str, cfg: Config, store: Store) -> Stage:
    return STAGES[name](cfg, store)
