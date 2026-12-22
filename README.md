# lotm-translator

A translation pipeline for **Lord of the Mysteries** (诡秘之主): Chinese EPUB in, English EPUB out,
with names and terms held consistent across all ~1,400 chapters. It takes other Chinese novels too: set
`title_zh` in `project.toml`, and the book is described to the model from its own opening instead.

It runs on your **Claude plan** by default: each request goes through Claude Code (`claude -p`) on
your computer and counts against your plan's usage, with no API key and no per-token bill. It can
also use the Claude API instead, billed per token, which adds half-price Message Batches.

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
| 红月 is found inside 绯红月光, or 道格 (Doug) inside 知道格斗 | Chinese has no spaces, so **word boundaries come from the book's own statistics**: a match is refused when the character beside it nearly always pairs with the term's edge (绯 with 红). No dictionary, so an unfamiliar name is never cut in two. |
| An ordinary word is forced into a title ("a Spectator in a cinema") | Such terms are marked **`contextual`** when they're decided. The translator is told the rendering is only for the name or title, and the check doesn't demand it. |
| Two different things get the same English | `decide` ends with an **audit**: terms that share a rendering go back to the model once (the most used one keeps it), full names follow their parts, and terms caught with a full stop are trimmed. |
| The scraped file has holes: 祂 became `?`, and whole lines are garbled | The reader **mends the source** (`mend.py`): a lost character is marked □, which the prompts explain, and a line whose bytes slipped by one is put back in step. |
| The scrape is full of adverts: "remember this site's address", a site's name inside a sentence, leftover HTML | `clean.py` **takes out reader-site debris** by rule, and keeps the sentence an advert was stuck to. |
| A prayer or a letter comes back 300 chapters later in different words | A long sentence the book **repeats word for word** (`echoes.py`) goes to the translator with the English the earlier chapter gave it, and the polish leaves it alone. |
| Spelling, numbers and titles drift between chapters | A **fixed style sheet** in the prompt, and the **end of the previous chapter's English** with each chapter. Scene breaks are set by the program, not the model. |
| Paragraphs get skipped, merged or cut off, and nobody notices | Paragraphs go in **numbered** and must come back one for one. Missing, extra or duplicate paragraphs are exact checks, not length guesses. A side-by-side bilingual edition comes free. |
| A model leaves Chinese in, or misses a glossary term | Every reply is **checked**: Chinese left over, empty paragraphs, required renderings missing (in any grammatical form: "Beyonders" and "pence" count for Beyonder and penny, and an entry can list other accepted forms), retired renderings used. **Only the broken paragraphs** are re-translated, with the English around them for continuity. A reply with a paragraph number past the end, which usually means one paragraph was split and the rest shifted, gets one full retry instead, since no single-paragraph fix can realign it. A chapter that can't be fixed is never saved half-done. |
| Callbacks, running jokes and scene state get lost between chapters | Each chapter is translated with **recaps of the chapters just before it**. The recaps are written chapter by chapter, independently, so they can run in parallel and in batches, unlike a rolling summary that has to run in sequence. |
| Someone's voice, their name for a friend, or what they know changes hundreds of chapters later | Each recap also notes, for the people in it, how they speak, what they call others and what they learned. A chapter gets a **character sheet** built from those notes (`cast.py`), only from chapters before it. |
| The translation gives away a mystery the original keeps | The glossary notes know the whole story, so the prompts say to **keep a hint a hint** and be exactly as vague as the Chinese; the meaning review looks for slips. |
| Fixing one name means re-running the whole book | Every output is saved under a **content key** (source + the glossary entries it uses + prompt version + model + effort). Change a rendering and only the chapters that contain it become pending, and of those only the **paragraphs that don't follow it** are sent back; a chapter whose English already does is passed without a request. Recaps aren't part of the translation key, so a reworded recap doesn't trigger re-translation. |
| The connection drops, or Claude has a fault | Not the chapter's failure: it goes back in the queue and the run **tries again every few minutes**. A reply that can't be read costs its chapter one try, never the run. |
| A full book takes a lot of usage | On a plan, a run **paces itself through usage limits**: when one is hit, the chapter goes back in the queue and the run sleeps until the reset, then carries on (or stops, with `--no-wait`, and resumes when you rerun it). On the API, every stage can run as a **Message Batch** at half price. `estimate` sizes a run before you start, and it switches to measured numbers once some chapters have run. |
| Author notes get translated as story ("PS: vote for me!") | The reader drops leave notices and afterwords, postscripts at the end of chapters, and thank-you notes in titles. A "PS" that opens a chapter takes only itself, not the story under it. The translator can mark any leftover as `<omit>`; each one gets a second opinion and is then listed as a warning, so nothing leaves the book unseen. |

After the checks and repairs, each chapter gets two more looks, both on by default. The **polish**
(`polish` in `[run]`) is a line edit that sees the Chinese beside the English, so it can fix what
still sounds translated without drifting; edits that fail the checks are dropped. It works on about 25
paragraphs at a time, because an editor given the whole chapter changes far less. The **meaning
review** (`review`) then compares the result with the Chinese for the sentence that is fluent,
complete and wrong (a misread idiom, the wrong he or she, a memory told as if it were happening), and
only the paragraphs found wrong are redone. It takes about 35 paragraphs at a time and answers in a fixed
form, so a muddled reply can't pass for "no mistakes"; if one can't be read twice running, the
polish of that section is dropped, since nobody has checked it. Together they add about five to eight
requests a chapter; turn either off in `project.toml` to save usage.

## Setup

Requires Python 3.11+.

```bash
git clone <this repo> && cd lotm-translator
python -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
python -m pytest -q
```

To run on your Claude plan, install [Claude Code](https://code.claude.com) and sign in once by
running `claude` and choosing your Claude account. Then, in a working folder:

```bash
lotmtl init                       # writes project.toml, loads a small starter glossary
lotmtl doctor                     # checks Claude Code is installed and signed in (one tiny request)
lotmtl ingest path/to/book.epub   # chapters, side stories; author notes set aside
lotmtl estimate                   # how much usage the stages would take
```

Keep the working folder somewhere permanent, such as your own computer: it holds the database
with the glossary, recaps and translations, and it contains the book, so it doesn't belong in git.

## The pipeline

```
ingest → extract → decide → (you review) → summarize → translate → check → export
```

1. **extract**: finds candidate terms in each chapter: names, organizations, Sequences, gods,
   prayer formulas, codenames. Only exact strings from the text are kept. Then every term is
   counted across the book.
2. **decide**: picks one English rendering per term. Terms go in frequency order, in batches,
   and each batch sees the related decisions already made. Every decision records its
   reasoning, alternatives, a note for the translator, and a 1–5 priority for human review. The
   model sees each term in four places spread over the book. Then the audit described above.
3. **review**: you set the canon. Set any rendering with `lotmtl terms set 源 "English"`, or
   export the glossary to a spreadsheet and import it back with `lotmtl terms export
   glossary.tsv` / `lotmtl terms import glossary.tsv`. When you change a rendering, the old one
   goes on an avoid list, so leftovers get caught. The spreadsheet's `accept` column lists other
   forms the check should count (`pence` for penny), separated by `|`; `lotmtl check` then
   refreshes the saved warnings without translating anything again.
4. **summarize**: writes a short English recap of every chapter, with notes on its people, used
   as context for the chapters after it.
5. **translate**: translates each chapter as numbered paragraphs, using the glossary entries it
   contains, recaps of the chapters before it and the character sheet, then checks, repairs,
   polishes and reviews the result.
6. **check**: rechecks saved translations against the *current* glossary and lists chapters that
   are out of date.
7. **export**: writes an EPUB with parts, a nested table of contents and a glossary appendix
   (names only: the notes give the story away). A lead-in that ends in a colon in the Chinese is set in one
   paragraph with the speech after it, as English does. `--bilingual` keeps every paragraph apart and puts each Chinese paragraph above its English.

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

Then a whole part. On a plan this can run for hours or days. Leave it running in a terminal you
won't close, or under `tmux`/`screen`: it sleeps through usage limits and carries on. Ctrl-C is
safe, because finished chapters are saved, and the same command continues where it stopped.

```bash
lotmtl extract --range p1             # p1 = Part 1; "1-213" works too
lotmtl decide
lotmtl summarize --range p1
lotmtl translate --range p1
lotmtl check --range p1
```

With the API backend, add `--batch` to `extract`, `summarize` and `translate` for half price, and
run `lotmtl batch collect` once each batch has ended (usually within an hour).

Selections: `1-50` means running chapter numbers across the book (the book's own 第N章 numbering
restarts in every part, and may count 章, 回, 节, 话 or plain numbers), `p3` means a whole part, and `s1440-s1447` means document positions
(handy for the side stories). `lotmtl chapters` lists everything.

## Settings

`project.toml` (written by `init`) sets the model and effort for each stage. Everything defaults to
**Claude Opus 5.5**. Claude Opus 5.6 (`claude-opus-5-6`) costs the same and needs Claude Code 2.1.354
or later. If you're thinking of switching the translator model, try a few chapters on
each and compare first.

`[run] backend` chooses how requests reach Claude:

| backend | how | needs | limits and cost |
|---|---|---|---|
| `claude-code` (default) | `claude -p` on your computer | Claude Code, signed in with your Claude plan | your plan's usage limits; no per-token bill; no batches |
| `api` | the Claude API | `ant auth login` or `ANTHROPIC_API_KEY` | billed per token; `--batch` for half price |

The whole book is roughly 26M tokens in and 6M out across extraction, recaps and translation.
On a plan, that's many usage windows, so expect days rather than hours; `lotmtl status` shows
usage per chapter once a few have run. On the API, at list prices with batching, it costs
roughly $63 to translate on Opus 5.5 or 5.6, or $32 on Sonnet 5.5, plus about $35 for extraction and
recaps.

Each `claude -p` call runs with the stage's own system prompt, no tools, `--safe-mode` (so your
CLAUDE.md files, plugins, hooks and MCP servers stay out of the prompt), in an empty scratch
folder, without saving a session. If `claude auth status` shows an API key rather than your Claude
account, `doctor` warns you, because those calls would bill to the API. A large scripted run is
the kind of use a plan's terms speak to; check yours before translating the whole book.

`[run] style` is how free the English is: "freer" (the default) puts natural English first, "closer" stays
near the Chinese's images and phrasing. It applies to chapters translated from then on.

Other `[run]` settings: `concurrency` (chapters at a time; default 1, since more just spends the
plan's allowance faster), `wait_on_limit`, `call_timeout`, how many earlier chapters' recaps go
with each chapter, repair rounds, `polish` and `review`, and, for the API, the refusal fallback (a declined request is
retried on a fallback model in the same call).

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
automatic check doesn't demand the rendering. The model sets it when it decides a term.

## Layout

```
lotmtl/
  epub_in.py    read the EPUB; find how it numbers chapters; tell chapters, prologues, side stories and notes apart
  mend.py       repair a damaged source: lost characters, garbled lines
  clean.py      take out adverts, leftover HTML and vote requests
  store.py      SQLite: chapters, glossary, stage outputs with their keys, batches, usage
  glossary.py   leftmost-longest matcher, word boundaries, prompt blocks, consistency checks
  echoes.py     long sentences that come back in a later chapter
  cast.py       the character sheet, from the recaps' notes on people
  taste.py      the taste test: blind pairs of passages, and what a reader's picks tell the translator
  prompts.py    the system prompts (static per stage, so they cache), and their form for other books
  stages.py     extract / summarize / translate: prepare → finish (check, repair, polish, review) → save;
                what a glossary change calls for
  decide.py     glossary decisions in ordered batches, and the audit
  validate.py   numbered-paragraph parsing and checks
  runner.py     direct runs (paced through plan usage limits) and Message Batches (API)
  llm.py        Claude Code backend (plan), Claude API backend, and a test fake
  estimate.py   cost estimates, calibrated by real usage once available
  export.py     EPUB 3 writer, optionally bilingual
  cli.py        the `lotmtl` command
tests/          synthetic EPUB, a scripted model and a fake `claude` command; no network
```
