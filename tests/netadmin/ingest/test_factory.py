"""Daemon component factory: subsystem assembly + naming-drift resolution.

Offline by construction. The controller client is built but never connected; the
probe runner's DNS/RTT probers are monkeypatched with canned samples so no
network, subprocess, or dnspython is touched.
"""

from __future__ import annotations

import asyncio
import time

import pytest

import netadmin.ingest.factory as factory
from netadmin.config import ProbeConfig, Settings
from netadmin.domain.entities import Entity
from netadmin.domain.types import EntityType
from netadmin.ingest.backfill import BackfillResult, ScopeResult
from netadmin.ingest.factory import (
    ProbeRunner,
    SupervisorTask,
    _recompute_sle_after_backfill,
    build_components,
    get_shared_reader,
)
from netadmin.ingest.probes import METRIC_DNS_ANCHOR_LATENCY, METRIC_GW_RTT, ProbeSample
from netadmin.store.repository import Repository

pytestmark = pytest.mark.asyncio


def _configured() -> Settings:
    return Settings(_env_file=None, unifi_host="https://ck.local", unifi_api_key="k")


async def test_build_components_wires_all_scheduler_jobs(repo: Repository) -> None:
    built = build_components(_configured(), repo)
    try:
        ids = {j.id for j in built.scheduler.get_jobs()}
        assert {
            "fast_device",
            "fast_sta",
            "fast_health",
            "events_catchup",
            "reports_5min",
            "retention_prune",
            # detection tiers + analysis jobs on the same scheduler (section 6 & 8)
            "detect_fast",
            "detect_window",
            "detect_daily",
            "baseline",
            "sle_minutes",
            # the correlation pass (section 17), offset after the detect passes
            "correlate",
        } <= ids
    finally:
        if built.scheduler.running:
            built.scheduler.shutdown(wait=False)
    # the collector's placeholder bodies are now wired to real machinery
    assert built.collector._event_catchup is not None
    assert built.collector._reports_backfill is not None
    # and the runtime subsystems match the lifespan's start/stop contract
    assert isinstance(built.ws_supervisor, SupervisorTask)
    assert isinstance(built.probes, ProbeRunner)


async def test_scheduler_jobs_carry_a_misfire_grace(repo: Repository) -> None:
    # A run whose fire time slips because the loop was busy must NOT be dropped as
    # a misfire (APScheduler's 1 s default silently killed sle_minutes/anomalies on
    # the live daemon). Every job inherits the generous grace default.
    from netadmin.ingest.collector import MISFIRE_GRACE_S

    built = build_components(_configured(), repo)
    # Defaults are merged onto pending jobs when the scheduler processes its
    # jobstore; start paused so that happens without running any job body.
    built.scheduler.start(paused=True)
    try:
        for job_id in ("sle_minutes", "anomalies", "baseline", "correlate", "detect_fast"):
            job = built.scheduler.get_job(job_id)
            assert job is not None, f"{job_id} not scheduled"
            assert job.misfire_grace_time == MISFIRE_GRACE_S, job_id
    finally:
        built.scheduler.shutdown(wait=False)


async def test_retention_prune_records_a_poll_run(repo: Repository) -> None:
    # The nightly prune records a poll_run like every other job, so health can see
    # it ran instead of pinning it UNKNOWN forever.
    built = build_components(_configured(), repo)
    try:
        job = built.scheduler.get_job("retention_prune")
        assert job is not None
        await job.func()  # run the prune body directly
    finally:
        if built.scheduler.running:
            built.scheduler.shutdown(wait=False)
    rows = repo.read_poll_runs("retention_prune", 0, 2**63 - 1)
    assert rows, "prune recorded no poll_run"
    assert int(rows[-1]["ok"]) == 1


class _FakeSleJob:
    """Records ``run_range`` calls; ``cfg.bucket_seconds`` mirrors the real job."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, int, bool]] = []

    def run_range(self, start_ts: int, end_ts: int, *, clear_existing: bool = False) -> None:
        self.calls.append((start_ts, end_ts, clear_existing))


async def test_recompute_after_backfill_covers_swept_window_delete_then_rewrite() -> None:
    job = _FakeSleJob()
    result = BackfillResult(
        scopes={"user": ScopeResult(scope="user", buckets=3, min_ts=1000, max_ts=1900)}
    )

    # ts is well after the swept window, so the whole thing is "complete".
    _recompute_sle_after_backfill(job, result, 100_000, 300)

    assert job.calls == [(900, 2100, True)]  # bucket_of(1000)=900, bucket_of(1900)+300=2100


async def test_recompute_after_backfill_never_touches_the_filling_bucket() -> None:
    job = _FakeSleJob()
    # The swept window reaches right up to "now" -- its last bucket is still
    # filling, so the recompute must not touch it (same discipline as the live
    # per-tick job's "last complete bucket").
    result = BackfillResult(
        scopes={"user": ScopeResult(scope="user", buckets=1, min_ts=1000, max_ts=1000)}
    )

    _recompute_sle_after_backfill(job, result, 1050, 300)

    assert job.calls == []


@pytest.mark.parametrize(
    "result",
    [
        None,
        BackfillResult(scopes={}),
        BackfillResult(scopes={"user": ScopeResult(scope="user")}),  # wrote nothing
    ],
)
async def test_recompute_after_backfill_noop_when_nothing_to_recompute(result) -> None:
    job = _FakeSleJob()
    _recompute_sle_after_backfill(job, result, 100_000, 300)
    assert job.calls == []


async def test_reports_backfill_triggers_sle_recompute(repo: Repository, monkeypatch) -> None:
    """The recurring ``reports_5min`` job hands its swept window to the SAME
    SleMinutesJob the live per-tick job shares (netadmin.ingest.factory:
    _add_analysis_jobs), so a bucket the live job scored on the packet fallback
    gets recomputed once real bytes land -- without waiting for the next tick.
    """
    seen: list[tuple[object, object, int, int]] = []

    async def fake_run(self, last_ts_by_scope, *, now=None):
        return BackfillResult(
            scopes={
                "user": ScopeResult(scope="user", buckets=1, min_ts=now - 600, max_ts=now - 600)
            }
        )

    def fake_recompute(sle_job, result, ts, bucket_s, **kwargs):
        seen.append((sle_job, result, ts, bucket_s))

    monkeypatch.setattr(factory.Backfiller, "run", fake_run)
    monkeypatch.setattr(factory, "_recompute_sle_after_backfill", fake_recompute)

    built = build_components(_configured(), repo)
    try:
        await built.collector._reports_backfill(1_000_000)
    finally:
        if built.scheduler.running:
            built.scheduler.shutdown(wait=False)

    assert len(seen) == 1
    _, result, ts, bucket_s = seen[0]
    assert ts == 1_000_000
    assert bucket_s == 300
    assert result.scopes["user"].buckets == 1


async def test_build_components_uses_injected_issue_engine(repo: Repository) -> None:
    from netadmin.issues.engine import IssueEngine
    from netadmin.issues.store_repository import StoreIssueRepository

    engine = IssueEngine(StoreIssueRepository(repo))
    built = build_components(_configured(), repo, issue_engine=engine)
    try:
        ids = {j.id for j in built.scheduler.get_jobs()}
        assert {"detect_fast", "baseline", "sle_minutes"} <= ids
    finally:
        if built.scheduler.running:
            built.scheduler.shutdown(wait=False)


async def test_correlation_job_absent_when_disabled(repo: Repository) -> None:
    from netadmin.config import CorrelateConfig

    settings = _configured()
    settings.correlate = CorrelateConfig(enabled=False)
    built = build_components(settings, repo)
    try:
        ids = {j.id for j in built.scheduler.get_jobs()}
        assert "correlate" not in ids
        # the other analysis jobs still land
        assert {"detect_fast", "baseline", "sle_minutes"} <= ids
    finally:
        if built.scheduler.running:
            built.scheduler.shutdown(wait=False)


async def test_build_components_raises_without_credentials(repo: Repository) -> None:
    with pytest.raises(RuntimeError):
        build_components(Settings(_env_file=None), repo)


async def test_r4_shared_reader_reuses_client_for_fix_previews(repo: Repository) -> None:
    settings = _configured()
    _first_ep, first = get_shared_reader(settings)
    _second_ep, second = get_shared_reader(settings)
    assert first is second


async def test_r3_failed_ws_poll_degrades_otherwise_healthy_runtime(repo: Repository) -> None:
    from netadmin.server.runtime import DaemonState, build_health

    now = 10_000
    repo.record_poll_run(job="ws", ok=False, ts=now, error="storage-failed")
    state = DaemonState(started_ts=now - 10, ready=True)
    health = build_health(repo, state, _configured(), now=now)

    assert health["status"] == "degraded"
    assert next(j for j in health["jobs"] if j["job"] == "ws")["status"] == "failing"


async def test_probe_runner_noop_without_gateway(repo: Repository) -> None:
    # Both-null: no configured probe.gateway_ip AND no adopted gateway entity ->
    # a clean no-op. gateway_ip is forced None so the check is deterministic
    # regardless of any ambient data/config.yaml probe target.
    settings = Settings(_env_file=None, probe=ProbeConfig(gateway_ip=None))
    runner = ProbeRunner(repo, settings, interval_s=60)
    await runner._cycle()  # nothing measured, nothing raised, no entity fabricated
    assert repo.read_poll_runs("probe.dns.anchor", 0, 9_999_999_999) == []
    assert repo.read_poll_runs("probe.gw_rtt", 0, 9_999_999_999) == []
    assert repo.list_entities(EntityType.GATEWAY) == []


async def test_probe_runner_persists_gateway_samples(repo: Repository, monkeypatch) -> None:
    gw = repo.upsert_entity(
        Entity(entity_type=EntityType.GATEWAY, native_id="aa:bb:cc:00:00:g1"), ts=1000
    )
    repo.sync_entity_state(gw, {"ip": "192.168.1.1"}, ts=1000)

    class FakeDns:
        def __init__(self, **_: object) -> None:
            pass

        async def probe_once(self) -> list[ProbeSample]:
            return [
                ProbeSample(
                    metric=METRIC_DNS_ANCHOR_LATENCY,
                    ts=1000,
                    value=12.0,
                    ok=True,
                    target="1.1.1.1",
                    kind="dns",
                )
            ]

    class FakeRtt:
        def __init__(self, **_: object) -> None:
            pass

        async def probe_once(self) -> ProbeSample:
            return ProbeSample(
                metric=METRIC_GW_RTT,
                ts=1000,
                value=3.0,
                ok=True,
                target="192.168.1.1",
                kind="rtt",
            )

    monkeypatch.setattr(factory, "DnsProber", FakeDns)
    monkeypatch.setattr(factory, "RttProber", FakeRtt)

    runner = ProbeRunner(repo, Settings(_env_file=None), interval_s=60)
    await runner._cycle()

    dns_series = repo.get_series(gw, METRIC_DNS_ANCHOR_LATENCY)
    rtt_series = repo.get_series(gw, METRIC_GW_RTT)
    assert dns_series is not None
    assert repo.read_raw(dns_series, 0, 9_999_999)[0]["value"] == 12.0
    assert rtt_series is not None
    assert repo.read_raw(rtt_series, 0, 9_999_999)[0]["value"] == 3.0


class _FakeDns:
    def __init__(self, **_: object) -> None:
        pass

    async def probe_once(self) -> list[ProbeSample]:
        return [
            ProbeSample(
                metric=METRIC_DNS_ANCHOR_LATENCY,
                ts=1000,
                value=12.0,
                ok=True,
                target="1.1.1.1",
                kind="dns",
            )
        ]


class _FakeRtt:
    def __init__(self, **_: object) -> None:
        pass

    async def probe_once(self) -> ProbeSample:
        return ProbeSample(
            metric=METRIC_GW_RTT, ts=1000, value=3.0, ok=True, target="192.168.1.1", kind="rtt"
        )


async def test_probe_runner_runs_on_gateway_ip_without_any_gateway_entity(
    repo: Repository, monkeypatch
) -> None:
    # A third-party gateway: probe.gateway_ip is set but the controller adopts no
    # gateway, so no GATEWAY entity exists. Probes must still run, against a
    # synthetic probe-only target -- the blind spot Phase-2 validation found.
    monkeypatch.setattr(factory, "DnsProber", _FakeDns)
    monkeypatch.setattr(factory, "RttProber", _FakeRtt)
    settings = Settings(_env_file=None, probe=ProbeConfig(gateway_ip="192.168.1.1"))

    runner = ProbeRunner(repo, settings, interval_s=60)
    await runner._cycle()

    gateways = repo.list_entities(EntityType.GATEWAY)
    assert len(gateways) == 1
    target = gateways[0]
    assert str(target["native_id"]).startswith("probe_target:")
    eid = int(target["entity_id"])

    # Probe series landed on the synthetic target...
    rtt_series = repo.get_series(eid, METRIC_GW_RTT)
    dns_series = repo.get_series(eid, METRIC_DNS_ANCHOR_LATENCY)
    assert rtt_series is not None
    assert repo.read_raw(rtt_series, 0, 9_999_999)[0]["value"] == 3.0
    assert dns_series is not None
    # ...but it is a probe-only gateway: no wan_latency, so it never masquerades as
    # a UniFi WAN-health gateway (client.dhcp / WAN detectors stay correct).
    assert repo.get_series(eid, "wan_latency") is None

    # Idempotent: a second cycle reuses the one synthetic entity, never a duplicate.
    await runner._cycle()
    assert len(repo.list_entities(EntityType.GATEWAY)) == 1


async def test_supervisor_task_start_and_stop() -> None:
    started = asyncio.Event()

    class FakeSupervisor:
        def __init__(self) -> None:
            self._stop = asyncio.Event()

        def stop(self) -> None:
            self._stop.set()

        async def run(self) -> None:
            started.set()
            await self._stop.wait()

    task = SupervisorTask(FakeSupervisor())
    assert task.state == "stopped"
    await task.start()
    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert task.state == "running"
    await task.stop()
    assert task.state == "stopped"


async def test_baseline_job_runs_off_the_loop_and_lands_its_writes(repo: Repository) -> None:
    # The real pass (no fakes) runs in its worker process on its own connection;
    # what it writes must be committed and visible to the loop's store, and the
    # run is recorded as ok like every other analysis job.
    from netadmin.store.repository import SampleReading

    ap = repo.upsert_entity(
        Entity(entity_type=EntityType.AP, native_id="aa:bb:cc:dd:ee:09", name="ap-9"), ts=0
    )
    now = int(time.time())
    first = now - 600
    repo.record_samples(SampleReading(ap, "rssi", first + 60 * i, -60.0 - i) for i in range(5))
    sid = repo.get_series(ap, "rssi")

    built = build_components(_configured(), repo)
    try:
        job = built.scheduler.get_job("baseline")
        assert job is not None
        await job.func()
    finally:
        if built.scheduler.running:
            built.scheduler.shutdown(wait=False)

    runs = repo.read_poll_runs("baseline", 0, 2**63 - 1)
    assert runs, "the baseline pass recorded no poll_run"
    assert int(runs[-1]["ok"]) == 1, runs[-1]["error"]
    stats = {(r["bucket"], r["stat"]): float(r["value"]) for r in repo.get_baselines(sid)}
    assert stats[("all", "n")] == 5.0
    assert stats[("_meta", "watermark")] == float(first + 240)


async def test_baseline_pass_runs_in_its_own_process(repo: Repository) -> None:
    # A worker THREAD still shares the daemon's GIL, and the fold is pure-Python
    # number work: on the live box health went from 0.14 s to 1.1-1.4 s during
    # every pass. The pass must run in a separate process.
    import os

    from netadmin.detect.baseline import Baselines
    from netadmin.ingest.factory import _baseline_pass_off_loop

    config = Baselines.for_repository(repo).config()
    result = await _baseline_pass_off_loop(repo.db_file, repo.site_id, config, int(time.time()))
    assert result is not None, "the pass reported nothing about where it ran"
    assert result.worker_pid != os.getpid(), "the pass ran inside the daemon's process"


async def test_baseline_pass_reads_one_snapshot_despite_collector_commits(
    repo: Repository, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    # The collector commits a poll's samples, then (no await between) its live
    # poll_run. A pass that ran on the loop could never see one without the other.
    # Off the loop it can, unless it reads one snapshot: without one, samples that
    # land mid-pass look backfill-only (their hour has no live poll_run yet), are
    # skipped for the EWMA, and the watermark moves past them for good.
    from netadmin.store.repository import SampleReading
    from tests.netadmin import baseline_fakes

    ap = repo.upsert_entity(
        Entity(entity_type=EntityType.AP, native_id="aa:bb:cc:dd:ee:0a", name="ap-10"), ts=0
    )
    now = int(time.time())
    old_ts = now - 2 * 3600  # an earlier, live hour that is already settled
    repo.record_poll_run(job="fast_device", ok=True, ts=old_ts, source="live")
    repo.record_samples([SampleReading(ap, "rssi", old_ts, -60.0)])
    sid = repo.get_series(ap, "rssi")
    late_ts = now - 30  # a newer hour, committed by the "collector" mid-pass

    pid_file = tmp_path / "worker.pid"
    monkeypatch.setenv(baseline_fakes.ENV_PID_FILE, str(pid_file))
    monkeypatch.setenv(baseline_fakes.ENV_STORE, repo.db_file)
    monkeypatch.setenv(baseline_fakes.ENV_ENTITY, str(ap))
    monkeypatch.setenv(baseline_fakes.ENV_LATE_TS, str(late_ts))

    built = build_components(_configured(), repo)
    try:
        job = built.scheduler.get_job("baseline")
        assert job is not None
        monkeypatch.setattr(factory, "_PLAN_AND_WRITE", baseline_fakes.midpass_commit_plan)
        await job.func()  # sees only the old sample; the late one is for next time
        monkeypatch.undo()
        await job.func()  # the real pass folds the late sample, now with its poll_run
    finally:
        if built.scheduler.running:
            built.scheduler.shutdown(wait=False)

    assert pid_file.exists(), "the simulated collector commit never ran"
    runs = repo.read_poll_runs("baseline", 0, 2**63 - 1)
    assert [int(r["ok"]) for r in runs[-2:]] == [1, 1], runs[-1]["error"]
    stats = {(r["bucket"], r["stat"]): float(r["value"]) for r in repo.get_baselines(sid)}
    assert stats[("_meta", "watermark")] == float(late_ts)
    assert stats[("all", "n")] == 2.0, "the sample committed mid-pass was never folded"


async def test_cancelled_baseline_pass_lets_its_worker_finish_and_exit(
    repo: Repository,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path,
) -> None:
    # Shutdown cancels a running job. The worker process finishes its step, closes
    # its connection and exits on its own; the cancel itself is logged.
    import os

    from tests.netadmin import baseline_fakes

    pid_file = tmp_path / "worker.pid"
    monkeypatch.setenv(baseline_fakes.ENV_PID_FILE, str(pid_file))
    monkeypatch.setenv(baseline_fakes.ENV_BURN_S, "0.5")
    monkeypatch.setattr(factory, "_PLAN_AND_WRITE", baseline_fakes.cpu_burn_plan)

    built = build_components(_configured(), repo)
    try:
        job = built.scheduler.get_job("baseline")
        assert job is not None
        task = asyncio.create_task(job.func())
        deadline = time.monotonic() + 30
        while not pid_file.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert pid_file.exists(), "the pass never started"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if built.scheduler.running:
            built.scheduler.shutdown(wait=False)

    worker_pid = int(pid_file.read_text())
    deadline = time.monotonic() + 15
    alive = True
    while alive and time.monotonic() < deadline:
        try:
            os.kill(worker_pid, 0)
        except ProcessLookupError:
            alive = False
        else:
            await asyncio.sleep(0.05)
    assert not alive, "the cancelled pass left its worker process running"
    assert "analysis job baseline cancelled" in caplog.text


async def test_slow_snapshot_pin_fails_the_pass_instead_of_freezing_the_loop(
    repo: Repository, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The loop blocks while the worker pins its snapshot (normally ~1 ms). That
    # wait is bounded: a worker slower than the limit fails the pass, recorded like
    # any other failure, rather than freezing health and the collector.
    monkeypatch.setattr(factory, "_PIN_TIMEOUT_S", 0.0)  # no worker answers in 0 s
    built = build_components(_configured(), repo)
    try:
        job = built.scheduler.get_job("baseline")
        assert job is not None
        await job.func()
    finally:
        if built.scheduler.running:
            built.scheduler.shutdown(wait=False)

    runs = repo.read_poll_runs("baseline", 0, 2**63 - 1)
    assert runs and int(runs[-1]["ok"]) == 0
    assert "did not pin its snapshot" in str(runs[-1]["error"])
