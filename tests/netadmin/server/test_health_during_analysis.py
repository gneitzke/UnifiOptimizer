"""``/api/health`` must answer while the baseline analysis pass is running.

Regression guard for a live outage: the 5-minute ``baseline`` job ran its sync
store work directly on the event-loop thread the API server shares, so for the
whole pass (36 s per cycle on a 44M-row store) every request, ``/api/health``
included, sat unanswered and an external health probe with an 8 s timeout read
the daemon as down.

Moving the pass to a worker thread was not enough: its fold is pure-Python
number work that holds the GIL, so health still slowed from 0.14 s to 1.1-1.4 s
during every pass on the live box. The pass now runs in its own process. This
test uses a pass that burns CPU in pure Python (not a sleep, which releases the
GIL and would hide the problem).
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

import netadmin.ingest.factory as factory
from netadmin.config import Settings
from netadmin.ingest.factory import build_components
from netadmin.store.repository import Repository
from tests.netadmin import baseline_fakes

BURN_S = 2.0  # how long the fake pass holds a CPU
# Median of five health requests during the pass, against the idle median
# measured in the same test (so a slow runner moves both). Idle they took 0-4 ms
# on this tiny store; with the fake pass in a thread, 130-220 ms (GIL); in its
# own process, about idle.
HEALTH_SLACK_S = 0.05


def _configured() -> Settings:
    return Settings(_env_file=None, unifi_host="https://ck.local", unifi_api_key="k")


@pytest.mark.asyncio
async def test_health_answers_while_a_cpu_heavy_baseline_pass_runs(
    app: Any,
    seeded_store: Repository,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "worker.pid"
    monkeypatch.setenv(baseline_fakes.ENV_PID_FILE, str(pid_file))
    monkeypatch.setenv(baseline_fakes.ENV_BURN_S, str(BURN_S))
    monkeypatch.setattr(factory, "_PLAN_AND_WRITE", baseline_fakes.cpu_burn_plan)

    built = build_components(_configured(), seeded_store)
    try:
        job = built.scheduler.get_job("baseline")
        assert job is not None
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            idle = []
            for _ in range(5):
                started = time.monotonic()
                await client.get("/api/health")
                idle.append(time.monotonic() - started)
            pass_task = asyncio.create_task(job.func())
            # Wait until the fake pass is really burning (process start-up is
            # not what this test measures), then time one health request.
            deadline = time.monotonic() + 30
            while not pid_file.exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert pid_file.exists(), "the baseline pass never started"
            await asyncio.sleep(0.2)  # well inside the burn
            timings = []
            for _ in range(5):
                started = time.monotonic()
                resp = await client.get("/api/health")
                timings.append(time.monotonic() - started)
                assert resp.status_code == 200
            still_running = not pass_task.done()
            await pass_task
    finally:
        if built.scheduler.running:
            built.scheduler.shutdown(wait=False)

    assert still_running, "health only answered after the baseline pass finished"
    idle_median = sorted(idle)[len(idle) // 2]
    median = sorted(timings)[len(timings) // 2]
    assert median < idle_median + HEALTH_SLACK_S, (
        f"/api/health took {median * 1000:.0f} ms during the pass "
        f"({idle_median * 1000:.0f} ms idle)"
    )
    assert int(pid_file.read_text()) != os.getpid(), "the pass ran in the daemon's process"

    # The pass still records its run like every other analysis job.
    rows = seeded_store.read_poll_runs("baseline", 0, 2**63 - 1)
    assert rows and int(rows[-1]["ok"]) == 1, rows[-1]["error"] if rows else "no poll_run"
