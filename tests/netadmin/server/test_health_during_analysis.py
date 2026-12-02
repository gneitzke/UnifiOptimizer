"""``/api/health`` must answer while the baseline analysis pass is running.

Regression guard for a live outage: the 5-minute ``baseline`` job ran its sync
store work directly on the event-loop thread the API server shares, so for the
whole pass (36 s per cycle on a 44M-row store) every request, ``/api/health``
included, sat unanswered and an external health probe with an 8 s timeout read
the daemon as down. ARCHITECTURE.md section 3 says heavy analysis runs in a
thread executor; this test holds the job to that.

The pass is made deterministically slow by patching the baseline fold to sleep,
so the test measures where the work runs, not how fast a machine is.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import httpx
import pytest

from netadmin.config import Settings
from netadmin.detect.baseline import Baselines
from netadmin.ingest.factory import build_components
from netadmin.store.repository import Repository

PASS_S = 1.5  # how long the patched baseline pass holds whatever thread it runs on
HEALTH_BUDGET_S = 1.0  # health must answer inside the pass, not after it (slack for busy CI)


def _configured() -> Settings:
    return Settings(_env_file=None, unifi_host="https://ck.local", unifi_api_key="k")


@pytest.mark.asyncio
async def test_health_answers_while_the_baseline_pass_runs(
    app: Any, seeded_store: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop_thread = threading.get_ident()
    ran_on: list[int] = []
    pass_started = threading.Event()

    def slow_plan(self: Baselines, now_ts: int) -> tuple[int, list]:
        ran_on.append(threading.get_ident())
        pass_started.set()
        time.sleep(PASS_S)  # stands in for a long read-and-fold over a big store
        return 0, []

    monkeypatch.setattr(Baselines, "plan_update", slow_plan)

    built = build_components(_configured(), seeded_store)
    try:
        job = built.scheduler.get_job("baseline")
        assert job is not None
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            started = time.monotonic()
            pass_task = asyncio.create_task(job.func())
            # Ask for health only once the pass is really underway. Yielding is
            # what lets the job start; a job that runs on the loop thread holds
            # it right here for the whole pass.
            deadline = started + 5 * PASS_S
            while not pass_started.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert pass_started.is_set(), "the baseline pass never started"
            resp = await client.get("/api/health")
            elapsed = time.monotonic() - started
            still_running = not pass_task.done()
            await pass_task
    finally:
        if built.scheduler.running:
            built.scheduler.shutdown(wait=False)

    assert resp.status_code == 200
    assert ran_on, "the baseline pass never ran"
    assert elapsed < HEALTH_BUDGET_S, f"/api/health took {elapsed:.2f}s during the pass"
    assert still_running, "health only answered after the baseline pass finished"
    assert ran_on[0] != loop_thread, "the baseline pass ran on the event-loop thread"

    # The pass still records its run like every other analysis job.
    rows = seeded_store.read_poll_runs("baseline", 0, 2**63 - 1)
    assert rows and int(rows[-1]["ok"]) == 1
