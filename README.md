# lotm-translator

A translation pipeline for **Lord of the Mysteries** (诡秘之主): Chinese EPUB in, English EPUB out,
with names and terms held consistent across all ~1,400 chapters. It uses Claude through the
Anthropic API.

No novel text ships with this repository. You bring your own EPUB.

## Why it's built this way

Translating one chapter well is easy for a strong model. Translating 1,400 chapters so that they
read as one book is the hard part. Each design choice below follows from a specific way long
machine translation breaks.

| What goes wrong | What this does about it |
|---|---|
| A name or term gets a new English rendering every few chapters | A **glossary** lives in SQLite, outside any prompt. Each chapter's prompt carries only the entries that occur in it, so the prompt stays small however large the glossary grows. |
| A transliterated Western name gets pinyin (克莱恩 → "Kelaien") | The naming policy is written for this book: recover the Western name the author was sounding out (Klein). Use pinyin only for Chinese people. Translate titles, Sequences, gods and items into English. |
| One person with several identities gets merged into one name | The unit of consistency is the **surface string**, not the entity. Klein Moretti, Sherlock Moriarty and Gehrman Sparrow stay three names. Who is who goes in each entry's note, which the translator sees. |
| A full name drifts from its parts (Klein Moretti vs. Moretti) | A dotted name is **composed from its decided parts** (克莱恩 + 莫雷蒂 → Klein Moretti), and `terms check` flags any mismatch. |
| 愚者 is counted inside 不属于这个时代的愚者 | Terms are matched **leftmost-longest without overlap**, so a stretch of text counts once. A rejected longer phrase shields the shorter term inside it. |
| Paragraphs get skipped, merged or cut off, and nobody notices | Paragraphs go in **numbered** and must come back one for one. Missing, extra or duplicate paragraphs are exact checks, not length guesses. A side-by-side bilingual edition comes free. |
| A model leaves Chinese in, or misses a glossary term | Every reply is **checked**: Chinese left over, empty paragraphs, required renderings missing, retired renderings used. **Only the broken paragraphs** are re-translated, with the English around them for continuity. A chapter that can't be fixed is never saved half-done. |
| Callbacks, running jokes and scene state get lost between chapters | Each chapter is translated with **recaps of the chapters just before it**. The recaps are written chapter by chapter, independently, so they can run in parallel and in batches, unlike a rolling summary that has to run in sequence. |
| Fixing one name means re-running the whole book | Every output is saved under a **content key** (source + the glossary entries it uses + prompt version + model + effort). Change a rendering and only the chapters that contain it become pending. Recaps aren't part of the translation key, so a reworded recap doesn't trigger re-translation. |
| A full book costs a lot | Every stage can run as a **Message Batch** at half price. The static system prompt is cached. `estimate` prices a run before you start, and it switches to measured numbers once some chapters have run. |
| Author notes get translated as story ("PS: vote for me!") | The reader drops leave notices and afterwords, postscripts at the end of chapters, and thank-you notes in titles. The translator can mark any leftover as `<omit>`. |

There's deliberately no separate English-only polish pass. With a strong translator model and a
voice guide written for this book, a second rewrite costs as much again and adds risk of drift.
The paragraph-level checks and repairs are where the second look goes.

## Setup

Requires Python 3.11+.

```bash
git clone <this repo> && cd lotm-translator
python -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
python -m pytest -q
```

Credentials: `ant auth login` (or set `ANTHROPIC_API_KEY`). Then, in a working folder:

```bash
lotmtl init                       # writes project.toml, loads a small starter glossary
lotmtl ingest path/to/book.epub   # chapters, side stories; author notes set aside
lotmtl estimate                   # what the remaining stages would cost
```

## The pipeline

```
ingest → extract → decide → (you review) → summarize → translate → check → export
```

1. **extract**: finds candidate terms in each chapter: names, organizations, Sequences, gods,
   prayer formulas, codenames. Only exact strings from the text are kept. Then every term is
   counted across the book.
2. **decide**: picks one English rendering per term. Terms go in frequency order, in batches,
   and each batch sees the related decisions already made. Every decision records its
   reasoning, alternatives, a note for the translator, and a 1–5 priority for human review.
3. **review**: you set the canon. Set any rendering with `lotmtl terms set 源 "English"`, or
   export the glossary to a spreadsheet and import it back with `lotmtl terms export
   glossary.tsv` / `lotmtl terms import glossary.tsv`. When you change a rendering, the old one
   goes on an avoid list, so leftovers get caught.
4. **summarize**: writes a short English recap of every chapter, used as context for the
   chapters after it.
5. **translate**: translates each chapter as numbered paragraphs, using the glossary entries it
   contains and recaps of the chapters before it, then checks and repairs the result.
6. **check**: rechecks saved translations against the *current* glossary and lists chapters that
   are out of date.
7. **export**: writes an EPUB with parts, a nested table of contents and a glossary appendix.
   `--bilingual` puts each Chinese paragraph above its English.

A sensible first run is a small one:

```bash
lotmtl extract --range 1-30
lotmtl decide
lotmtl terms list --review 3          # what deserves a look
lotmtl summarize --range 1-30
lotmtl translate --range 1-5          # read these before going further
lotmtl show 1
lotmtl export first-five.epub --range 1-5
```

Then a whole part at half price:

```bash
lotmtl extract --range p1 --batch     # p1 = Part 1; "1-213" works too
lotmtl batch collect                  # once it has ended (usually within an hour)
lotmtl decide
lotmtl summarize --range p1 --batch
lotmtl batch collect
lotmtl translate --range p1 --batch
lotmtl batch collect
lotmtl check --range p1
```

Selections: `1-50` means running chapter numbers across the book (the book's own 第N章 numbering
restarts in every part), `p3` means a whole part, and `s1440-s1447` means document positions
(handy for the side stories). `lotmtl chapters` lists everything.

## Settings

`project.toml` (written by `init`) sets the model and effort for each stage. Everything defaults to
**Claude Opus 5.5**. Translation is most of the bill. At list prices, the whole book with
batching costs roughly $63 to translate on Opus 5.5, $32 on Sonnet 5.5 and under $2 on Haiku 5.5,
plus about $35 for extraction and recaps on Opus. These are estimates from character counts;
`lotmtl estimate` gives yours, and `lotmtl status` shows what you've spent. If you're thinking of
switching the translator model, try a few chapters on each and compare first.

`[run]` sets parallelism for direct runs, how many earlier chapters' recaps go with each chapter,
repair rounds, and the refusal fallback. When the fallback is on, a request the model declines is
retried on a fallback model in the same call, for direct runs. Batches don't support it; a
declined batch item is reported on collect and can be re-run directly.

## Glossary statuses

| status | meaning |
|---|---|
| `candidate` | found by extraction, not decided yet; not enforced |
| `decided` | chosen by the model; enforced; the model may revise it |
| `confirmed` | set by you; enforced; the model never changes it |
| `seed` | from the starter list; treated like `confirmed` |
| `rejected` | not a term (an ordinary word, or a fragment of a longer name) |

Category `contextual` marks a word that is a title in some places and an ordinary word in others
(正义: the codename Justice, or plain justice). The translator sees it with its note, but the
automatic check doesn't demand the rendering.

## Layout

```
lotmtl/
  epub_in.py    read the EPUB; classify chapters, notes, side stories; strip author postscripts
  store.py      SQLite: chapters, glossary, stage outputs with their keys, batches, usage
  glossary.py   leftmost-longest matcher, prompt blocks, consistency checks
  prompts.py    the system prompts (static per stage, so they cache)
  stages.py     extract / summarize / translate: prepare → finish (check, repair) → save
  decide.py     glossary decisions in ordered batches
  validate.py   numbered-paragraph parsing and checks
  runner.py     direct runs (parallel) and Message Batches (submit, collect)
  llm.py        Claude backend (streaming, caching, refusal fallback, batches) and a test fake
  estimate.py   cost estimates, calibrated by real usage once available
  export.py     EPUB 3 writer, optionally bilingual
  cli.py        the `lotmtl` command
tests/          synthetic EPUB and a scripted model; no network
```
