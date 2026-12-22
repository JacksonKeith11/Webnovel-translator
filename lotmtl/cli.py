"""Command line: `lotmtl <command>`. Run `lotmtl -h` for the list."""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys

from . import config as config_mod
from .clean import clean
from .config import Config
from .decide import audit, decide
from .epub_in import classify, numbering_problems, read_epub
from .estimate import PRICES, estimate
from .export import write_epub
from .glossary import active_matcher, consistency_problems
from .llm import BackendSetupError, ModelError, Request, UsageLimitError
from .mend import mend
from .runner import collect, run_direct, submit_batch
from .stages import describe, label, make_stage
from .store import TERM_ACTIVE, Store, Term
from .validate import check_translation, length_outliers

SEED = os.path.join(os.path.dirname(__file__), "seeds", "lotm-seed.tsv")


def _backend(cfg: Config):
    if cfg.backend == "claude-code":
        from .llm import ClaudeCodeBackend
        return ClaudeCodeBackend(cfg.claude_bin, timeout=cfg.call_timeout)
    from .llm import ClaudeBackend
    return ClaudeBackend(refusal_fallback=cfg.refusal_fallback)


def _on_plan(cfg: Config) -> bool:
    return cfg.backend == "claude-code"


def _open(args) -> tuple[Config, Store]:
    cfg = config_mod.load(args.config)
    os.makedirs(os.path.dirname(cfg.db_path) or ".", exist_ok=True)
    return cfg, Store(cfg.db_path)


def select(store: Store, spec: str | None, include_extras: bool = True) -> list[int]:
    """Parse a selection: chapter numbers ("1-50,60"), document positions ("s1440-s1447"),
    a part ("p2"), or everything (None). Side stories are included with everything."""
    kinds = ("chapter", "extra") if include_extras else ("chapter",)
    chs = store.chapters(kinds=kinds)
    if not spec:
        return [c.seq for c in chs]
    out: list[int] = []
    for piece in spec.split(","):
        piece = piece.strip()
        if piece.startswith("p"):
            part = int(piece[1:])
            out += [c.seq for c in chs if c.part == part]
            continue
        use_seq = piece.startswith("s")
        a, _, b = piece.lstrip("s").partition("-")
        lo, hi = int(a), int(b or a)
        for c in store.chapters(kinds=("chapter", "extra")):
            v = c.seq if use_seq else c.gnum
            if v is not None and lo <= v <= hi:
                out.append(c.seq)
    return sorted(set(out))


# ------------------------------------------------------------------- commands


def cmd_init(args):
    if os.path.exists(args.config):
        print(f"{args.config} already exists; leaving it alone")
    else:
        with open(args.config, "w", encoding="utf-8") as f:
            f.write(config_mod.example_text())
        print(f"wrote {args.config}")
    cfg, store = _open(args)
    if not args.no_seed and os.path.exists(SEED):
        n = load_tsv(store, SEED, default_status="seed")
        print(f"loaded {n} seed glossary entries (status 'seed'; change any with `terms set`)")


def cmd_ingest(args):
    cfg, store = _open(args)
    chapters = classify(read_epub(args.epub))
    if store.chapters(kinds=("chapter", "extra", "note")) and not args.replace:
        sys.exit("the store already has chapters; pass --replace to load this EPUB over them")
    fixed = mend(chapters)
    debris = clean(chapters)
    store.replace_chapters(chapters)
    kinds = {k: sum(1 for c in chapters if c.kind == k) for k in ("chapter", "extra", "note")}
    chars = sum(len(c.text) for c in chapters if c.kind != "note")
    print(f"{kinds['chapter']} chapters, {kinds['extra']} side stories, {kinds['note']} author notes "
          f"(skipped); {chars:,} characters to translate")
    print(f"{sum(len(c.stripped) for c in chapters)} author postscript paragraph(s) removed "
          f"from {sum(1 for c in chapters if c.stripped)} chapter(s)")
    if debris:
        print(f"adverts and other reader-site debris: {len(debris.dropped)} paragraph(s) taken out, "
              f"{len(debris.trimmed)} trimmed")
    if fixed.lost or fixed.garbled:
        print(f"the file is damaged: {fixed.lost} lost character(s) marked □, and "
              f"{len(fixed.garbled)} garbled paragraph(s) partly recovered; a cleaner EPUB would "
              "translate better")
    for p in numbering_problems(chapters):
        print(f"  note: {p}")


def cmd_chapters(args):
    cfg, store = _open(args)
    kinds = ("chapter", "extra", "note") if args.notes else ("chapter", "extra")
    done = {s: store.outputs(s) for s in ("extract", "summarize", "translate")}
    wanted = set(select(store, args.range)) if args.range else None
    for c in store.chapters(kinds=kinds):
        if wanted is not None and c.seq not in wanted:
            continue
        marks = "".join(k[0].upper() if c.seq in done[k] else "." for k in done)
        print(f"s{c.seq:<5} {label(c):<28} part {c.part}  {marks}  {c.title}")


def cmd_stage(args):
    cfg, store = _open(args)
    stage = make_stage(args.stage, cfg, store)
    chosen = store.chapters(select(store, args.range))
    if args.force:
        stage.whole = True
    elif not args.dry_run and (n := stage.settle(chosen)):
        print(f"{n} chapter(s) already follow the glossary as it is now")
    todo = stage.pending(chosen, force=args.force)
    if not todo:
        print(f"nothing pending for {args.stage}")
        return
    if args.stage == "translate":
        no_glossary = not store.terms(TERM_ACTIVE)
        if no_glossary:
            print("warning: the glossary is empty, so names won't be held consistent")
    print(f"{len(todo)} chapter(s) pending for {args.stage} with {stage.model}")
    if args.dry_run:
        job = stage.prepare(todo[0])
        print("--- system ---\n" + job.request.system + "\n--- user ---\n" + job.request.user)
        return
    if args.batch and _on_plan(cfg):
        sys.exit("--batch needs the API backend (Message Batches aren't part of a Claude plan); "
                 "run without --batch, or set backend = \"api\" in project.toml")
    backend = _backend(cfg)
    if args.batch:
        bid = submit_batch(stage, todo, backend)
        print(f"submitted batch {bid}; run `lotmtl batch collect` when it has ended")
        return
    wait_on_limit = cfg.wait_on_limit and not args.no_wait
    try:
        if about := describe(cfg, store, backend):
            print(f"the book, for the prompts: {about}")
        stats = run_direct(stage, todo, backend, args.concurrency or cfg.concurrency,
                           wait_on_limit=wait_on_limit)
    except (BackendSetupError, ModelError) as e:
        sys.exit(f"stopped: {e}")
    except KeyboardInterrupt:
        sys.exit("\ninterrupted; finished chapters are saved, run the same command to continue")
    print(f"{stats.done} done, {len(stats.failed)} failed, {stats.warnings} warning(s)"
          + (f", waited out {stats.waits} usage limit(s)" if stats.waits else ""))
    if stats.stopped:
        print(f"stopped early: {stats.stopped}. Run the same command later to continue.")


def cmd_decide(args):
    cfg, store = _open(args)
    pending = [t for t in store.terms(["candidate"]) if t.freq >= args.min_freq]
    print(f"{len(pending)} candidate(s) with at least {args.min_freq} occurrence(s)")
    if args.dry_run:
        return
    try:
        backend = _backend(cfg)
        describe(cfg, store, backend)
        stats = decide(cfg, store, backend, limit=args.limit, min_freq=args.min_freq)
        looked = audit(cfg, store, backend)
    except UsageLimitError as e:
        sys.exit(f"usage limit reached ({e}); decisions so far are saved. "
                 "Run `lotmtl decide` again after the reset to continue.")
    except (BackendSetupError, ModelError) as e:
        sys.exit(f"stopped: {e}; decisions so far are saved")
    print(f"{stats.decided} decided, {stats.rejected} rejected as not terms, "
          f"{stats.composed} full name(s) composed from their parts")
    for line in looked.renamed:
        print(f"  {line}")
    if looked.contextual:
        print(f"also ordinary words: {'、'.join(looked.contextual)}")
    probs = consistency_problems(store.terms())
    if probs:
        print(f"{len(probs)} consistency note(s); see `lotmtl terms check`")


def cmd_terms(args):
    cfg, store = _open(args)
    if args.action == "list":
        terms = store.terms([args.status] if args.status else None)
        for t in terms:
            if args.review and t.review < args.review:
                continue
            if args.grep and args.grep not in t.zh and args.grep.lower() not in (t.en or "").lower():
                continue
            print(f"{t.zh}\t{t.en or '-'}\t{t.status}\t{t.category}\tfreq {t.freq}"
                  + (f"\treview {t.review}" if t.review else "") + (f"\t{t.note}" if t.note else ""))
    elif args.action == "set":
        t = store.term(args.zh) or Term(zh=args.zh, en=None)
        if t.en and t.en != args.en and t.en not in (t.avoid or []):
            t.avoid = (t.avoid or []) + [t.en]   # catch the old rendering in checks
        t.en, t.status = args.en, "confirmed"
        if args.note is not None:
            t.note = args.note
        if args.category:
            t.category = args.category
        store.upsert_term(t)
        print(f"{t.zh} = {t.en} (confirmed)")
    elif args.action == "reject":
        t = store.term(args.zh) or Term(zh=args.zh, en=None)
        t.status, t.en = "rejected", None
        store.upsert_term(t)
        print(f"{t.zh} rejected")
    elif args.action == "export":
        n = dump_tsv(store, args.file)
        print(f"wrote {n} term(s) to {args.file}; edit it, then `lotmtl terms import {args.file}`")
    elif args.action == "import":
        print(f"updated {load_tsv(store, args.file)} term(s)")
    elif args.action == "check":
        probs = consistency_problems(store.terms())
        print("\n".join(probs) if probs else "no problems found")
    elif args.action == "recount":
        from .stages import recount_terms
        recount_terms(store)
        print("recounted")


TSV_FIELDS = ["zh", "en", "status", "category", "review", "freq", "note", "avoid",
              "alternatives", "gloss", "accept"]


def dump_tsv(store: Store, path: str) -> int:
    terms = store.terms()
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(TSV_FIELDS)
        for t in terms:
            w.writerow([t.zh, t.en or "", t.status, t.category, t.review, t.freq, t.note,
                        " | ".join(t.avoid or []), " | ".join(t.alternatives or []), t.gloss,
                        " | ".join(t.accept or [])])
    return len(terms)


def load_tsv(store: Store, path: str, default_status: str = "confirmed", keep=()) -> int:
    """Load a glossary TSV. A row whose rendering changed is confirmed, and its old
    rendering is added to the avoid list so the check catches leftovers. Terms whose status
    is in `keep` are left as they are (a newer starter list never overrides a person)."""
    n = 0
    with open(path, encoding="utf-8", newline="") as f:
        rows = csv.DictReader((line for line in f if not line.startswith("#")), delimiter="\t")
        for r in rows:
            zh = (r.get("zh") or "").strip()
            if not zh:
                continue
            en = (r.get("en") or "").strip() or None
            t = store.term(zh) or Term(zh=zh, en=None, status="candidate")
            if t.status in keep:
                continue
            status = (r.get("status") or "").strip() or default_status
            accept = None if r.get("accept") is None else \
                [a.strip() for a in r["accept"].split("|") if a.strip()]
            changed = en != t.en or status != t.status or (r.get("note") or "").strip() != t.note \
                or (accept is not None and accept != (t.accept or [])) \
                or (r.get("category") or "").strip() not in ("", t.category)
            if not changed:
                continue
            if t.en and en and en != t.en and t.en not in (t.avoid or []):
                t.avoid = (t.avoid or []) + [t.en]
            if en != t.en and status == t.status and t.status != "seed":
                status = "confirmed"
            t.en, t.status = en, status
            t.note = (r.get("note") or "").strip()
            t.category = (r.get("category") or "").strip() or t.category
            extra_avoid = [a.strip() for a in (r.get("avoid") or "").split("|") if a.strip()]
            t.avoid = sorted(set((t.avoid or []) + extra_avoid))
            if accept is not None:
                t.accept = accept
            store.upsert_term(t)
            n += 1
    return n


def cmd_batch(args):
    cfg, store = _open(args)
    if args.action == "list":
        for b in store.batches():
            print(f"{b['id']}\t{b['stage']}\t{b['status']}\t{b['created_at']}\t"
                  f"{len(json.loads(b['items']))} item(s)")
        return
    if _on_plan(cfg):
        sys.exit("Message Batches need the API backend; this project uses Claude Code on your plan")
    backend = _backend(cfg)
    if args.action == "status":
        for b in store.batches("submitted"):
            state, counts = backend.batch_state(b["id"])
            print(f"{b['id']} ({b['stage']}): {state} {counts}")
    elif args.action == "collect":
        collect(store, backend, cfg, args.id)


def cmd_check(args):
    """Recheck saved translations against the current glossary, and list chapters
    whose translation is out of date because the glossary changed."""
    cfg, store = _open(args)
    stage = make_stage("translate", cfg, store)
    matcher = active_matcher(store.terms(), store.binding)
    rows = store.outputs("translate")
    stale = clean = 0
    for c in store.chapters(select(store, args.range)):
        row = rows.get(c.seq)
        if row is None:
            continue
        src = [c.title] + c.paras
        paras = json.loads(row["data"])["paras"]
        out = {n: p for n, p in enumerate(paras)}
        chk = check_translation(src, out, matcher)
        short = length_outliers(src, out)
        is_stale = row["key"] != stage.key(c)
        stale += is_stale
        if chk.ok and not short and not is_stale:
            clean += 1
            continue
        print(f"{label(c)}" + ("  [out of date: glossary or settings changed]" if is_stale else ""))
        for i in chk.issues:
            print(f"    {i}")
        for n in short:
            print(f"    [{n}] short: {len(out[n])} English chars for {len(src[n])} Chinese")
    print(f"{clean} clean; {stale} out of date (re-run `translate` to redo just those)")
    from .stages import recheck_warnings
    n = recheck_warnings(store)
    if n:
        print(f"updated the saved warnings of {n} chapter(s) to match")


def cmd_show(args):
    cfg, store = _open(args)
    seqs = select(store, args.chapter, include_extras=True)
    if not seqs:
        sys.exit("no such chapter")
    c = store.chapter(seqs[0])
    data = store.output_data("translate", c.seq)
    if not data:
        sys.exit(f"{label(c)} is not translated yet")
    src = [c.title] + c.paras
    for n, en in enumerate(data["paras"]):
        if args.zh:
            print(src[n])
        print(en if n else f"{label(c)}: {en}")
        print()
    for w in data.get("warnings", []):
        print(f"warning: {w}", file=sys.stderr)


def cmd_estimate(args):
    cfg, store = _open(args)
    seqs = select(store, args.range)
    stages = [args.stage] if args.stage else ["extract", "summarize", "translate"]
    if _on_plan(cfg):
        estimate_plan(store, cfg, seqs, stages)
        return
    total_d = total_b = 0.0
    for s in stages:
        e = estimate(store, s, cfg.model(s), cfg.effort.get(s), seqs)
        total_d += e.direct
        total_b += e.batch
        src = "measured" if e.measured else "guessed"
        print(f"{s:<10} {e.model:<18} {e.chapters:>5} ch  ~{e.input_tokens / 1e6:.1f}M in "
              f"~{e.output_tokens / 1e6:.1f}M out ({src})  ${e.direct:,.2f} direct, "
              f"${e.batch:,.2f} batched")
    print(f"{'total':<10} {'':<18} {'':>5}     ${total_d:,.2f} direct, ${total_b:,.2f} batched"
          "  (glossary decisions extra: usually a few dollars)")
    if args.stage in (None, "translate"):
        print("translate with other models, batched:")
        for m in ("claude-opus-5-6", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"):
            if m in PRICES:
                e = estimate(store, "translate", m, cfg.effort.get("translate"), seqs)
                print(f"  {m:<18} ${e.batch:,.2f}")


def estimate_plan(store: Store, cfg: Config, seqs: list[int], stages: list[str]) -> None:
    """On a plan there's no bill; what matters is how much usage a run takes."""
    total_in = total_out = 0
    for s in stages:
        e = estimate(store, s, cfg.model(s), cfg.effort.get(s), seqs)
        total_in += e.input_tokens
        total_out += e.output_tokens
        src = "measured" if e.measured else "guessed"
        print(f"{s:<10} {e.model:<18} {e.chapters:>5} ch  ~{e.input_tokens / 1e6:.1f}M tokens in, "
              f"~{e.output_tokens / 1e6:.1f}M out ({src})")
    print(f"total: ~{total_in / 1e6:.1f}M in, ~{total_out / 1e6:.1f}M out, against your Claude "
          "plan's usage limits (no per-token bill).")
    print("How long that takes depends on your plan. Run a few chapters, then check "
          "`lotmtl status` for usage per chapter; with wait_on_limit on, a long run sleeps "
          "through each limit and carries on.")


def cmd_doctor(args):
    """Check that Claude Code is installed and signed in, with one tiny request."""
    cfg, store = _open(args)
    print(f"backend: {cfg.backend}")
    if not _on_plan(cfg):
        print("API backend: credentials come from `ant auth login` or ANTHROPIC_API_KEY")
        return
    import shutil
    import subprocess
    path = shutil.which(cfg.claude_bin)
    if not path:
        sys.exit(f"`{cfg.claude_bin}` is not on PATH. Install Claude Code, run `claude` once to "
                 "sign in with your Claude plan, or set claude_bin in project.toml.")
    ver = subprocess.run([path, "--version"], capture_output=True, text=True).stdout.strip()
    print(f"claude: {path} ({ver})")
    auth = subprocess.run([path, "auth", "status"], capture_output=True, text=True)
    try:
        info = json.loads(auth.stdout)
    except json.JSONDecodeError:
        info = {}
    if info and not info.get("loggedIn"):
        sys.exit("Claude Code is not signed in: run `claude` once and sign in with your Claude plan")
    method = info.get("authMethod", "unknown")
    print(f"sign-in: {method}")
    if "api" in method.lower() and "key" in method.lower():
        print("  note: Claude Code is using an API key, so these calls bill to the API, not your "
              "plan. Run `claude auth login` and choose your Claude account to use the plan.")
    model = cfg.model("translate")
    print(f"sending a one-line test request with {model}...")
    try:
        r = _backend(cfg).complete(Request(model, "Answer with one word.", "Say OK.",
                                           effort="low"))
    except ModelError as e:
        sys.exit(f"test request failed: {e}")
    print(f"reply: {r.text.strip()[:40]!r} (model {r.model}); ready to translate on your plan")


def cmd_export(args):
    cfg, store = _open(args)
    n, skipped = write_epub(store, args.out, select(store, args.range), title=cfg.title,
                            author=cfg.author, bilingual=args.bilingual,
                            with_glossary=not args.no_glossary)
    print(f"wrote {n} chapter(s) to {args.out}"
          + (f"; {len(skipped)} untranslated chapter(s) left out" if skipped else ""))


def cmd_status(args):
    cfg, store = _open(args)
    chs = store.chapters()
    print(f"{len(chs)} chapters and side stories in the store")
    for s in ("extract", "summarize", "translate"):
        stage = make_stage(s, cfg, store)
        pend = len(stage.pending(chs))
        print(f"  {s:<10} {len(chs) - pend:>5} done, {pend:>5} pending  ({stage.model})")
    counts = {st: len(store.terms([st])) for st in
              ("candidate", "decided", "confirmed", "seed", "rejected")}
    print("glossary: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    rows = store.q("SELECT model, batch, SUM(input) i, SUM(output) o, SUM(cache_read) cr,"
                   " SUM(cache_write) cw FROM usage_log GROUP BY model, batch")
    spent = 0.0
    for r in rows:
        pin, pout, pcr = PRICES.get(r["model"], PRICES["claude-opus-5-5"])
        cost = (r["i"] * pin + r["o"] * pout + r["cr"] * pcr + r["cw"] * pin * 1.25) / 1e6
        spent += cost * (0.5 if r["batch"] else 1)
    if rows:
        if _on_plan(cfg):
            n = store.q("SELECT COUNT(*) n FROM outputs WHERE stage='translate'")[0]["n"]
            tr = store.q("SELECT SUM(input+cache_read+cache_write) i, SUM(output) o FROM usage_log"
                         " WHERE stage='translate'")[0]
            print(f"used so far: about ${spent:,.2f} at API list prices, from your plan's usage"
                  " instead (no bill)")
            if n and tr["i"]:
                print(f"translation averages ~{tr['i'] / n / 1000:.0f}k tokens in and "
                      f"~{tr['o'] / n / 1000:.0f}k out per chapter")
        else:
            print(f"spent so far: about ${spent:,.2f} (list prices)")


# ---------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lotmtl", description=__doc__)
    p.add_argument("--config", default="project.toml", help="settings file (default project.toml)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="write project.toml and load the seed glossary")
    s.add_argument("--no-seed", action="store_true")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("ingest", help="load the Chinese EPUB")
    s.add_argument("epub")
    s.add_argument("--replace", action="store_true")
    s.set_defaults(func=cmd_ingest)

    s = sub.add_parser("chapters", help="list chapters (E/S/T = extracted/summarized/translated)")
    s.add_argument("--range")
    s.add_argument("--notes", action="store_true", help="include author notes")
    s.set_defaults(func=cmd_chapters)

    for name, helptext in (("extract", "find glossary candidates in chapters"),
                           ("summarize", "write the recaps used as context"),
                           ("translate", "translate chapters")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("--range", help='chapters: "1-50", "p2" (a part), "s1440-s1447"')
        s.add_argument("--batch", action="store_true",
                       help="API backend only: send as a Message Batch (half price)")
        s.add_argument("--force", action="store_true", help="redo chapters that are up to date")
        s.add_argument("--dry-run", action="store_true", help="print the first prompt and stop")
        s.add_argument("--concurrency", type=int)
        s.add_argument("--no-wait", action="store_true",
                       help="on a plan usage limit, stop instead of waiting for the reset")
        s.set_defaults(func=cmd_stage, stage=name)

    s = sub.add_parser("decide", help="choose English renderings for candidate terms")
    s.add_argument("--min-freq", type=int, default=2)
    s.add_argument("--limit", type=int)
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_decide)

    s = sub.add_parser("terms", help="look at and edit the glossary")
    tsub = s.add_subparsers(dest="action", required=True)
    t = tsub.add_parser("list")
    t.add_argument("--status")
    t.add_argument("--review", type=int, help="only terms with at least this review priority")
    t.add_argument("--grep")
    t = tsub.add_parser("set")
    t.add_argument("zh")
    t.add_argument("en")
    t.add_argument("--note")
    t.add_argument("--category")
    t = tsub.add_parser("reject")
    t.add_argument("zh")
    t = tsub.add_parser("export")
    t.add_argument("file")
    t = tsub.add_parser("import")
    t.add_argument("file")
    tsub.add_parser("check")
    tsub.add_parser("recount")
    s.set_defaults(func=cmd_terms)

    s = sub.add_parser("batch", help="API backend: list, check or collect Message Batches")
    s.add_argument("action", choices=["list", "status", "collect"])
    s.add_argument("id", nargs="?")
    s.set_defaults(func=cmd_batch)

    s = sub.add_parser("check", help="recheck translations against the current glossary")
    s.add_argument("--range")
    s.set_defaults(func=cmd_check)

    s = sub.add_parser("show", help="print a translated chapter")
    s.add_argument("chapter", help='chapter number, or "s1440" for a document position')
    s.add_argument("--zh", action="store_true", help="interleave the Chinese")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("estimate", help="rough usage (plan) or cost (API) of the stages")
    s.add_argument("--range")
    s.add_argument("--stage", choices=["extract", "summarize", "translate"])
    s.set_defaults(func=cmd_estimate)

    s = sub.add_parser("export", help="write an EPUB of the translated chapters")
    s.add_argument("out")
    s.add_argument("--range")
    s.add_argument("--bilingual", action="store_true", help="Chinese and English paragraph by paragraph")
    s.add_argument("--no-glossary", action="store_true")
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("doctor", help="check Claude Code is installed and signed in")
    s.set_defaults(func=cmd_doctor)

    s = sub.add_parser("status", help="progress and usage")
    s.set_defaults(func=cmd_status)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
