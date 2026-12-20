"""Running a stage over chapters: directly (parallel requests) or as a Message Batch.

Direct runs suit a handful of chapters and trying settings out. Batches cost half
as much and suit whole parts of the book; they usually finish within an hour
(at most a day), after which `collect` checks every reply the same way a direct
run would, sending any repairs directly.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field

from .epub_in import Chapter
from .llm import Backend, ModelError
from .stages import Stage, label, make_stage
from .store import Store


@dataclass
class RunStats:
    done: int = 0
    failed: list[str] = field(default_factory=list)
    warnings: int = 0
    stale: int = 0


def _record(stage: Stage, job, out, batch_first: bool) -> None:
    stage.save(job, out)
    for i, u in enumerate(out.usage):
        # In a batch run the first request was batched (half price); repairs weren't.
        stage.store.log_usage(stage.name, out.model, u, batch=batch_first and i == 0)


def run_direct(stage: Stage, chapters: list[Chapter], backend: Backend,
               concurrency: int = 4, log=print) -> RunStats:
    stats = RunStats()
    jobs = {c.seq: (c, stage.prepare(c)) for c in chapters}

    def work(job):
        reply = backend.complete(job.request)
        return stage.finish(job, reply, backend)

    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futs = {pool.submit(work, job): seq for seq, (_, job) in jobs.items()}
        for f in as_completed(futs):
            ch, job = jobs[futs[f]]
            try:
                out = f.result()
            except ModelError as e:
                stats.failed.append(f"{label(ch)}: {e}")
                log(f"  FAILED {label(ch)}: {e}")
                continue
            _record(stage, job, out, batch_first=False)
            stats.done += 1
            stats.warnings += len(out.warnings)
            note = f" ({len(out.warnings)} warning(s))" if out.warnings else ""
            log(f"  {stage.name} {label(ch)} done{note}")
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
