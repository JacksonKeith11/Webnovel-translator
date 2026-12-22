"""Running a stage over chapters: directly, or (API backend only) as a Message Batch.

Direct runs are the only kind on a Claude plan; they pace themselves through the
plan's usage limits. On the API, batches cost half as much and suit whole parts
of the book; they usually finish within an hour (at most a day), after which
`collect` checks every reply the same way a direct run would.
"""
from __future__ import annotations

import json
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field

from .epub_in import Chapter
from .llm import Backend, BackendSetupError, ModelError, RetryLater, UsageLimitError
from .stages import Stage, label, make_stage
from .store import Store


@dataclass
class RunStats:
    done: int = 0
    failed: list[str] = field(default_factory=list)
    warnings: int = 0
    stale: int = 0
    waits: int = 0           # times the run slept through a usage limit
    stopped: str = ""        # why the run stopped early, if it did
    later: RetryLater | None = None  # the usage limit or lost connection that stopped it, if one did
    later_seq: int | None = None     # the chapter that met it


DEFAULT_LIMIT_WAIT = 30 * 60  # when a limit message doesn't say when it resets
UNREACHABLE_WAIT = 5 * 60     # between tries when Claude can't be reached


def _record(stage: Stage, job, out, batch_first: bool) -> None:
    stage.save(job, out)
    for i, u in enumerate(out.usage):
        # In a batch run the first request was batched (half price); repairs weren't.
        stage.store.log_usage(stage.name, out.model, u, batch=batch_first and i == 0)


def run_direct(stage: Stage, chapters: list[Chapter], backend: Backend,
               concurrency: int = 1, log=print, wait_on_limit: bool = True,
               sleep=time.sleep, now=time.time, should_stop=None) -> RunStats:
    """Run a stage over chapters, `concurrency` at a time.

    On a Claude plan the run will meet usage limits. When one is hit, nothing is
    marked failed: the chapter goes back in the queue, the chapters already in
    flight finish, and then the run either sleeps until the limit resets and
    carries on (`wait_on_limit`), or stops with the rest still pending, ready for
    the same command to pick up later. A setup problem (not signed in, unknown
    model) stops the run at once rather than failing every chapter.

    `should_stop`, if given, is asked before each chapter starts; once it returns
    true, no new chapter starts, the ones in flight finish, and the run returns
    with the rest pending (a pause from outside, such as a web page)."""
    stats = RunStats()
    chs = {c.seq: c for c in chapters}
    jobs: dict = {}   # prepared as each chapter starts, so it sees the chapters just finished
    queue = deque(chs)
    inflight: dict = {}
    limit: RetryLater | None = None

    def work(job):
        reply = backend.complete(job.request)
        return stage.finish(job, reply, backend)

    try:
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            while queue or inflight:
                if queue and not stats.stopped and should_stop and should_stop():
                    stats.stopped = f"stopped; {len(queue)} chapter(s) left pending"
                if stats.stopped and not inflight:
                    log(f"  {stats.stopped}")
                    break
                while queue and not limit and not stats.stopped and len(inflight) < max(1, concurrency):
                    seq = queue.popleft()
                    jobs[seq] = stage.start(chs[seq])
                    inflight[pool.submit(work, jobs[seq])] = seq
                if inflight:
                    done, _ = wait(inflight, return_when=FIRST_COMPLETED)
                    for f in done:
                        seq = inflight.pop(f)
                        ch = chs[seq]
                        try:
                            out = f.result()
                        except RetryLater as e:
                            queue.appendleft(seq)
                            stats.later_seq = seq
                            if limit is None or (e.reset_at or 0) > (limit.reset_at or 0):
                                limit = e
                            continue
                        except BackendSetupError:
                            queue.clear()
                            raise
                        except ModelError as e:
                            stats.failed.append(f"{label(ch)}: {e}")
                            log(f"  FAILED {label(ch)}: {e}")
                            continue
                        except (ValueError, LookupError, TypeError, AttributeError) as e:
                            # A reply in a shape nothing foresaw costs its chapter, not the run.
                            stats.failed.append(f"{label(ch)}: the reply couldn't be read ({type(e).__name__}: {e})")
                            log(f"  FAILED {stats.failed[-1]}")
                            continue
                        _record(stage, jobs[seq], out, batch_first=False)
                        stats.done += 1
                        stats.warnings += len(out.warnings)
                        note = f" ({len(out.warnings)} warning(s))" if out.warnings else ""
                        log(f"  {stage.name} {label(ch)} done{note}")
                if limit and not inflight:
                    met = "usage limit reached" if isinstance(limit, UsageLimitError) else "Claude can't be reached"
                    if not wait_on_limit:
                        stats.stopped = f"{met}; {len(queue)} chapter(s) left pending ({limit})"
                        stats.later = limit
                        log(f"  {stats.stopped}")
                        break
                    until = limit.reset_at or now() + (DEFAULT_LIMIT_WAIT if isinstance(limit, UsageLimitError)
                                                       else UNREACHABLE_WAIT)
                    pause = max(60.0, until - now() + 60)
                    log(f"  {met}; waiting {pause / 60:.0f} min "
                        f"(until about {time.strftime('%H:%M', time.localtime(now() + pause))}), "
                        f"{len(queue)} chapter(s) to go")
                    sleep(pause)
                    stats.waits += 1
                    limit = None
    finally:
        stage.after_run()
    return stats


def submit_batch(stage: Stage, chapters: list[Chapter], backend: Backend) -> str:
    items, mapping = [], {}
    for c in chapters:
        job = stage.prepare(c)
        cid = f"{stage.name}-{c.seq}"
        items.append((cid, job.request))
        mapping[cid] = {"seq": c.seq, "key": job.key}
    batch_id = backend.submit_batch(items)
    stage.store.add_batch(batch_id, stage.name, mapping)
    return batch_id


def collect(store: Store, backend: Backend, cfg, batch_id: str | None = None,
            log=print) -> dict[str, RunStats]:
    """Collect every finished, uncollected batch (or just `batch_id`)."""
    results: dict[str, RunStats] = {}
    rows = [r for r in store.batches("submitted") if batch_id in (None, r["id"])]
    if not rows:
        log("no batches waiting to be collected")
    for row in rows:
        state, counts = backend.batch_state(row["id"])
        if state != "ended":
            log(f"{row['id']} ({row['stage']}): {state} {counts}")
            continue
        stage = make_stage(row["stage"], cfg, store)
        items = json.loads(row["items"])
        stats = RunStats()
        for cid, reply in backend.batch_results(row["id"]):
            item = items.get(cid)
            if item is None:
                continue
            ch = store.chapter(item["seq"])
            if isinstance(reply, Exception):
                stats.failed.append(f"{label(ch)}: {reply}")
                continue
            job = stage.prepare(ch)
            if job.key != item["key"]:
                # The source or the glossary changed after submission; this reply
                # answers an old question. The chapter stays pending.
                stats.stale += 1
                continue
            try:
                out = stage.finish(job, reply, backend)
            except ModelError as e:
                stats.failed.append(f"{label(ch)}: {e}")
                continue
            _record(stage, job, out, batch_first=True)
            stats.done += 1
            stats.warnings += len(out.warnings)
        stage.after_run()
        store.mark_batch(row["id"], "collected")
        log(f"{row['id']} ({row['stage']}): {stats.done} saved, {len(stats.failed)} failed, "
            f"{stats.stale} stale, {stats.warnings} warning(s)")
        for f in stats.failed:
            log(f"  FAILED {f}")
        results[row["id"]] = stats
    return results
