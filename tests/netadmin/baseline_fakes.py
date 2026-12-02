"""Stand-ins for the baseline worker's plan step, for tests.

The baseline pass runs in its own spawned process (see
``netadmin.ingest.factory._baseline_pass_off_loop``), so a monkeypatch made in the
test process never reaches it. Tests instead point ``factory._PLAN_AND_WRITE`` at
one of these module-level functions, which the worker imports by name. They take
their knobs from environment variables, which the spawned worker inherits.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

ENV_PID_FILE = "NETADMIN_TEST_PID_FILE"
ENV_BURN_S = "NETADMIN_TEST_BURN_S"
ENV_STORE = "NETADMIN_TEST_STORE"
ENV_ENTITY = "NETADMIN_TEST_ENTITY"
ENV_LATE_TS = "NETADMIN_TEST_LATE_TS"


def _announce() -> None:
    """Tell the test this worker is running, and which process it is."""
    path = os.environ.get(ENV_PID_FILE)
    if path:
        Path(path).write_text(str(os.getpid()))


def cpu_burn_plan(ts: int, config: dict) -> int:
    """A pass that holds the CPU (and its interpreter's GIL) for a while.

    Pure-Python busy work, like the real fold's sorting and percentiles: it does
    not release the GIL the way a sleep or a SQLite call does, which is what made
    a threaded pass still slow the API down.
    """
    _announce()
    end = time.monotonic() + float(os.environ.get(ENV_BURN_S, "1.5"))
    n = 0
    while time.monotonic() < end:
        n += sum(i * i for i in range(2_000))
    return 0


def midpass_commit_plan(ts: int, config: dict) -> int:
    """The real plan step, with a collector commit landing right after the pass
    has read its live hours: the race the pinned snapshot exists for."""
    from netadmin.detect.baseline import Baselines
    from netadmin.ingest import baseline_process
    from netadmin.store.repository import Repository, SampleReading

    _announce()
    real_live_hours = Baselines._live_hours
    landed: list[bool] = []

    def live_hours_then_collector_commits(self: Baselines, now_ts: int):  # type: ignore[no-untyped-def]
        hours = real_live_hours(self, now_ts)
        if not landed:
            late_ts = int(os.environ[ENV_LATE_TS])
            other = Repository.open(os.environ[ENV_STORE], migrate=False)
            try:
                entity = int(os.environ[ENV_ENTITY])
                other.record_samples([SampleReading(entity, "rssi", late_ts, -70.0)])
                other.record_poll_run(job="fast_device", ok=True, ts=late_ts, source="live")
            finally:
                other.close()
            landed.append(True)
        return hours

    Baselines._live_hours = live_hours_then_collector_commits  # this worker only
    try:
        return baseline_process.plan_and_write(ts, config)
    finally:
        Baselines._live_hours = real_live_hours
