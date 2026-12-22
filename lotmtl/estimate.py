"""Rough cost estimates before spending anything.

Token counts are estimated from character counts. Once some chapters have been
translated, the measured averages in the usage log replace the guesses, so the
estimate gets better as you go.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from .store import Store

# $ per million tokens: input, output, cache read. Anthropic list prices as of
# December 2026; check https://www.anthropic.com/pricing before a big run.
PRICES = {
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "claude-opus-5-6": (4.00, 20.00, 0.20),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
BATCH_DISCOUNT = 0.5

# Assumptions behind the guesses (replaced by measurements when available).
TOKENS_PER_ZH_CHAR = 1.2      # Chinese source text
OUT_TOKENS_PER_ZH_CHAR = 0.85  # English translation of it
THINKING_SHARE = {"low": 0.1, "medium": 0.3, "high": 0.6, "xhigh": 1.0, "max": 1.5}
SYSTEM_TOKENS = 1800           # cached after the first request
PER_CHAPTER_EXTRA_IN = {"extract": 300, "summarize": 400, "translate": 2000}
OUT_FIXED = {"extract": 400, "summarize": 450}


@dataclass
class Estimate:
    stage: str
    model: str
    chapters: int
    input_tokens: int
    output_tokens: int
    direct: float
    batch: float
    measured: bool


def measured_ratio(store: Store, stage: str) -> tuple[float, float] | None:
    """(input, output) tokens per source character, from what has actually run."""
    rows = store.q("SELECT seq, usage FROM outputs WHERE stage=?", (stage,))
    if len(rows) < 3:
        return None
    chars = tin = tout = 0
    for r in rows:
        ch = store.chapter(r["seq"])
        u = json.loads(r["usage"])
        chars += len(ch.title) + sum(len(p) for p in ch.paras)
        tin += u.get("input", 0) + u.get("cache_read", 0) + u.get("cache_write", 0)
        tout += u.get("output", 0)
    return (tin / chars, tout / chars) if chars else None


def estimate(store: Store, stage: str, model: str, effort: str | None, seqs: list[int]) -> Estimate:
    chs = store.chapters(seqs)
    chars = sum(len(c.title) + sum(len(p) for p in c.paras) for c in chs)
    m = measured_ratio(store, stage)
    if m:
        tin, tout = int(chars * m[0]), int(chars * m[1])
    else:
        tin = int(chars * TOKENS_PER_ZH_CHAR) + len(chs) * (SYSTEM_TOKENS + PER_CHAPTER_EXTRA_IN[stage])
        base_out = (chars * OUT_TOKENS_PER_ZH_CHAR if stage == "translate"
                    else len(chs) * OUT_FIXED[stage])
        tout = int(base_out * (1 + THINKING_SHARE.get(effort or "medium", 0.3)))
    pin, pout, pcache = PRICES.get(model, PRICES["claude-opus-5-5"])
    # The system prompt is read from cache on every chapter but the first.
    cached = max(0, len(chs) - 1) * SYSTEM_TOKENS if not m else 0
    cost = ((tin - cached) * pin + cached * pcache + tout * pout) / 1e6
    return Estimate(stage, model, len(chs), tin, tout, cost, cost * BATCH_DISCOUNT, bool(m))
