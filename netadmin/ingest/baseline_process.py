"""The baseline pass's worker process.

:func:`netadmin.ingest.factory._baseline_pass_off_loop` runs these steps, in this
order, in one spawned worker process. They are plain module-level functions so
the process pool can send them by name. The worker keeps its one store
connection in a module global between steps, because a step's return value has
to be picklable and a connection is not.

Why a process and not a thread: the fold is pure-Python number work (sorting up
to ``quantile_max_samples`` values per touched bucket, percentiles, the EWMA),
which holds the interpreter's GIL. In a worker thread it still slowed every
request on the event loop: ``/api/health`` went from 0.14 s to 1.1-1.4 s during
each pass on a 44M-row store. A process has its own GIL.
"""

from __future__ import annotations

import os
from typing import Any, Optional

from netadmin.store.repository import Repository

_repo: Optional[Repository] = None


def open_store(store_file: str, site_id: str) -> int:
    """Open this worker's connection to the store. Returns the worker's pid."""
    global _repo
    close_store()  # a worker is reused only within one pass; never leak a prior one
    _repo = Repository.open(store_file, site_id=site_id, migrate=False)
    return os.getpid()


def pin_snapshot() -> None:
    """Start a read transaction and fix its snapshot with a first read.

    The caller blocks the event loop while this runs; see the factory's step 2
    for why the snapshot must be taken at that moment.
    """
    conn = _require().connection
    conn.execute("BEGIN")
    conn.execute("SELECT 1 FROM poll_runs LIMIT 1").fetchall()


def plan_and_write(ts: int, config: dict[str, Any]) -> int:
    """Read and fold inside the pinned snapshot, end it, then write the rows.

    The snapshot is ended before writing because a write cannot upgrade a stale
    read transaction. Returns the number of series updated.
    """
    from netadmin.detect.baseline import Baselines

    repo = _require()
    updated, rows = Baselines(repo, **config).plan_update(ts)
    repo.connection.execute("COMMIT")
    if rows:
        repo.upsert_baselines(rows)
    return updated


def close_store() -> None:
    """Close this worker's connection (a no-op when none is open).

    Closing mid-transaction rolls it back. Always queued last by the factory, so
    it runs even when the pass was cancelled or a step failed.
    """
    global _repo
    if _repo is not None:
        repo, _repo = _repo, None
        repo.close()


def _require() -> Repository:
    if _repo is None:
        raise RuntimeError("the baseline worker has no open store (open_store did not run)")
    return _repo
