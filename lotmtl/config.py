"""Project settings, read from project.toml."""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROLES = ("extract", "decide", "summarize", "translate")


@dataclass
class Config:
    root: str
    title: str = "Lord of the Mysteries"
    title_zh: str = "诡秘之主"
    author: str = ""
    db: str = "work/lotm.sqlite"
    models: dict[str, str] = field(default_factory=lambda: {r: "claude-opus-5-5" for r in ROLES})
    effort: dict[str, str] = field(default_factory=dict)
    backend: str = "claude-code"   # claude-code (your Claude plan) | api (billed per token)
    claude_bin: str = "claude"
    call_timeout: int = 1800        # seconds per claude -p call
    wait_on_limit: bool = True      # sleep through a plan usage limit and carry on
    concurrency: int = 1
    context_chapters: int = 3
    repair_rounds: int = 2
    polish: bool = True             # an edit of each finished chapter's English (more usage)
    review: bool = True             # then a comparison with the Chinese for meaning (more usage)
    style: str = "freer"            # freer (natural English first) | closer (to the Chinese) | ""
    refusal_fallback: bool = True
    decide_batch_size: int = 30

    @property
    def db_path(self) -> str:
        return os.path.join(self.root, self.db)

    def model(self, role: str) -> str:
        return self.models[role]


def example_text() -> str:
    return Path(__file__).with_name("project.example.toml").read_text(encoding="utf-8")


def load(path: str = "project.toml") -> Config:
    if not os.path.exists(path):
        raise SystemExit(f"{path} not found; run `lotmtl init` first")
    with open(path, "rb") as f:
        data = tomllib.load(f)
    book, run = data.get("book", {}), data.get("run", {})
    cfg = Config(root=os.path.dirname(os.path.abspath(path)))
    cfg.title = book.get("title", cfg.title)
    cfg.title_zh = book.get("title_zh", cfg.title_zh)
    cfg.author = book.get("author", cfg.author)
    cfg.db = book.get("db", cfg.db)
    cfg.models.update(data.get("models", {}))
    cfg.effort.update(data.get("effort", {}))
    for k in ("concurrency", "context_chapters", "repair_rounds", "decide_batch_size",
              "call_timeout"):
        if k in run:
            setattr(cfg, k, int(run[k]))
    for k in ("refusal_fallback", "wait_on_limit", "polish", "review"):
        if k in run:
            setattr(cfg, k, bool(run[k]))
    for k in ("backend", "claude_bin", "style"):
        if k in run:
            setattr(cfg, k, str(run[k]))
    if cfg.backend not in ("claude-code", "api"):
        raise SystemExit(f'[run] backend must be "claude-code" or "api", not {cfg.backend!r}')
    if cfg.style not in ("freer", "closer", ""):
        raise SystemExit(f'[run] style must be "freer", "closer" or "", not {cfg.style!r}')
    unknown = set(cfg.models) - set(ROLES)
    if unknown:
        raise SystemExit(f"unknown model role(s) in [models]: {', '.join(sorted(unknown))}")
    return cfg
