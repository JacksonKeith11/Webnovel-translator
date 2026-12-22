"""SQLite store: the source chapters, the glossary, and every stage's output.

The glossary lives here rather than in any prompt. Each stage's output is saved
with the content key of the inputs that produced it, so "what needs doing" is a
key comparison: a chapter is pending for a stage when its saved key is missing or
differs from the key its current inputs would produce.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterable, Iterator

from .echoes import repeated_lines
from .epub_in import Chapter

SCHEMA = """
CREATE TABLE IF NOT EXISTS chapters (
    seq        INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,            -- chapter | extra | note
    part       INTEGER NOT NULL,
    part_title TEXT NOT NULL,
    number     INTEGER,                  -- 第N章 as printed (restarts each part)
    gnum       INTEGER,                  -- running chapter number across the book
    title      TEXT NOT NULL,
    paras      TEXT NOT NULL,            -- JSON list of paragraphs
    stripped   TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS chapters_gnum ON chapters(gnum);

CREATE TABLE IF NOT EXISTS terms (
    zh           TEXT PRIMARY KEY,       -- the exact surface string in the source
    en           TEXT,                   -- its required English rendering
    category     TEXT NOT NULL DEFAULT 'other',
    status       TEXT NOT NULL,          -- candidate | decided | confirmed | seed | rejected
    note         TEXT NOT NULL DEFAULT '',   -- shown to the translator with the term
    avoid        TEXT NOT NULL DEFAULT '[]', -- JSON list of renderings that must not appear
    accept       TEXT NOT NULL DEFAULT '[]', -- JSON list of other forms the check accepts (pence)
    alternatives TEXT NOT NULL DEFAULT '[]',
    gloss        TEXT NOT NULL DEFAULT '',   -- what the extractor said it is
    reasoning    TEXT NOT NULL DEFAULT '',
    review       INTEGER NOT NULL DEFAULT 0, -- 1-5, how much a person should look at it
    freq         INTEGER NOT NULL DEFAULT 0, -- occurrences in extracted chapters
    chapters     INTEGER NOT NULL DEFAULT 0, -- extracted chapters it appears in
    first_seq    INTEGER,
    version      TEXT NOT NULL DEFAULT '',   -- DECIDE_VERSION of the model's decision
    updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS outputs (
    stage      TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    key        TEXT NOT NULL,
    data       TEXT NOT NULL,            -- JSON, stage-specific
    model      TEXT NOT NULL DEFAULT '',
    usage      TEXT NOT NULL DEFAULT '{}',
    made       TEXT NOT NULL DEFAULT '',  -- JSON, what the key was made from (Stage.made), '' if not known
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (stage, seq)
);

CREATE TABLE IF NOT EXISTS batches (
    id         TEXT PRIMARY KEY,
    stage      TEXT NOT NULL,
    items      TEXT NOT NULL,            -- JSON {custom_id: {"seq": n, "key": k}}
    status     TEXT NOT NULL DEFAULT 'submitted',  -- submitted | collected
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS meta (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL                  -- JSON
);

CREATE TABLE IF NOT EXISTS usage_log (
    id         INTEGER PRIMARY KEY,
    stage      TEXT NOT NULL,
    model      TEXT NOT NULL,
    batch      INTEGER NOT NULL DEFAULT 0,
    input      INTEGER NOT NULL DEFAULT 0,
    output     INTEGER NOT NULL DEFAULT 0,
    cache_read INTEGER NOT NULL DEFAULT 0,
    cache_write INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

TERM_ACTIVE = ("decided", "confirmed", "seed")   # statuses whose rendering is enforced
TERM_LOCKED = ("confirmed", "seed")              # statuses the model may not change


@dataclass
class Term:
    zh: str
    en: str | None
    category: str = "other"
    status: str = "candidate"
    note: str = ""
    avoid: list[str] | None = None
    alternatives: list[str] | None = None
    gloss: str = ""
    reasoning: str = ""
    review: int = 0
    freq: int = 0
    chapters: int = 0
    first_seq: int | None = None
    accept: list[str] | None = None   # other forms that count as the rendering (penny: pence)
    version: str = ""

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Term":
        return cls(
            zh=r["zh"], en=r["en"], category=r["category"], status=r["status"],
            note=r["note"], avoid=json.loads(r["avoid"]),
            alternatives=json.loads(r["alternatives"]), gloss=r["gloss"],
            reasoning=r["reasoning"], review=r["review"], freq=r["freq"],
            chapters=r["chapters"], first_seq=r["first_seq"], accept=json.loads(r["accept"]),
            version=r["version"],
        )


class Store:
    def __init__(self, path: str):
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        # Stores made before a column existed get it added.
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(terms)")}
        if "accept" not in cols:
            self.conn.execute("ALTER TABLE terms ADD COLUMN accept TEXT NOT NULL DEFAULT '[]'")
        if "version" not in cols:
            self.conn.execute("ALTER TABLE terms ADD COLUMN version TEXT NOT NULL DEFAULT ''")
        if "made" not in {r[1] for r in self.conn.execute("PRAGMA table_info(outputs)")}:
            self.conn.execute("ALTER TABLE outputs ADD COLUMN made TEXT NOT NULL DEFAULT ''")
        self.conn.commit()
        self._lock = threading.RLock()
        self._binding = None
        self._repeats = None

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self.conn
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    def q(self, sql: str, args: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, tuple(args)).fetchall()

    # --- chapters -------------------------------------------------------------

    def replace_chapters(self, chapters: list[Chapter]) -> None:
        self._binding = self._repeats = None
        with self.tx() as c:
            c.execute("DELETE FROM chapters")
            c.executemany(
                "INSERT INTO chapters (seq, kind, part, part_title, number, gnum, title, paras, stripped)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                [(ch.seq, ch.kind, ch.part, ch.part_title, ch.number, ch.gnum, ch.title,
                  json.dumps(ch.paras, ensure_ascii=False),
                  json.dumps(ch.stripped, ensure_ascii=False)) for ch in chapters],
            )

    def chapter(self, seq: int) -> Chapter | None:
        rows = self.q("SELECT * FROM chapters WHERE seq=?", (seq,))
        return self._chapter(rows[0]) if rows else None

    def chapters(self, seqs: Iterable[int] | None = None, kinds=("chapter", "extra")) -> list[Chapter]:
        rows = self.q(
            f"SELECT * FROM chapters WHERE kind IN ({','.join('?' * len(kinds))}) ORDER BY seq",
            kinds,
        )
        out = [self._chapter(r) for r in rows]
        if seqs is not None:
            wanted = set(seqs)
            out = [c for c in out if c.seq in wanted]
        return out

    @property
    def binding(self):
        """The book's word-boundary statistics (glossary.Binding), built once per store:
        a second or two for a book of four million characters."""
        if self._binding is None:
            from .glossary import Binding   # glossary imports Term from here
            self._binding = Binding("\n".join(c.title + "\n" + c.text for c in self.chapters()))
        return self._binding

    @property
    def repeats(self) -> dict[str, list[tuple[int, int]]]:
        """The lines that come back in a later chapter (echoes.repeated_lines), found once per store."""
        if self._repeats is None:
            self._repeats = repeated_lines(self.chapters())
        return self._repeats

    @staticmethod
    def _chapter(r: sqlite3.Row) -> Chapter:
        return Chapter(
            seq=r["seq"], kind=r["kind"], part=r["part"], part_title=r["part_title"],
            number=r["number"], gnum=r["gnum"], title=r["title"],
            paras=json.loads(r["paras"]), stripped=json.loads(r["stripped"]),
        )

    def story_seqs_before(self, seq: int, n: int) -> list[int]:
        rows = self.q(
            "SELECT seq FROM chapters WHERE kind IN ('chapter','extra') AND seq < ?"
            " ORDER BY seq DESC LIMIT ?", (seq, n))
        return [r["seq"] for r in reversed(rows)]

    # --- terms ----------------------------------------------------------------

    def terms(self, statuses: Iterable[str] | None = None) -> list[Term]:
        if statuses is None:
            rows = self.q("SELECT * FROM terms ORDER BY freq DESC, zh")
        else:
            st = tuple(statuses)
            rows = self.q(
                f"SELECT * FROM terms WHERE status IN ({','.join('?' * len(st))})"
                " ORDER BY freq DESC, zh", st)
        return [Term.from_row(r) for r in rows]

    def term(self, zh: str) -> Term | None:
        rows = self.q("SELECT * FROM terms WHERE zh=?", (zh,))
        return Term.from_row(rows[0]) if rows else None

    def upsert_term(self, t: Term) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO terms (zh, en, category, status, note, avoid, alternatives, gloss,
                                      reasoning, review, freq, chapters, first_seq, accept, version, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))
                   ON CONFLICT(zh) DO UPDATE SET
                     en=excluded.en, category=excluded.category, status=excluded.status,
                     note=excluded.note, avoid=excluded.avoid, alternatives=excluded.alternatives,
                     accept=excluded.accept, version=excluded.version,
                     gloss=excluded.gloss, reasoning=excluded.reasoning, review=excluded.review,
                     freq=excluded.freq, chapters=excluded.chapters, first_seq=excluded.first_seq,
                     updated_at=datetime('now')""",
                (t.zh, t.en, t.category, t.status, t.note,
                 json.dumps(t.avoid or [], ensure_ascii=False),
                 json.dumps(t.alternatives or [], ensure_ascii=False),
                 t.gloss, t.reasoning, t.review, t.freq, t.chapters, t.first_seq,
                 json.dumps(t.accept or [], ensure_ascii=False), t.version),
            )

    def delete_term(self, zh: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM terms WHERE zh=?", (zh,))

    # --- meta -----------------------------------------------------------------

    def meta(self, name: str, default=None):
        rows = self.q("SELECT value FROM meta WHERE name=?", (name,))
        return json.loads(rows[0]["value"]) if rows else default

    def set_meta(self, name: str, value) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO meta (name, value) VALUES (?,?)"
                      " ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                      (name, json.dumps(value, ensure_ascii=False)))

    # --- outputs --------------------------------------------------------------

    def output(self, stage: str, seq: int) -> sqlite3.Row | None:
        rows = self.q("SELECT * FROM outputs WHERE stage=? AND seq=?", (stage, seq))
        return rows[0] if rows else None

    def output_data(self, stage: str, seq: int):
        row = self.output(stage, seq)
        return json.loads(row["data"]) if row else None

    def outputs(self, stage: str) -> dict[int, sqlite3.Row]:
        return {r["seq"]: r for r in self.q("SELECT * FROM outputs WHERE stage=?", (stage,))}

    def save_output(self, stage: str, seq: int, key: str, data, model: str, usage: dict,
                    made: dict | None = None) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO outputs (stage, seq, key, data, model, usage, made) VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(stage, seq) DO UPDATE SET key=excluded.key, data=excluded.data,
                     model=excluded.model, usage=excluded.usage, made=excluded.made, created_at=datetime('now')""",
                (stage, seq, key, json.dumps(data, ensure_ascii=False), model, json.dumps(usage),
                 json.dumps(made, ensure_ascii=False) if made else ""),
            )

    def update_output_data(self, stage: str, seq: int, data) -> None:
        """Rewrite an output's data in place, keeping its key (so it stays current)."""
        with self.tx() as c:
            c.execute("UPDATE outputs SET data=? WHERE stage=? AND seq=?",
                      (json.dumps(data, ensure_ascii=False), stage, seq))

    def rekey_output(self, stage: str, seq: int, key: str, made: dict) -> None:
        """Mark an output as current for inputs that changed without changing what it should be."""
        with self.tx() as c:
            c.execute("UPDATE outputs SET key=?, made=? WHERE stage=? AND seq=?",
                      (key, json.dumps(made, ensure_ascii=False), stage, seq))

    def log_usage(self, stage: str, model: str, usage: dict, batch: bool) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO usage_log (stage, model, batch, input, output, cache_read, cache_write)"
                " VALUES (?,?,?,?,?,?,?)",
                (stage, model, int(batch), usage.get("input", 0), usage.get("output", 0),
                 usage.get("cache_read", 0), usage.get("cache_write", 0)),
            )

    # --- batches --------------------------------------------------------------

    def add_batch(self, batch_id: str, stage: str, items: dict) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO batches (id, stage, items) VALUES (?,?,?)",
                      (batch_id, stage, json.dumps(items)))

    def batches(self, status: str | None = None) -> list[sqlite3.Row]:
        if status:
            return self.q("SELECT * FROM batches WHERE status=? ORDER BY created_at", (status,))
        return self.q("SELECT * FROM batches ORDER BY created_at")

    def mark_batch(self, batch_id: str, status: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE batches SET status=? WHERE id=?", (status, batch_id))
