"""Glossary decisions: turn candidate terms into one English rendering each.

Candidates go to the model in batches, most frequent first, and the batches run
in order: every batch sees the decisions already made that relate to its terms
(a name's parts, longer names containing it), so spellings stay consistent as the
glossary grows past anything that would fit in one prompt.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import prompts
from .config import Config
from .glossary import CONTEXTUAL, clean_zh, composed_name, shared_renderings, split_dotted
from .llm import Backend, ModelError, Request
from .store import TERM_ACTIVE, TERM_LOCKED, Store, Term


@dataclass
class DecideStats:
    decided: int = 0
    rejected: int = 0
    composed: int = 0
    batches: int = 0


def ask(store: Store, backend: Backend, req: Request) -> dict:
    """Send a request whose reply is JSON, once more if it can't be read."""
    for last in (False, True):
        reply = backend.complete(req)
        store.log_usage("decide", reply.model, reply.usage, batch=False)
        try:
            return reply.json()
        except ModelError:
            if last:
                raise


def system(cfg: Config, store: Store, prompt: str) -> str:
    return prompts.for_book(prompt, cfg.title_zh, store.meta("about", ""))


def snippets(zh: str, texts: list[tuple[int, str]], first_seq: int | None,
             n: int = 4, width: int = 40) -> list[str]:
    """A term in use: its first appearance, then others spread evenly over the rest of the
    book, since a word's first uses can all be the ordinary one, or all the special one."""
    where = [text for seq, text in texts if not (first_seq and seq < first_seq) and zh in text]
    if len(where) > n:
        where = [where[round(i * (len(where) - 1) / (n - 1))] for i in range(n)]
    out = []
    for text in where:
        i = text.find(zh)
        out.append(text[max(0, i - width): i + len(zh) + width].replace("\n", " "))
    return out


def related(t: Term, decided: dict[str, Term], limit: int = 12) -> list[Term]:
    """Decided terms that share text with `t`: its dotted parts, terms inside it,
    and terms it is inside."""
    parts = set(split_dotted(t.zh) or [])
    out = []
    for d in decided.values():
        if d.zh == t.zh:
            continue
        if d.zh in parts or (len(d.zh) >= 2 and d.zh in t.zh) or (len(t.zh) >= 2 and t.zh in d.zh):
            out.append(d)
    out.sort(key=lambda d: -d.freq)
    return out[:limit]


def build_request(cfg: Config, store: Store, batch: list[Term], decided: dict[str, Term],
                  texts: list[tuple[int, str]], first: str = "") -> Request:
    blocks, rel_seen, rel_lines = [], set(), []
    for t in batch:
        lines = [f"- {t.zh}  (occurs {t.freq}× in {t.chapters} chapter(s); extractor says: "
                 f"{t.category}; {t.gloss or 'no gloss'})"]
        for s in snippets(t.zh, texts, t.first_seq):
            lines.append(f"    e.g. …{s}…")
        composed = composed_name(t.zh, decided)
        if composed:
            lines.append(f"    its parts are already decided: {composed}")
        blocks.append("\n".join(lines))
        for d in related(t, decided):
            if d.zh not in rel_seen:
                rel_seen.add(d.zh)
                rel_lines.append(f"{d.zh} = {d.en}" + (f"  — {d.note}" if d.note else ""))
    user = ((first + "\n\n" if first else "") + "ALREADY DECIDED, RELATED TO THESE CANDIDATES:\n"
            + ("\n".join(rel_lines) or "(none)")
            + "\n\nCANDIDATES:\n" + "\n".join(blocks)
            + "\n\nReturn one decision for every candidate, with zh copied exactly.")
    return Request(cfg.model("decide"), system(cfg, store, prompts.DECIDE_SYSTEM), user, max_tokens=32000,
                   effort=cfg.effort.get("decide"), schema=prompts.DECIDE_SCHEMA)


def apply_decisions(store: Store, batch: list[Term], result: dict,
                    decided: dict[str, Term], stats: DecideStats) -> list[str]:
    """Write a batch's decisions. Returns the candidates the model skipped."""
    by_zh = {t.zh: t for t in batch}
    answered = set()
    for d in result.get("decisions", []):
        t = by_zh.get(d.get("zh", ""))
        if t is None or t.status in TERM_LOCKED:
            continue
        answered.add(t.zh)
        t.reasoning = d.get("reasoning", "")
        t.alternatives = [a for a in d.get("alternatives", []) if a]
        if not d.get("is_term", True):
            t.status, t.en = "rejected", None
            stats.rejected += 1
        else:
            t.status = "decided"
            t.en = d.get("en", "").strip() or None
            t.category = CONTEXTUAL if d.get("contextual") else d.get("category") or t.category
            t.version = prompts.DECIDE_VERSION
            t.note = d.get("note", "").strip()
            t.review = max(1, min(5, int(d.get("review", 3))))
            # A full name follows its parts. The model is told so, but this makes
            # it certain; the model's own choice is kept as an alternative.
            composed = composed_name(t.zh, decided)
            if composed and t.en != composed:
                if t.en and t.en not in t.alternatives:
                    t.alternatives.append(t.en)
                t.en = composed
                stats.composed += 1
            if t.en:
                decided[t.zh] = t
                stats.decided += 1
            else:
                t.status = "candidate"
        store.upsert_term(t)
    return [zh for zh in by_zh if zh not in answered]


def decide(cfg: Config, store: Store, backend: Backend, limit: int | None = None,
           min_freq: int = 2, log=print) -> DecideStats:
    candidates = [t for t in store.terms(["candidate"]) if t.freq >= min_freq]
    candidates.sort(key=lambda t: (-t.freq, t.zh))
    if limit:
        candidates = candidates[:limit]
    decided = {t.zh: t for t in store.terms(TERM_ACTIVE) if t.en}
    texts = [(c.seq, c.title + "\n" + c.text) for c in store.chapters()]
    stats = DecideStats()
    size = max(1, cfg.decide_batch_size)
    # Frequency order already puts most parts before wholes (a name's parts occur at
    # least as often as the name). A dotted name whose parts are still queued waits
    # for a later batch, so it can be composed from them.
    queue = list(candidates)
    while queue:
        queued = {t.zh for t in queue}
        batch, rest = [], []
        for t in queue:
            parts = split_dotted(t.zh) or []
            waiting = any(p not in decided and p in queued for p in parts)
            if len(batch) < size and not waiting:
                batch.append(t)
            else:
                rest.append(t)
        if not batch:
            batch, rest = rest[:size], rest[size:]
        found = ask(store, backend, build_request(cfg, store, batch, decided, texts))
        skipped = apply_decisions(store, batch, found, decided, stats)
        stats.batches += 1
        log(f"batch {stats.batches}: {len(batch) - len(skipped)} decided"
            + (f", {len(skipped)} skipped (left as candidates)" if skipped else "")
            + f"; {len(rest)} to go")
        queue = rest
    return stats


# --------------------------------------------------------------------- audit


@dataclass
class Audit:
    renamed: list[str] = field(default_factory=list)      # what changed, for a log
    contextual: list[str] = field(default_factory=list)   # terms found to be ordinary words too
    settled: int = 0                                      # shared renderings looked at


def tidy(store: Store) -> list[str]:
    """Fixes to the model's own decisions that need no model: sentence punctuation caught at
    the end of a term, and full names whose parts have since been given another rendering."""
    changed = []
    for t in store.terms(["decided", "candidate"]):
        zh = clean_zh(t.zh)
        if zh != t.zh:
            store.delete_term(t.zh)
            if len(zh) >= 2 and store.term(zh) is None:
                old, t.zh = t.zh, zh
                t.en = t.en.rstrip(".,;:!? ") if t.en else t.en
                store.upsert_term(t)
                changed.append(f"{old} is now {zh}")
    active = {t.zh: t for t in store.terms(TERM_ACTIVE) if t.en}
    for t in active.values():
        composed = composed_name(t.zh, active)
        if t.status == "decided" and composed and composed != t.en:
            changed.append(f"{t.zh}: {t.en} is now {composed}")
            t.en = composed
            store.upsert_term(t)
    return changed


def flag_contextual(cfg: Config, store: Store, backend: Backend, size: int = 200) -> list[str]:
    """Ask which terms decided under an older prompt are ordinary words as well. New
    decisions say so themselves; this brings older ones up to date, once."""
    old = [t for t in store.terms(["decided"]) if t.en and t.version != prompts.DECIDE_VERSION]
    found = []
    for i in range(0, len(old), size):
        batch = old[i:i + size]
        user = "TERMS:\n" + "\n".join(
            f"{t.zh} = {t.en}  [{t.category}]" + (f"  — {t.note}" if t.note else "") for t in batch)
        reply = ask(store, backend, Request(cfg.model("decide"), system(cfg, store, prompts.CONTEXTUAL_SYSTEM),
                                            user, max_tokens=8000, effort=cfg.effort.get("decide"),
                                            schema=prompts.CONTEXTUAL_SCHEMA))
        ordinary = set(reply.get("contextual", []))
        for t in batch:
            if t.zh in ordinary and t.category != CONTEXTUAL:
                t.category = CONTEXTUAL
                found.append(t.zh)
            t.version = prompts.DECIDE_VERSION
            store.upsert_term(t)
    return found


def settle_shared(cfg: Config, store: Store, backend: Backend) -> tuple[int, list[str]]:
    """Have the model look again at terms that share one rendering. The most used one, and
    any set by a person, keep theirs; the others may keep it too if they name the same
    thing. Each group is asked about once. Returns (groups looked at, changes)."""
    settled = {tuple(g) for g in store.meta("shared_settled", [])}
    groups = []
    for group in shared_renderings(store.terms()):
        sig = tuple(sorted(t.zh for t in group) + [group[0].en.lower()])
        ours = [t for t in group[1:] if t.status == "decided"]
        if ours and sig not in settled:
            groups.append((sig, group, ours))
    changed: list[str] = []
    if not groups:
        return 0, changed
    texts = [(c.seq, c.title + "\n" + c.text) for c in store.chapters()]
    size = max(1, cfg.decide_batch_size // 2)
    for i in range(0, len(groups), size):
        part = groups[i:i + size]
        batch = [t for _, _, ours in part for t in ours]
        before = {t.zh: t.en for t in batch}
        decided = {t.zh: t for t in store.terms(TERM_ACTIVE) if t.en and t.zh not in before}
        first = prompts.SHARED_NOTE + "\n" + "\n".join(
            f"- {', '.join(t.zh for t in ours)} now render(s) as {group[0].en!r}, the same as "
            + ", ".join(t.zh + (f" ({t.note})" if t.note else "") for t in group if t not in ours)
            for _, group, ours in part)
        reply = ask(store, backend, build_request(cfg, store, batch, decided, texts, first))
        apply_decisions(store, batch, reply, decided, DecideStats())
        for t in batch:
            now = store.term(t.zh)
            if now.en != before[t.zh]:
                changed.append(f"{t.zh}: {before[t.zh]} is now {now.en or 'not a term'}")
        settled |= {sig for sig, _, _ in part}
        store.set_meta("shared_settled", sorted(settled))
    return len(groups), changed


def audit(cfg: Config, store: Store, backend: Backend) -> Audit:
    """Look over the glossary as a whole. Cheap to call again: with nothing new to look at
    it sends no requests."""
    a = Audit(renamed=tidy(store))
    a.contextual = flag_contextual(cfg, store, backend)
    a.settled, changed = settle_shared(cfg, store, backend)
    a.renamed += changed
    return a
