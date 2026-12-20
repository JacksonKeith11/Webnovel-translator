"""Glossary decisions: turn candidate terms into one English rendering each.

Candidates go to the model in batches, most frequent first, and the batches run
in order: every batch sees the decisions already made that relate to its terms
(a name's parts, longer names containing it), so spellings stay consistent as the
glossary grows past anything that would fit in one prompt.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import prompts
from .config import Config
from .glossary import composed_name, split_dotted
from .llm import Backend, Request
from .store import TERM_ACTIVE, TERM_LOCKED, Store, Term


@dataclass
class DecideStats:
    decided: int = 0
    rejected: int = 0
    composed: int = 0
    batches: int = 0


def snippets(zh: str, texts: list[tuple[int, str]], first_seq: int | None,
             n: int = 2, width: int = 40) -> list[str]:
    out = []
    for seq, text in texts:
        if first_seq and seq < first_seq:
            continue
        i = text.find(zh)
        if i >= 0:
            s = text[max(0, i - width): i + len(zh) + width].replace("\n", " ")
            out.append(s)
            if len(out) >= n:
                break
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


def build_request(cfg: Config, batch: list[Term], decided: dict[str, Term],
                  texts: list[tuple[int, str]]) -> Request:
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
    user = ("ALREADY DECIDED, RELATED TO THESE CANDIDATES:\n"
            + ("\n".join(rel_lines) or "(none)")
            + "\n\nCANDIDATES:\n" + "\n".join(blocks)
            + "\n\nReturn one decision for every candidate, with zh copied exactly.")
    return Request(cfg.model("decide"), prompts.DECIDE_SYSTEM, user, max_tokens=32000,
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
            t.category = d.get("category") or t.category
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
        reply = backend.complete(build_request(cfg, batch, decided, texts))
        store.log_usage("decide", reply.model, reply.usage, batch=False)
        skipped = apply_decisions(store, batch, reply.json(), decided, stats)
        stats.batches += 1
        log(f"batch {stats.batches}: {len(batch) - len(skipped)} decided"
            + (f", {len(skipped)} skipped (left as candidates)" if skipped else "")
            + f"; {len(rest)} to go")
        queue = rest
    return stats
