"""The repository: the only module in netadmin that speaks SQL.

Every other layer -- ingest, detectors, issue engine, SLE, fixes, server --
calls :class:`Repository` methods and never touches the database directly. This
is the seam the architecture doc (section 4) reserves for a future
VictoriaMetrics swap: change this file, nothing else.

Responsibilities:

- **Inventory**: :meth:`upsert_entity`, discrete :meth:`record_state_change`
  history (a row is written only when a tracked attribute actually changes).
- **Series interning**: :meth:`intern_series`, backed by an in-memory cache so a
  hot poll cycle does no dimension lookups.
- **Samples**: :meth:`record_samples` computes counter deltas (with counter-reset
  handling) and upserts the hourly *and* daily rollups in the **same
  transaction** as the raw rows.
- **Reads**: :meth:`read_window` serves raw rows for recent windows and falls
  back to hourly/daily rollups for older ones.
- **Events / poll_runs / coverage**: deduped event insert, collector accounting,
  and an expected-coverage helper computed from ``poll_runs``.
- **Retention**: a single :meth:`prune` the nightly scheduler calls.
- **CRUD** for issues, issue_events, changes, baselines, sle_minutes,
  investigations, and incidents/incident_members, used by the
  issue/SLE/fix/LLM/correlation modules.

All timestamps are epoch seconds, UTC. All writes go through
:func:`netadmin.store.db.begin_immediate`; helpers that may run inside a larger
transaction ride it rather than nesting.
"""

from __future__ import annotations

import bisect
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Sequence, Union

from netadmin.domain.entities import Entity
from netadmin.domain.types import EntityType
from netadmin.issues.models import REASON_REFIRE_DURING_RESOLVING, EventKind
from netadmin.store import db as _db
from netadmin.store.metrics import MetricKind, metric_kind

__all__ = [
    "SampleReading",
    "WindowResult",
    "IssueImpactMinutes",
    "Repository",
    "HOUR_SECONDS",
    "DAY_SECONDS",
    "SLE_ATTRIBUTED_ENTITY_TYPES",
    "SLE_CLIENT_AXIS_SLES",
    "SLE_DEVICE_AXIS_SLES",
    "SLE_DEVICE_AXIS_ENTITY_TYPES",
]

HOUR_SECONDS = 3600
DAY_SECONDS = 86400

# B4 (positive-liveness redesign): the WS event consumer emits a periodic
# ``poll_runs`` liveness heartbeat (``job='ws'``, ``error='heartbeat'``, ok=1)
# every time it is CONNECTED and successfully draining. Event-source coverage is
# credited ONLY across spans that carry such heartbeats -- positive evidence the
# feed was observing -- never through the end of a still-open ``connected`` row.
# Two consecutive heartbeats no further apart than this bridge the span between
# them into continuous coverage; a larger gap (feed down, stuck, shut down, or a
# storage stall that stopped draining) is a real hole. The bound is several
# heartbeat cadences so one or two dropped beats do not manufacture a gap, while
# a genuine outage still opens one. Coverage ends at the LAST heartbeat, so a
# shutdown / crash / failed close simply stops the beats and cannot over-credit.
_WS_HEARTBEAT_LABEL = "heartbeat"
# The flusher beats every ~30 s while connected AND draining. Bridge a gap only
# up to ~2.5x that cadence: one missed beat plus jitter still reads as continuous
# observation, but two or more consecutive misses (>=~90 s of no positive
# liveness -- a stall, a disconnect the beats already stopped reflecting, an
# outage) must NOT be bridged, or a down feed over-credits coverage and can
# false-clear a real event-based issue. Keep this a small multiple of the
# heartbeat interval in events.py; do not widen it back toward the window size.
_WS_HEARTBEAT_MAX_GAP_S = 75

# #w16a-1 (disconnect-aware bridge): the ``job='ws'`` connection-state transition
# rows the supervisor writes (``EventListener._on_listener_state`` -> ``_record``)
# when the socket drops or backs off. The cadence bridge above may join two beats
# no more than ``_WS_HEARTBEAT_MAX_GAP_S`` apart, but a beat before a recorded
# disconnect and one after the reconnect were NOT one continuous observation --
# the feed was DOWN between them. So a recorded disconnect that falls between two
# heartbeats SEVERS the chain regardless of the beat gap: coverage ends at the
# beat before the disconnect and only resumes at the first beat after reconnect.
# (A missed beat within a still-connected span carries no such row and still
# bridges.) Match the health-string labels the supervisor emits for "the feed is
# not connected": ``disconnected`` (``_on_listener_state`` when state !=
# 'connected'; and the clean cancel/stop close) and ``reconnecting`` (belt-and-
# braces, should the state word itself ever be recorded).
# #w18a-2 (unusable-event drop severs coverage): a run of UNUSABLE events consumed
# off a still-connected socket -- a disconnect frame with no usable timestamp, or a
# parser-surfaced event-frame row with no ``key``/``_id`` (#w18a-4) -- is NOT a
# healthy, fully-observed span even though the socket never dropped. Suppressing a
# single positive-liveness beat is not enough: the next clean beat ~2s later still
# falls within ``_WS_HEARTBEAT_MAX_GAP_S`` of the last clean beat and BRIDGES the
# drop span. So the consumer records a durable BREAK row (``error='unusable'``) in
# ``poll_runs(job='ws')`` for such a span; included in the sever set below, it
# severs the heartbeat chain exactly like a socket disconnect (via the existing
# machinery in :meth:`_ws_observed_intervals`), so coverage ends at the last clean
# beat and only resumes after a subsequent CLEAN drain.
_WS_UNUSABLE_LABEL = "unusable"
_WS_DISCONNECT_LABELS = ("disconnected", "reconnecting", _WS_UNUSABLE_LABEL)

# C7/P2: how many reconcile passes a row may be *selected without being filled*
# before it is parked (stops consuming the oldest-first LIMIT window). It is a
# retry budget for a "pending from-AP" whose named MAC has not yet reached
# inventory: high enough that a genuinely-pending row is retried across many
# catch-up/flush cycles before being set aside, but bounded so a MAC that never
# appears cannot starve newer repairable rows indefinitely. A parked row is NOT
# discarded -- ``unresolved_events`` still re-checks it for resolvability every
# pass, so the moment its AP finally appears it is selected and repaired
# regardless of how many times it was tried (see the ``resolvable OR attempts <
# cap`` selection). Only rows that remain unresolvable past this many attempts
# are held out of the window.
_EVENT_RECONCILE_MAX_ATTEMPTS = 12

# Entity types a failed SLE minute can be traced to at all (section 8). A client
# owns its own failed minutes (``sle_minutes.entity_id``); an AP, switch,
# gateway or radio is what the engine pins them on
# (``sle_minutes.attributed_entity_id``). Nothing is ever recorded against a
# port or a WLAN, so an issue on one of those has no fail-minute figure -- which
# is a different statement from "it cost nothing", and callers must keep the two
# apart. Used by :meth:`Repository.issue_impact_minutes` and by the issues
# router, which reads the same tuple rather than repeating the list.
SLE_ATTRIBUTED_ENTITY_TYPES = (
    EntityType.CLIENT.value,
    EntityType.AP.value,
    EntityType.SWITCH.value,
    EntityType.GATEWAY.value,
    EntityType.RADIO.value,
)

# The two axes an ``sle_minutes`` row can sit on. They are DIFFERENT UNITS and
# must never be summed into one figure (Gitea #36).
#
# * **Client axis** -- coverage, roaming, capacity, connect and wan rows are
#   keyed on a client (``entity_id`` is the client) and count minutes a real
#   client spent below a service level. ``wan`` belongs here even though it is
#   judged once per bucket against the gateway: the row is still written per
#   active client, so a degraded uplink has a knowable set of clients behind it.
# * **Device axis** -- ``infra`` rows are keyed on the AP/switch/gateway itself
#   and count minutes the *device* was down, integrated from its state
#   timeline. Nobody experienced those minutes as a client; adding them to the
#   client axis invents client-minutes that never happened.
#
# ``netadmin.sle.classifiers`` owns the SLE names; they are mirrored here rather
# than imported so the store layer keeps no dependency on the SLE engine above
# it. ``tests/netadmin/store/test_repository.py`` asserts the two tuples
# partition ``ALL_SLES`` exactly, so a new SLE cannot land on neither axis.
SLE_CLIENT_AXIS_SLES = ("coverage", "roaming", "capacity", "connect", "wan")
SLE_DEVICE_AXIS_SLES = ("infra",)

# Entity types the infra SLE actually writes down-minutes for
# (``SleMinutesJob._infra`` iterates exactly these). A radio is absent on
# purpose: it can be *attributed* client minutes but it has no state timeline of
# its own, so "down 0 min" would be a claim we never measured.
SLE_DEVICE_AXIS_ENTITY_TYPES = (
    EntityType.AP.value,
    EntityType.SWITCH.value,
    EntityType.GATEWAY.value,
)


def _now() -> int:
    return int(time.time())


def _hour_bucket(ts: int) -> int:
    """Start of the UTC hour containing ``ts`` (epoch seconds)."""
    return ts - (ts % HOUR_SECONDS)


def _day_bucket(ts: int) -> int:
    """Start of the UTC day containing ``ts`` (epoch 0 == UTC midnight)."""
    return ts - (ts % DAY_SECONDS)


def _next_bucket(ts: int, bucket_seconds: int) -> int:
    """First bucket edge at or after ``ts``.

    Retention seams assign a complete coarser bucket to the coarser tier.  A
    ceiling (rather than a floor) keeps a bucket that straddles the nominal
    retention age out of the finer tier, where it would otherwise overlap its
    rollup aggregate.
    """
    return ((ts + bucket_seconds - 1) // bucket_seconds) * bucket_seconds


@dataclass
class SampleReading:
    """One metric reading handed to :meth:`Repository.record_samples`.

    ``value`` is the raw controller reading -- cumulative for counters,
    instantaneous for gauges. The repository consults the metric registry (or an
    explicit ``kind`` override) to decide whether to diff it into a delta.
    """

    entity_id: int
    metric: str
    ts: int
    value: float
    unit: Optional[str] = None
    kind: Optional[MetricKind] = None


@dataclass
class WindowResult:
    """Result of a windowed read: the tier served plus its rows.

    ``tier`` is ``"raw"``, ``"hourly"``, ``"daily"``, or ``"stitched"`` (a window
    that straddles a retention boundary and is served from more than one tier;
    see :meth:`Repository.read_window`). For raw, each row is ``{"ts", "value"}``.
    For rollups, each row is
    ``{"ts", "n", "min", "max", "avg", "sum", "last", "value"}`` where ``value``
    aliases ``sum`` for counter series and ``avg`` for gauges (a counter's
    per-interval deltas sum to the honest bucket total; averaging them is
    meaningless) so callers can treat every tier uniformly. A ``"stitched"``
    result concatenates rows oldest-first, so ``ts`` is still monotonic even
    though the row shapes differ between the rollup and raw segments.
    """

    tier: str
    rows: list[dict[str, Any]] = field(default_factory=list)

    def rate(self) -> list[dict[str, Any]]:
        """Per-second rate between consecutive samples, for **counter** series.

        A counter sample (raw ``value`` or a rollup bucket ``sum``) is a raw
        per-interval delta, not a rate (``netadmin.store.metrics`` documents the
        contract). This divides each row's delta by the *actual* elapsed seconds
        since the previous row -- not by an assumed cadence -- so a coalesced or
        gap-widened interval yields the correct rate instead of an inflated one.

        Returns ``[{"ts", "rate"}, ...]``. The first row has no predecessor and
        is omitted; rows with a non-positive elapsed time (duplicate or
        out-of-order ts) are skipped. Calling this on a gauge window is
        meaningless -- gauges are instantaneous, not accumulated -- and the caller
        is responsible for only invoking it on counter series.
        """
        out: list[dict[str, Any]] = []
        prev_ts: Optional[int] = None
        for row in self.rows:
            ts = int(row["ts"])
            # Rollup rows carry the bucket total in "sum"; raw rows carry the
            # per-interval delta in "value".
            delta = row["sum"] if "sum" in row else row.get("value")
            if prev_ts is not None and delta is not None:
                elapsed = ts - prev_ts
                if elapsed > 0:
                    out.append({"ts": ts, "rate": delta / elapsed})
            prev_ts = ts
        return out


@dataclass(frozen=True)
class IssueImpactMinutes:
    """What one issue cost, kept on its two axes and never collapsed to one.

    The two figures are different units and are deliberately not summable
    (Gitea #36):

    * ``client_fail_minutes`` / ``clients`` -- the client-experience axis.
      Minutes real clients spent below a service level, plus how many distinct
      clients those minutes belong to. The count leads: harm is "how many
      clients, for how long", and a bare minute total hides whether it was one
      client for an hour or sixty clients for a minute.
    * ``infra_down_minutes`` -- the device axis. Minutes the AP, switch or
      gateway itself was down. Nobody lived through these as a client.

    A caller that wants "total impact" does not get one. There is no such
    number: the two axes measure different populations over the same window.
    """

    client_fail_minutes: float = 0.0
    clients: int = 0
    infra_down_minutes: float = 0.0


class Repository:
    """SQL-facing data access for the whole netadmin core."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        site_id: str = "default",
        retention_raw_days: int = 30,
        retention_hourly_days: int = 548,  # ~18 months
        counter_max_gap_s: int = 150,
    ) -> None:
        self._conn = conn
        self.site_id = site_id
        self.retention_raw_days = retention_raw_days
        self.retention_hourly_days = retention_hourly_days
        # Largest spacing (seconds) between two consecutive counter readings that
        # still yields a real per-interval delta. Beyond it a poll was missed, so
        # emitting ``value - prev`` would fold the whole gap's accumulation into
        # one oversized sample; instead the series re-seeds (see record_samples).
        # Default ~2.5x the 60 s primary device/client cadence; collectors with a
        # coarser counter cadence pass ``max_gap_s`` to record_samples.
        self.counter_max_gap_s = counter_max_gap_s
        # (entity_id, metric) -> series_id
        self._series_cache: dict[tuple[int, str], int] = {}
        # series_id -> metric name, for kind-aware rollup reads (counter vs gauge)
        self._series_metric_cache: dict[int, str] = {}
        # series_id -> (last cumulative counter reading, its ts) for delta
        # computation. In-memory by design: on process restart the first reading
        # per counter series re-seeds the baseline and emits no delta. One
        # interval of loss on restart is acceptable and recovered by backfill.
        self._counter_last: dict[int, tuple[float, int]] = {}

    # ------------------------------------------------------------------ #
    # Construction helpers
    # ------------------------------------------------------------------ #

    @classmethod
    def open(
        cls,
        db_path: Union[str, Path],
        *,
        site_id: str = "default",
        busy_timeout_ms: int = 5000,
        migrate: bool = True,
        retention_raw_days: int = 30,
        retention_hourly_days: int = 548,
        counter_max_gap_s: int = 150,
        read_only: bool = False,
    ) -> "Repository":
        """Open (and by default migrate) a database, returning a repository.

        ``read_only=True`` opens the file through SQLite's ``mode=ro`` URI with
        ``PRAGMA query_only=ON`` and **forces** ``migrate=False`` -- a read-only
        connection cannot apply a migration, and silently trying would fail
        mid-startup. This is the mode the MCP server uses to read a store the
        daemon owns (``docs/MCP_SERVER.md`` section 1); every write method on the
        returned repository raises ``sqlite3.OperationalError`` rather than
        relying on callers to behave.
        """
        conn = _db.connect(db_path, busy_timeout_ms=busy_timeout_ms, read_only=read_only)
        if migrate and not read_only:
            _db.apply_migrations(conn)
        return cls(
            conn,
            site_id=site_id,
            retention_raw_days=retention_raw_days,
            retention_hourly_days=retention_hourly_days,
            counter_max_gap_s=counter_max_gap_s,
        )

    @property
    def connection(self) -> sqlite3.Connection:
        """The underlying connection (for tests and advanced callers)."""
        return self._conn

    @property
    def db_file(self) -> str:
        """The database file this repository's connection has open.

        For work that must open its own connection to the same store, such as an
        analysis pass in a worker process (a connection cannot be shared across
        threads or processes). Raises when the store has no file (an in-memory
        database), because a second connection could not reach the same data.
        """
        for row in self._conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main" and row[2]:
                return str(row[2])
        raise RuntimeError("the store has no database file; a second connection cannot reach it")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Repository":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # Transaction plumbing
    # ------------------------------------------------------------------ #

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """Open a write transaction, or ride the one already open.

        Lets a coarse method (``record_samples``) wrap several finer writes in a
        single ``BEGIN IMMEDIATE`` without those writes trying to nest their own.
        """
        if self._conn.in_transaction:
            yield self._conn
        else:
            with _db.begin_immediate(self._conn):
                yield self._conn

    @contextmanager
    def transaction(self) -> Iterator["Repository"]:
        """Public cycle-spanning write transaction (ARCHITECTURE.md section 4).

        "One poll cycle = one transaction." Wrapping several repository calls in
        this context opens a single ``BEGIN IMMEDIATE`` up front; every inner
        write (``upsert_entity``, ``sync_entity_state``, ``record_samples`` and
        its rollups, ...) rides that transaction via :meth:`_write` instead of
        committing on its own, so a cycle commits its inventory, state changes,
        samples and rollups atomically or not at all.

        Rides an already-open transaction (idempotent nesting). Callers must do
        their controller I/O *before* entering this block -- holding the write
        lock across a network round-trip would stall every other writer -- and
        should keep ``record_samples`` the last write in the block: its own
        in-memory counter/series-cache rollback only fires when it raises, so a
        rollback triggered by a later statement would leave those caches ahead of
        the committed rows.
        """
        if self._conn.in_transaction:
            yield self
        else:
            with _db.begin_immediate(self._conn):
                yield self

    # ------------------------------------------------------------------ #
    # Inventory: entities + discrete state history
    # ------------------------------------------------------------------ #

    def upsert_entity(self, entity: Entity, *, ts: Optional[int] = None) -> int:
        """Insert or update an entity by (site_id, entity_type, native_id).

        Sets ``entity.entity_id`` and returns it. ``first_seen_ts`` is preserved
        across updates; ``last_seen_ts`` advances to ``ts``.
        """
        ts = _now() if ts is None else ts
        site = entity.site_id or self.site_id
        etype = (
            entity.entity_type.value
            if isinstance(entity.entity_type, EntityType)
            else str(entity.entity_type)
        )
        meta_json = json.dumps(entity.meta or {}, sort_keys=True)

        with self._write() as conn:
            row = conn.execute(
                "SELECT entity_id FROM entities "
                "WHERE site_id=? AND entity_type=? AND native_id=?",
                (site, etype, entity.native_id),
            ).fetchone()
            if row is not None:
                entity_id = int(row["entity_id"])
                conn.execute(
                    "UPDATE entities SET parent_id=?, name=?, model=?, meta=?, last_seen_ts=? "
                    "WHERE entity_id=?",
                    (entity.parent_id, entity.name, entity.model, meta_json, ts, entity_id),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO entities "
                    "(site_id, entity_type, native_id, parent_id, name, model, "
                    " first_seen_ts, last_seen_ts, meta) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        site,
                        etype,
                        entity.native_id,
                        entity.parent_id,
                        entity.name,
                        entity.model,
                        entity.first_seen_ts or ts,
                        ts,
                        meta_json,
                    ),
                )
                entity_id = int(cur.lastrowid)

        entity.entity_id = entity_id
        entity.site_id = site
        return entity_id

    def get_entity(self, entity_id: int) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM entities WHERE entity_id=?", (entity_id,)
        ).fetchone()

    def find_entity(
        self, entity_type: Union[EntityType, str], native_id: str, *, site_id: Optional[str] = None
    ) -> Optional[sqlite3.Row]:
        site = site_id or self.site_id
        etype = entity_type.value if isinstance(entity_type, EntityType) else str(entity_type)
        return self._conn.execute(
            "SELECT * FROM entities WHERE site_id=? AND entity_type=? AND native_id=?",
            (site, etype, native_id),
        ).fetchone()

    def list_entities(
        self, entity_type: Optional[Union[EntityType, str]] = None, *, site_id: Optional[str] = None
    ) -> list[sqlite3.Row]:
        site = site_id or self.site_id
        if entity_type is None:
            return self._conn.execute(
                "SELECT * FROM entities WHERE site_id=? ORDER BY entity_id", (site,)
            ).fetchall()
        etype = entity_type.value if isinstance(entity_type, EntityType) else str(entity_type)
        return self._conn.execute(
            "SELECT * FROM entities WHERE site_id=? AND entity_type=? ORDER BY entity_id",
            (site, etype),
        ).fetchall()

    def current_state(self, entity_id: int, attr: str) -> Optional[str]:
        """Latest recorded value of a tracked attribute, or None if never seen."""
        row = self._conn.execute(
            "SELECT new_value FROM state_changes WHERE entity_id=? AND attr=? "
            "ORDER BY ts DESC, id DESC LIMIT 1",
            (entity_id, attr),
        ).fetchone()
        return None if row is None else row["new_value"]

    def record_state_change(
        self, entity_id: int, attr: str, new_value: Optional[str], ts: Optional[int] = None
    ) -> bool:
        """Record a discrete state change **only if the value actually changed**.

        Compares ``new_value`` against the last recorded value for
        ``(entity_id, attr)``. Returns True when a row was written, False when
        the value was unchanged (no-op). ``new_value`` is coerced to ``str`` so
        callers can pass ints/bools (link speed, up/down) directly.
        """
        ts = _now() if ts is None else ts
        normalized = None if new_value is None else str(new_value)
        with self._write() as conn:
            prev = conn.execute(
                "SELECT new_value FROM state_changes WHERE entity_id=? AND attr=? "
                "ORDER BY ts DESC, id DESC LIMIT 1",
                (entity_id, attr),
            ).fetchone()
            prev_value = None if prev is None else prev["new_value"]
            if prev is not None and prev_value == normalized:
                return False
            conn.execute(
                "INSERT INTO state_changes (entity_id, attr, old_value, new_value, ts) "
                "VALUES (?,?,?,?,?)",
                (entity_id, attr, prev_value, normalized, ts),
            )
            return True

    def sync_entity_state(
        self, entity_id: int, attrs: dict[str, Any], ts: Optional[int] = None
    ) -> list[str]:
        """Apply many tracked attributes at once; return the ones that changed."""
        ts = _now() if ts is None else ts
        changed: list[str] = []
        with self._write():
            for attr, value in attrs.items():
                if self.record_state_change(entity_id, attr, value, ts=ts):
                    changed.append(attr)
        return changed

    def state_history(
        self, entity_id: int, attr: Optional[str] = None, *, limit: int = 100
    ) -> list[sqlite3.Row]:
        if attr is None:
            return self._conn.execute(
                "SELECT * FROM state_changes WHERE entity_id=? ORDER BY ts DESC, id DESC LIMIT ?",
                (entity_id, limit),
            ).fetchall()
        return self._conn.execute(
            "SELECT * FROM state_changes WHERE entity_id=? AND attr=? "
            "ORDER BY ts DESC, id DESC LIMIT ?",
            (entity_id, attr, limit),
        ).fetchall()

    def list_state_changes(
        self,
        start_ts: int,
        end_ts: int,
        *,
        entity_id: Optional[int] = None,
        attr: Optional[str] = None,
        limit: int = 200,
    ) -> list[sqlite3.Row]:
        """Every tracked-attribute change in ``[start_ts, end_ts)``, newest first.

        :meth:`state_history` answers "what did *this* entity do"; this answers
        "what changed on the network at all" -- the site-wide firmware / channel /
        link-speed / up-down timeline the MCP server's ``netadmin_what_changed``
        tool renders next to the fix ledger (``docs/MCP_SERVER.md`` section 2).
        Optional ``entity_id`` / ``attr`` narrow it; ``limit`` is a hard cap so a
        wide window on a churny site cannot ship an unbounded result.

        The site-wide form scans by ``ts`` rather than riding
        ``idx_state_entity_ts`` (which leads with ``entity_id``). That is
        deliberate and cheap: ``state_changes`` only gains a row when a value
        *actually* changes, and ``prune`` trims it on the raw-retention schedule,
        so the table stays small by construction.
        """
        clauses = ["ts>=?", "ts<?"]
        params: list[Any] = [int(start_ts), int(end_ts)]
        if entity_id is not None:
            clauses.append("entity_id=?")
            params.append(int(entity_id))
        if attr is not None:
            clauses.append("attr=?")
            params.append(attr)
        params.append(max(1, int(limit)))
        where = " AND ".join(clauses)
        return self._conn.execute(
            f"SELECT * FROM state_changes WHERE {where} ORDER BY ts DESC, id DESC LIMIT ?",
            params,
        ).fetchall()

    # ------------------------------------------------------------------ #
    # Series interning
    # ------------------------------------------------------------------ #

    def intern_series(self, entity_id: int, metric: str, unit: Optional[str] = None) -> int:
        """Return the series_id for ``(entity_id, metric)``, creating it once.

        Cached in memory; a cache hit does zero SQL. First miss does a SELECT,
        then an INSERT if still absent. Runs in autocommit when called on its own
        and rides any open transaction otherwise.
        """
        key = (entity_id, metric)
        cached = self._series_cache.get(key)
        if cached is not None:
            return cached

        row = self._conn.execute(
            "SELECT series_id FROM series WHERE entity_id=? AND metric=?",
            (entity_id, metric),
        ).fetchone()
        if row is not None:
            series_id = int(row["series_id"])
        else:
            cur = self._conn.execute(
                "INSERT INTO series (entity_id, metric, unit) VALUES (?,?,?)",
                (entity_id, metric, unit),
            )
            series_id = int(cur.lastrowid)

        self._series_cache[key] = series_id
        return series_id

    def get_series(self, entity_id: int, metric: str) -> Optional[int]:
        """series_id for an existing series, or None. Does not create."""
        key = (entity_id, metric)
        if key in self._series_cache:
            return self._series_cache[key]
        row = self._conn.execute(
            "SELECT series_id FROM series WHERE entity_id=? AND metric=?",
            (entity_id, metric),
        ).fetchone()
        if row is None:
            return None
        series_id = int(row["series_id"])
        self._series_cache[key] = series_id
        return series_id

    def _series_metric(self, series_id: int) -> Optional[str]:
        """Metric name for a series_id (cached), or None if the series is unknown.

        Used by :meth:`read_rollup` to decide, from the metric registry, whether
        a bucket's headline ``value`` should be its ``sum`` (counters) or ``avg``
        (gauges).
        """
        cached = self._series_metric_cache.get(series_id)
        if cached is not None:
            return cached
        row = self._conn.execute(
            "SELECT metric FROM series WHERE series_id=?", (series_id,)
        ).fetchone()
        if row is None:
            return None
        metric = str(row["metric"])
        self._series_metric_cache[series_id] = metric
        return metric

    # ------------------------------------------------------------------ #
    # Samples: raw + counter deltas + rollups (all one transaction)
    # ------------------------------------------------------------------ #

    def record_samples(
        self, readings: Iterable[SampleReading], *, max_gap_s: Optional[int] = None
    ) -> int:
        """Ingest a batch of readings; return the count of raw rows written.

        For each reading:

        - **Gauge**: stored verbatim.
        - **Counter**: stored as the delta from the previous reading of the same
          series. A negative delta means the counter reset (device reboot); the
          new cumulative value is then stored as the delta (``treat as
          new_value``). The very first reading of a counter series only seeds the
          baseline and writes no row. If more than ``max_gap_s`` seconds elapsed
          since that series' previous reading (a missed poll), the series
          **re-seeds** just like a first reading and writes no row, rather than
          emitting one gap-spanning delta that would poison the hour/day rollups
          and the baselines built from them.

        ``max_gap_s`` defaults to :attr:`counter_max_gap_s`; a collector polling a
        counter on a coarser cadence passes its own (``~2x`` the poll interval).

        Every raw row written also upserts its hourly and daily rollup rows
        (n/min/max/avg/sum/last) **inside the same transaction**, so a poll cycle
        never leaves raw and rolled-up data inconsistent. Duplicate
        ``(series_id, ts)`` rows are ignored and do not double-count rollups.
        """
        gap_limit = self.counter_max_gap_s if max_gap_s is None else max_gap_s
        readings = list(readings)
        if not readings:
            return 0

        written = 0
        # In-memory state (series cache, counter baselines) is mutated inside the
        # write transaction below; if that transaction rolls back, the DB is
        # reverted but Python memory is not. Track what we touch so we can undo
        # it on failure and keep the cache/baselines consistent with the store.
        new_cache_keys: list[tuple[int, str]] = []
        counter_backup: dict[int, Optional[tuple[float, int]]] = {}
        try:
            # One poll cycle = one transaction (ARCHITECTURE.md section 4). Series
            # interning rides the *same* BEGIN IMMEDIATE as the sample + rollup
            # writes -- not separate autocommit INSERTs -- so a new series and the
            # samples that reference it commit or roll back atomically.
            with self._write() as conn:
                series_ids: list[int] = []
                for reading in readings:
                    key = (reading.entity_id, reading.metric)
                    if key not in self._series_cache:
                        new_cache_keys.append(key)
                    series_ids.append(
                        self.intern_series(reading.entity_id, reading.metric, reading.unit)
                    )

                for reading, series_id in zip(readings, series_ids):
                    kind = reading.kind or metric_kind(reading.metric)
                    if kind is MetricKind.COUNTER:
                        if series_id not in counter_backup:
                            counter_backup[series_id] = self._counter_last.get(series_id)
                        prev = self._counter_last.get(series_id)
                        self._counter_last[series_id] = (reading.value, reading.ts)
                        if prev is None:
                            continue  # seed baseline only
                        prev_value, prev_ts = prev
                        if gap_limit > 0 and (reading.ts - prev_ts) > gap_limit:
                            # Missed poll(s): re-seed instead of emitting a
                            # gap-spanning delta that would bake into the rollups.
                            continue
                        delta = reading.value - prev_value
                        if delta < 0:  # counter reset -> treat new cumulative as the delta
                            delta = reading.value
                        store_value = float(delta)
                    else:
                        store_value = float(reading.value)

                    if self._insert_raw(conn, series_id, reading.ts, store_value):
                        self._upsert_rollup(
                            conn, "samples_hourly", series_id, _hour_bucket(reading.ts), store_value
                        )
                        self._upsert_rollup(
                            conn, "samples_daily", series_id, _day_bucket(reading.ts), store_value
                        )
                        written += 1
        except BaseException:
            # The transaction rolled back: undo the in-memory mutations so the
            # cache never points at a series_id that no longer exists and a
            # counter baseline never reflects an un-stored reading.
            for key in new_cache_keys:
                self._series_cache.pop(key, None)
            for series_id, prev in counter_backup.items():
                if prev is None:
                    self._counter_last.pop(series_id, None)
                else:
                    self._counter_last[series_id] = prev
            raise
        return written

    @staticmethod
    def _insert_raw(conn: sqlite3.Connection, series_id: int, ts: int, value: float) -> bool:
        """Insert a raw sample; return True if inserted, False if a dup was ignored."""
        cur = conn.execute(
            "INSERT OR IGNORE INTO samples (series_id, ts, value) VALUES (?,?,?)",
            (series_id, ts, value),
        )
        return cur.rowcount > 0

    @staticmethod
    def _upsert_rollup(
        conn: sqlite3.Connection, table: str, series_id: int, bucket_ts: int, value: float
    ) -> None:
        """Fold one value into a rollup bucket (n/min/max/avg/sum/last).

        ``avg`` is recomputed as ``(sum + value) / (n + 1)`` from the pre-update
        row so it stays exact without a second pass. ``last`` is set to the new
        value: ingest is forward in time, so the most recently folded value is
        the latest.
        """
        conn.execute(
            f"INSERT INTO {table} (series_id, bucket_ts, n, min, max, avg, sum, last) "
            "VALUES (?, ?, 1, ?, ?, ?, ?, ?) "
            "ON CONFLICT(series_id, bucket_ts) DO UPDATE SET "
            "  n = n + 1, "
            "  min = MIN(min, excluded.min), "
            "  max = MAX(max, excluded.max), "
            "  sum = sum + excluded.sum, "
            "  avg = (sum + excluded.sum) / (n + 1), "
            "  last = excluded.last",
            (series_id, bucket_ts, value, value, value, value, value),
        )

    # ------------------------------------------------------------------ #
    # Windowed reads
    # ------------------------------------------------------------------ #

    def read_raw(self, series_id: int, start_ts: int, end_ts: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT ts, value FROM samples WHERE series_id=? AND ts>=? AND ts<? ORDER BY ts",
            (series_id, start_ts, end_ts),
        ).fetchall()
        return [{"ts": int(r["ts"]), "value": r["value"]} for r in rows]

    def max_sample_ts(
        self, entity_type: Union[EntityType, str], *, site_id: Optional[str] = None
    ) -> Optional[int]:
        """Newest raw-sample ts across all series of one entity type, or None.

        The startup/incremental backfill (ARCHITECTURE.md 5.3) needs the last
        stored sample ts per report *scope* to compute the gap it must refill.
        A report scope maps to an entity type (ap->AP, user->CLIENT, gw->GATEWAY),
        so this collapses ``entities -> series -> samples`` to the single MAX(ts)
        the backfiller keys off. Returns None when the type has no samples yet
        (a fresh install -> pull the full retained history).
        """
        site = site_id or self.site_id
        etype = entity_type.value if isinstance(entity_type, EntityType) else str(entity_type)
        row = self._conn.execute(
            "SELECT MAX(s.ts) AS m FROM samples s "
            "JOIN series se ON se.series_id = s.series_id "
            "JOIN entities e ON e.entity_id = se.entity_id "
            "WHERE e.site_id=? AND e.entity_type=?",
            (site, etype),
        ).fetchone()
        return None if row is None or row["m"] is None else int(row["m"])

    def max_sample_ts_for_metrics(
        self,
        entity_type: Union[EntityType, str],
        metrics: Sequence[str],
        *,
        site_id: Optional[str] = None,
    ) -> Optional[int]:
        """Newest raw-sample ts across the given metrics of one entity type.

        Unlike :meth:`max_sample_ts` (which collapses *every* series of a type to
        one MAX), this restricts to a named metric set, so the report backfill can
        anchor its gap on the report-only series that have no live source
        (``rx_bytes``/``tx_bytes`` on the ap/user entity, ``wan_*``/``lan_*`` bytes
        on the gateway). Anchoring on the whole entity type instead would read the
        live 60 s cpu/rssi series and see the report gap as permanently closed
        (ARCHITECTURE.md 5.3). Returns None when none of the metrics has a sample
        yet (a fresh install -> pull the full retained history).
        """
        metric_list = list(metrics)
        if not metric_list:
            return None
        site = site_id or self.site_id
        etype = entity_type.value if isinstance(entity_type, EntityType) else str(entity_type)
        placeholders = ",".join("?" for _ in metric_list)
        row = self._conn.execute(
            "SELECT MAX(s.ts) AS m FROM samples s "
            "JOIN series se ON se.series_id = s.series_id "
            "JOIN entities e ON e.entity_id = se.entity_id "
            f"WHERE e.site_id=? AND e.entity_type=? AND se.metric IN ({placeholders})",
            (site, etype, *metric_list),
        ).fetchone()
        return None if row is None or row["m"] is None else int(row["m"])

    def read_rollup(
        self, series_id: int, tier: str, start_ts: int, end_ts: int
    ) -> list[dict[str, Any]]:
        """Read hourly or daily rollup buckets in ``[start_ts, end_ts)``.

        The headline ``value`` alias is **metric-kind-aware** (ARCHITECTURE.md
        section 4): a counter series stores per-interval deltas, whose honest
        bucket aggregate is the total (``sum``) -- averaging deltas is
        meaningless. Gauge series alias ``value`` to ``avg`` as before. The full
        ``n/min/max/avg/sum/last`` columns are always present so a caller that
        wants a different aggregate has it.
        """
        table = {"hourly": "samples_hourly", "daily": "samples_daily"}[tier]
        metric = self._series_metric(series_id)
        is_counter = metric is not None and metric_kind(metric) is MetricKind.COUNTER
        value_col = "sum" if is_counter else "avg"
        rows = self._conn.execute(
            f"SELECT bucket_ts, n, min, max, avg, sum, last FROM {table} "
            "WHERE series_id=? AND bucket_ts>=? AND bucket_ts<? ORDER BY bucket_ts",
            (series_id, start_ts, end_ts),
        ).fetchall()
        return [
            {
                "ts": int(r["bucket_ts"]),
                "n": int(r["n"]),
                "min": r["min"],
                "max": r["max"],
                "avg": r["avg"],
                "sum": r["sum"],
                "last": r["last"],
                "value": r[value_col],
            }
            for r in rows
        ]

    def read_window(
        self, series_id: int, start_ts: int, end_ts: int, *, now: Optional[int] = None
    ) -> WindowResult:
        """Serve a window from the finest tier whose data still exists, stitching
        across a retention boundary the window straddles.

        Each portion of ``[start_ts, end_ts)`` is served from the finest tier
        that still retains it: raw for the last 30 days, hourly for the last 18
        months, daily forever. A window entirely inside one tier returns that
        tier verbatim. A window that *straddles* a boundary -- e.g. it starts 45
        days ago (raw already pruned there) and ends now -- is **stitched**: the
        old portion comes from the coarser rollup and the recent portion from raw,
        rather than silently serving the whole span as coarse rollup and throwing
        away the fine detail that still exists for the recent part. Rows are
        concatenated oldest-first so ``ts`` stays monotonic; ``tier`` is the
        single tier when only one was used, else ``"stitched"``.
        """
        now = _now() if now is None else now
        # Rollups are addressed by bucket *start*, so a seam inside a bucket
        # cannot safely split ownership.  Give that whole bucket to the
        # coarser tier and start the finer tier at its next bucket edge.  prune()
        # uses these same edges, keeping retained rows and read selection in
        # lockstep.
        raw_floor = _next_bucket(now - self.retention_raw_days * DAY_SECONDS, HOUR_SECONDS)
        hourly_floor = _next_bucket(now - self.retention_hourly_days * DAY_SECONDS, DAY_SECONDS)

        rows: list[dict[str, Any]] = []
        tiers_used: list[str] = []

        # Oldest first: daily (pre-hourly-retention), then hourly, then raw.
        daily_hi = min(end_ts, hourly_floor)
        if start_ts < daily_hi:
            daily_rows = self.read_rollup(series_id, "daily", start_ts, daily_hi)
            if daily_rows:
                tiers_used.append("daily")
            rows.extend(daily_rows)

        hourly_lo = max(start_ts, hourly_floor)
        hourly_hi = min(end_ts, raw_floor)
        if hourly_lo < hourly_hi:
            hourly_rows = self.read_rollup(series_id, "hourly", hourly_lo, hourly_hi)
            if hourly_rows:
                tiers_used.append("hourly")
            rows.extend(hourly_rows)

        raw_lo = max(start_ts, raw_floor)
        if raw_lo < end_ts:
            raw_rows = self.read_raw(series_id, raw_lo, end_ts)
            if raw_rows:
                tiers_used.append("raw")
            rows.extend(raw_rows)

        # Which tiers the window *spans*, independent of whether each held rows,
        # so an empty stitched window still reports the boundary it crossed and a
        # single-tier window keeps its plain tier label for callers that branch on
        # it. Boundaries touched, not rows returned, define the tier.
        spanned: list[str] = []
        if start_ts < min(end_ts, hourly_floor):
            spanned.append("daily")
        if max(start_ts, hourly_floor) < min(end_ts, raw_floor):
            spanned.append("hourly")
        if max(start_ts, raw_floor) < end_ts:
            spanned.append("raw")

        if len(spanned) == 1:
            return WindowResult(spanned[0], rows)
        if not spanned:
            # Degenerate/empty window: fall back to the finest tier by start.
            tier = (
                "raw"
                if start_ts >= raw_floor
                else "hourly"
                if start_ts >= hourly_floor
                else "daily"
            )
            return WindowResult(tier, rows)
        return WindowResult("stitched", rows)

    # ------------------------------------------------------------------ #
    # Events (deduped on native controller event id)
    # ------------------------------------------------------------------ #

    def record_event(
        self,
        *,
        ts: int,
        key: str,
        entity_id: Optional[int] = None,
        related_entity_id: Optional[int] = None,
        native_id: Optional[str] = None,
        msg: Optional[str] = None,
        data: Optional[dict[str, Any]] = None,
    ) -> Optional[int]:
        """Insert one event, deduping on ``native_id`` when present.

        Returns the new row id, or None if an event with the same ``native_id``
        already exists. Events with no ``native_id`` are always inserted (the WS
        stream sometimes lacks one; those cannot be deduped by id).
        """
        data_json = json.dumps(data or {}, sort_keys=True)
        with self._write() as conn:
            if native_id is not None:
                exists = conn.execute(
                    "SELECT 1 FROM events WHERE native_id=? LIMIT 1", (native_id,)
                ).fetchone()
                if exists is not None:
                    return None
            cur = conn.execute(
                "INSERT INTO events (ts, key, entity_id, related_entity_id, native_id, msg, data) "
                "VALUES (?,?,?,?,?,?,?)",
                (ts, key, entity_id, related_entity_id, native_id, msg, data_json),
            )
            return int(cur.lastrowid)

    def record_events(self, events: Sequence[dict[str, Any]]) -> int:
        """Insert a batch of event dicts (same keys as :meth:`record_event`).

        Returns the number actually inserted (deduped ones are skipped). The
        whole batch is one transaction.
        """
        inserted = 0
        with self._write():
            for ev in events:
                if self.record_event(**ev) is not None:
                    inserted += 1
        return inserted

    # C7: Event ingestion needs to dedupe a replay without freezing the first
    # (possibly pre-inventory) NULL entity reference forever.  This is separate
    # from record_events because other event producers retain its insert-only
    # dedupe contract.
    def record_events_enriching_entities(self, events: Sequence[dict[str, Any]]) -> int:
        """Insert events, filling missing entity references on a duplicate.

        A controller event can arrive before the inventory poll that discovers
        its client/AP.  The later stat/event copy has the same native id but can
        resolve that entity.  Dedupe must preserve one event row *and* accept
        that strictly-more-complete information.
        """
        inserted = 0
        with self._write() as conn:
            for ev in events:
                native_id = ev.get("native_id")
                if native_id is not None:
                    existing = conn.execute(
                        "SELECT id, entity_id, related_entity_id FROM events "
                        "WHERE native_id=? LIMIT 1",
                        (native_id,),
                    ).fetchone()
                    if existing is not None:
                        if (existing["entity_id"] is None and ev.get("entity_id") is not None) or (
                            existing["related_entity_id"] is None
                            and ev.get("related_entity_id") is not None
                        ):
                            conn.execute(
                                "UPDATE events SET "
                                "entity_id=COALESCE(entity_id, ?), "
                                "related_entity_id=COALESCE(related_entity_id, ?) "
                                "WHERE id=?",
                                (ev.get("entity_id"), ev.get("related_entity_id"), existing["id"]),
                            )
                        continue
                data_json = json.dumps(ev.get("data") or {}, sort_keys=True)
                conn.execute(
                    "INSERT INTO events (ts, key, entity_id, related_entity_id, native_id, msg, data) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        ev["ts"],
                        ev["key"],
                        ev.get("entity_id"),
                        ev.get("related_entity_id"),
                        native_id,
                        ev.get("msg"),
                        data_json,
                    ),
                )
                inserted += 1
        return inserted

    # C7: the event listener periodically replays these rows through its
    # normalizer after inventory discovers their MACs.  The selection must return
    # only *repairable* rows -- and "repairable" means the payload actually
    # carries an identity that could fill the missing reference.  Two earlier,
    # looser filters both starved newer history:
    #   * a bare ``entity_id IS NULL OR related_entity_id IS NULL`` also matches
    #     ordinary AP / switch / gateway events, whose scope has NO related entity
    #     at all; and
    #   * even ``related_entity_id IS NULL AND en.entity_type='client'`` still
    #     matches client events whose payload names NO from-AP/switch -- there is
    #     nothing to resolve from, so they can NEVER resolve, yet being oldest they
    #     permanently fill the ``LIMIT`` window and starve later, genuinely
    #     repairable rows (the P2 starvation bug).
    # The fix makes fair progress by parking rows with no resolvable identity: a
    # row is selected only when the payload names a candidate MAC for the column
    # that is still NULL.  Concretely a row is repairable when either:
    #   * ``entity_id IS NULL`` AND the payload carries a primary MAC
    #     (``user``/``client``/``ap``/``sw``/``gw``) that could resolve to the
    #     primary entity once inventory catches up; or
    #   * ``related_entity_id IS NULL`` AND the resolved primary is a CLIENT AND
    #     the payload carries a from-AP / switch MAC (``ap_from``/``ap``/``sw``).
    # A pending row whose named MAC is not yet in inventory is still selected (its
    # identity exists in the payload and may resolve later); only rows that name no
    # identity for their missing column are parked, so they cannot crowd out
    # repairable rows.  Device-scoped events with a resolved primary and a NULL
    # related name no related identity and are likewise excluded -- terminal, not
    # pending.  The payload keys are the controller's own event fields (``ap``,
    # ``ap_from``, ``user``, ...), the same ones the normalizer resolves from, so
    # this parks by identity presence rather than guessing from a denormalized
    # column.
    #
    # P2 fair progress. The eligibility predicate above still admits a row whose
    # named MAC is present in the payload but NOT YET in inventory -- a legitimate
    # "pending from-AP" that may resolve later. But a flood of such rows, being
    # oldest, still fills the oldest-first ``LIMIT`` window on every pass and
    # starves a newer row whose MAC *is* already in inventory (0 repairs, newer
    # ref left NULL). Two mechanisms make progress fair without losing a genuine
    # pending row:
    #   1. RESOLVABILITY PREFERENCE. Each candidate MAC is joined to ``entities``
    #      (by site + type, exactly as the normalizer's ``find_entity`` resolves),
    #      yielding a ``resolvable`` flag: 1 when a currently-NULL reference could
    #      be filled *this pass* because its MAC is already in inventory. Rows are
    #      ordered ``resolvable DESC`` first, so a resolvable newer row is never
    #      blocked behind any number of not-yet-resolvable older ones. The moment a
    #      pending row's AP appears it becomes resolvable and floats to the front
    #      -- so a real pending row still resolves within one further pass
    #      (requirement 2), regardless of how long it waited.
    #   2. BOUNDED RETRY. ``reconcile_attempts`` (migration 0013) counts passes
    #      that selected a row without filling it. A still-unresolvable row is held
    #      out of the window once it crosses ``_EVENT_RECONCILE_MAX_ATTEMPTS`` --
    #      ``resolvable = 1 OR attempts < cap`` -- so a MAC that NEVER appears stops
    #      consuming the LIMIT forever. Parking is not terminal: the ``resolvable``
    #      disjunct re-admits the row unconditionally the pass its AP shows up, so a
    #      long-delayed pending row is never lost. The counter is bumped by the
    #      reconcile caller via :meth:`bump_event_reconcile_attempts` (a write path;
    #      the selection itself issues no write, so it is safe read-only).
    # Both the attempt column and the candidate joins degrade safely: on a database
    # not yet migrated to 0013 the counter reads as a constant 0 (every row under
    # cap), leaving the resolvability preference -- the actual anti-starvation fix
    # -- fully in force. No DDL is issued on this read path.
    def unresolved_events(self, *, limit: int = 500) -> list[sqlite3.Row]:
        # Read path degrades safely: on a database whose ``events`` table is
        # absent (dropped, or a query-only replica that never provisioned it) the
        # reconcile selection returns nothing rather than raising OperationalError
        # ("no such table"). ``_column_exists`` below already tolerates a missing
        # column, but a missing TABLE would still blow up the main SELECT; guard it
        # here so the whole read degrades to empty (no DDL, safe read-only).
        if not self._table_exists("events"):
            return []
        attempts = (
            "ev.reconcile_attempts" if self._column_exists("events", "reconcile_attempts") else "0"
        )
        site = self.site_id

        # resolvable: a currently-NULL reference the normalizer could fill this
        # pass because the payload's named MAC is already an entity. It must mirror
        # EventNormalizer._entities routing EXACTLY -- including its single-winner
        # PRECEDENCE -- not merely "some candidate MAC exists". The normalizer picks
        # ONE source per column and does not fall back if that source's MAC is
        # absent from inventory, so a predicate that flags a row resolvable because
        # a DIFFERENT (never-consulted) MAC exists produces a false "resolvable"
        # that resolves nothing yet floats to the head of the LIMIT window forever,
        # starving genuinely-repairable newer rows (P2 finding #9).
        #
        # Precedence, from _entities:
        #   * primary (entity_id): user/client -> ap -> sw -> gw; first present
        #     field wins and the row resolves iff THAT field's MAC is in inventory.
        #   * related (related_entity_id), client-scoped only:
        #       - roam key ("Roam" in key): related_mac = ap_from OR ap, resolved
        #         as an AP (never a switch);
        #       - otherwise: if ``ap`` present -> AP(ap); elif ``sw`` present ->
        #         SWITCH(sw). ``ap`` present but not yet in inventory does NOT fall
        #         through to ``sw`` -- so a row whose only in-inventory MAC is its
        #         switch, while it names an (absent) ap, is NOT resolvable.
        #
        # D3 (empty-string-as-absent): the normalizer tests each MAC field for
        # PYTHON TRUTHINESS (``if ap_mac:`` / ``if not mac``), so an EMPTY STRING is
        # treated as ABSENT -- ap="" is SKIPPED and precedence falls through to sw.
        # A bare ``json_extract(...) IS NOT NULL`` disagrees: json_extract of a key
        # whose value is "" returns the empty string, which is NOT NULL, so the SQL
        # would treat an empty ap as PRESENT, pick the (never-resolvable) ap branch,
        # and PARK a row the normalizer would have resolved via its switch. Every
        # candidate MAC is therefore read through ``NULLIF(x, '')`` so an empty
        # string collapses to NULL/absent EXACTLY as the normalizer sees it (a
        # missing key already yields NULL, so both map to absent identically). The
        # normalizer does NOT strip whitespace -- ``" "`` is truthy in Python -- so
        # this deliberately does NOT ``TRIM``: whitespace-only stays PRESENT on both
        # sides, keeping the two predicates byte-for-byte aligned.
        def _mac(path: str) -> str:
            return f"NULLIF(json_extract(ev.data,'{path}'),'')"

        # D3b (falsy-non-string-as-absent): the roam normalizer routes
        # ``related_mac = ap_from or ap_mac`` -- Python truthiness. A NON-STRING
        # falsy ``ap_from`` (``False``, ``0``, ``[]``) is absent and precedence
        # falls back to ``ap``; only a NON-EMPTY STRING mac counts as a usable
        # ap_from. Plain ``_mac`` (``NULLIF(...,'')``) only collapses the EMPTY
        # STRING: a JSON ``false``/``0``/``[]`` survives it as present-and-
        # unresolvable, so the SQL would COALESCE to that falsy value (never a real
        # native_id), never resolve via ap, and PARK the row forever -- while the
        # normalizer attributed it to ``ap``. So ap_from is read as present ONLY
        # when it is a JSON string (``json_type='text'``) that is non-empty; any
        # non-string (json boolean/integer/array) or empty ap_from is ABSENT and
        # the resolver falls back to ``ap``, byte-identical to the normalizer.
        def _str_mac(path: str) -> str:
            return (
                f"CASE WHEN json_type(ev.data,'{path}')='text' "
                f"THEN NULLIF(json_extract(ev.data,'{path}'),'') END"
            )

        user_or_client = f"COALESCE({_mac('$.user')}, {_mac('$.client')})"
        ap_from_or_ap = f"COALESCE({_str_mac('$.ap_from')}, {_mac('$.ap')})"

        # Finding #4 (STP routing): a port-scoped switch event (e.g.
        # EVT_SW_StpPortBlocking) does NOT resolve to the SWITCH. The normalizer
        # (EventNormalizer._entities) attributes it to the PORT entity, native_id
        # "<sw_mac>:<port_idx>" (mapping.py's port key), whenever the event's key is
        # in _PORT_SCOPED_SW_EVENT_KEYS AND a port index is present -- otherwise to
        # the SWITCH. The resolvability predicate must consult that SAME entity, or a
        # port-not-yet-present STP row is (wrongly) called resolvable because the
        # switch exists, floats to the head of the LIMIT window on the strength of a
        # resolution that never happens, and starves genuinely-repairable newer rows.
        #
        # The port set is imported from the normalizer itself (single source of
        # truth -- no drift). The import is lazy: netadmin.ingest.events imports
        # Repository, so a module-level import here would be circular.
        from netadmin.ingest.events import _MAX_PORT_INDEX, _PORT_SCOPED_SW_EVENT_KEYS

        port_keys_sql = ",".join(
            "'" + k.replace("'", "''") + "'" for k in sorted(_PORT_SCOPED_SW_EVENT_KEYS)
        )
        # #4/#w15a-4: mirror the normalizer's port-index handling EXACTLY. The
        # normalizer reads ``$.port`` then falls back to ``$.port_idx``, and treats the
        # chosen value as a port index ONLY when it is a genuine ``int`` and NOT a
        # ``bool`` -- a ``bool`` (``port: true``) is NOT a port-scoped event and routes
        # to the SWITCH. SQL must agree byte-for-byte or a bool/garbage port desyncs
        # the two native_ids (Python ``str(True)`` -> ``"<sw>:True"`` vs SQLite bool
        # coercion -> ``"<sw>:1"``), leaving a row falsely "resolvable" that never fills
        # and starves newer events. So:
        #   * choose the SAME source the normalizer chooses -- ``$.port`` when present
        #     (JSON non-null, matching Python's ``is None`` test), else ``$.port_idx``;
        #     do NOT COALESCE past a present-but-non-integer ``$.port`` (the normalizer
        #     stops at ``$.port`` once it is present), and
        #   * accept it ONLY when its ``json_type`` is ``'integer'`` -- a JSON boolean
        #     is ``json_type`` ``'true'``/``'false'`` (never ``'integer'``), a string is
        #     ``'text'``, a float ``'real'``: all reject to NULL, exactly as the
        #     normalizer coerces them to ``None`` and routes to the switch.
        # For an ACCEPTED integer, ``json_extract`` renders it identically to Python's
        # ``str(int)`` (``0`` -> ``"0"``, ``5`` -> ``"5"``), so the concatenated port
        # native_id is byte-identical on both sides. A rejected value yields NULL, so
        # the resolvability CASE falls to the switch branch (``port_idx IS NOT NULL``
        # is false), matching the normalizer.
        # #w16a-5: accept the integer ONLY when it is also within the sane port
        # range [0, _MAX_PORT_INDEX], mirroring the normalizer. An integer outside
        # SQLite's signed-64-bit range is rendered by ``json_extract`` as a FLOAT
        # (json_type still reports 'integer'), so ``json_type='integer'`` alone
        # would accept it and build "<sw>:9.2...e+18" while the normalizer builds
        # the full-decimal id -- a permanent native_id desync. The extracted value
        # for such an integer is > _MAX_PORT_INDEX, so the BETWEEN bound rejects it
        # to NULL and it routes to the switch, exactly as the normalizer does.
        port_hi = int(_MAX_PORT_INDEX)
        port_idx = (
            "CASE"
            "  WHEN json_extract(ev.data,'$.port') IS NOT NULL"
            "    THEN CASE WHEN json_type(ev.data,'$.port')='integer'"
            f"              AND json_extract(ev.data,'$.port') BETWEEN 0 AND {port_hi}"
            "              THEN json_extract(ev.data,'$.port') END"
            "  ELSE CASE WHEN json_type(ev.data,'$.port_idx')='integer'"
            f"            AND json_extract(ev.data,'$.port_idx') BETWEEN 0 AND {port_hi}"
            "            THEN json_extract(ev.data,'$.port_idx') END"
            " END"
        )
        # native_id the normalizer builds for the port: "<sw_mac>:<port_idx>". The
        # switch MAC is non-empty here (this expression is only consulted under the
        # sw-present branch), so _mac('$.sw') equals the raw value the normalizer used.
        port_nid = f"({_mac('$.sw')} || ':' || {port_idx})"

        resolvable = (
            "CASE"
            # primary reference fillable
            "  WHEN ev.entity_id IS NULL AND ("
            "    CASE"
            f"      WHEN {user_or_client} IS NOT NULL"
            "        THEN ecli.entity_id IS NOT NULL"
            f"      WHEN {_mac('$.ap')} IS NOT NULL"
            "        THEN eap.entity_id IS NOT NULL"
            f"      WHEN {_mac('$.sw')} IS NOT NULL"
            # A port-scoped switch event resolves on the PORT entity, not the
            # switch; a plain switch-scoped event (e.g. EVT_SW_PoeOverload) still
            # resolves on the switch. Mirror the normalizer's per-key branch.
            "        THEN CASE"
            f"          WHEN ev.key IN ({port_keys_sql}) AND {port_idx} IS NOT NULL"
            "            THEN eport.entity_id IS NOT NULL"
            "          ELSE esw.entity_id IS NOT NULL"
            "        END"
            f"      WHEN {_mac('$.gw')} IS NOT NULL"
            "        THEN egw.entity_id IS NOT NULL"
            "      ELSE 0"
            "    END) THEN 1"
            # related (from-AP / switch) reference fillable -- client-scoped only,
            # mirroring the normalizer's per-key precedence rather than OR-ing every
            # candidate. A row is resolvable ONLY when the SPECIFIC MAC the
            # normalizer would consult for this NULL column is already in inventory.
            "  WHEN ev.related_entity_id IS NULL"
            f"   AND {user_or_client} IS NOT NULL"
            "    THEN CASE"
            "      WHEN ev.key LIKE '%Roam%'"
            "        THEN (CASE WHEN eapf.entity_id IS NOT NULL THEN 1 ELSE 0 END)"
            f"      WHEN {_mac('$.ap')} IS NOT NULL"
            "        THEN (CASE WHEN eap.entity_id IS NOT NULL THEN 1 ELSE 0 END)"
            f"      WHEN {_mac('$.sw')} IS NOT NULL"
            "        THEN (CASE WHEN esw.entity_id IS NOT NULL THEN 1 ELSE 0 END)"
            "      ELSE 0"
            "    END"
            "  ELSE 0 END"
        )
        sql = (
            "WITH cand AS ("
            "  SELECT ev.id AS id, ev.data AS data, ev.ts AS ts,"
            f"        {attempts} AS attempts,"
            f"        ({resolvable}) AS resolvable"
            "  FROM events ev"
            "  LEFT JOIN entities en ON en.entity_id = ev.entity_id"
            "  LEFT JOIN entities ecli ON ecli.site_id=? AND ecli.entity_type='client'"
            f"       AND ecli.native_id = {user_or_client}"
            "  LEFT JOIN entities eap ON eap.site_id=? AND eap.entity_type='ap'"
            f"       AND eap.native_id = {_mac('$.ap')}"
            "  LEFT JOIN entities esw ON esw.site_id=? AND esw.entity_type='switch'"
            f"       AND esw.native_id = {_mac('$.sw')}"
            "  LEFT JOIN entities egw ON egw.site_id=? AND egw.entity_type='gateway'"
            f"       AND egw.native_id = {_mac('$.gw')}"
            "  LEFT JOIN entities eapf ON eapf.site_id=? AND eapf.entity_type='ap'"
            f"       AND eapf.native_id = {ap_from_or_ap}"
            # The PORT a port-scoped switch event resolves to (finding #4).
            "  LEFT JOIN entities eport ON eport.site_id=? AND eport.entity_type='port'"
            f"       AND eport.native_id = {port_nid}"
            "  WHERE (ev.entity_id IS NULL AND ("
            f"          {_mac('$.user')}   IS NOT NULL"
            f"       OR {_mac('$.client')} IS NOT NULL"
            f"       OR {_mac('$.ap')}     IS NOT NULL"
            f"       OR {_mac('$.sw')}     IS NOT NULL"
            f"       OR {_mac('$.gw')}     IS NOT NULL))"
            "     OR (ev.related_entity_id IS NULL AND en.entity_type = 'client' AND ("
            f"          {_mac('$.ap_from')} IS NOT NULL"
            f"       OR {_mac('$.ap')}      IS NOT NULL"
            f"       OR {_mac('$.sw')}      IS NOT NULL))"
            ") "
            "SELECT id, data FROM cand "
            "WHERE resolvable = 1 OR attempts < ? "
            "ORDER BY resolvable DESC, ts, id LIMIT ?"
        )
        return self._conn.execute(
            sql,
            # 6 site binds: ecli, eap, esw, egw, eapf, eport (in FROM order).
            (site, site, site, site, site, site, _EVENT_RECONCILE_MAX_ATTEMPTS, max(1, limit)),
        ).fetchall()

    # P2 fair progress: record that a reconcile pass selected these events but did
    # not fill them, so a permanently-unresolvable "pending from-AP" is eventually
    # parked out of the oldest-first LIMIT window (see :meth:`unresolved_events`).
    # This is the WRITE half of the bounded-retry mechanism; the selection read
    # never writes, so it stays safe on a read-only connection. A no-op when the
    # 0013 column is absent (older schema) -- the resolvability preference alone
    # still prevents starvation there.
    def bump_event_reconcile_attempts(self, event_ids: Sequence[int]) -> int:
        if not event_ids:
            return 0
        if not self._column_exists("events", "reconcile_attempts"):
            return 0
        with self._write() as conn:
            placeholders = ",".join("?" for _ in event_ids)
            cur = conn.execute(
                "UPDATE events SET reconcile_attempts = reconcile_attempts + 1 "
                f"WHERE id IN ({placeholders})",
                tuple(int(i) for i in event_ids),
            )
            return cur.rowcount

    # C7: fill only absent references; an event's original attribution is never
    # overwritten by a later, potentially less-specific controller payload.
    #
    # The return value must be an HONEST enrichment signal: True only when a
    # previously-NULL column was actually filled with a non-NULL value.  The WHERE
    # therefore matches a NULL column only when the *offered* value for it is
    # non-NULL -- otherwise a row whose ``related_entity_id`` stays NULL (offered
    # None) would still match ``related_entity_id IS NULL``, report ``rowcount>0``,
    # and be counted as a repair though COALESCE changed nothing.  That double
    # counted every re-attempted-but-unresolvable row on every pass (the P2
    # dishonest-count bug).  Now rowcount>0 iff at least one column was enriched.
    def fill_event_entity_refs(
        self, event_id: int, *, entity_id: Optional[int], related_entity_id: Optional[int]
    ) -> bool:
        if entity_id is None and related_entity_id is None:
            return False
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE events SET entity_id=COALESCE(entity_id, ?), "
                "related_entity_id=COALESCE(related_entity_id, ?) "
                "WHERE id=? AND ("
                "     (entity_id IS NULL AND ? IS NOT NULL) "
                "  OR (related_entity_id IS NULL AND ? IS NOT NULL))",
                (entity_id, related_entity_id, event_id, entity_id, related_entity_id),
            )
            return cur.rowcount > 0

    def _column_exists(self, table: str, column: str) -> bool:
        """True when ``table`` has a column named ``column``.

        Like :meth:`_table_exists`, this is a read-path probe: it lets a query
        that wants a column added by a later migration degrade gracefully (fall
        back to a constant) when run against a database not yet migrated to that
        version, instead of raising ``no such column``. It issues no DDL, so it
        is safe on a read-only connection.
        """
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(str(r["name"]) == column for r in rows)

    def _table_exists(self, name: str) -> bool:
        """True when ``name`` is a real table in this database.

        A read path must never issue DDL: on a read-only connection (or a reader
        replica) ``CREATE TABLE IF NOT EXISTS`` raises ``OperationalError`` even
        though it would be a no-op. Readers consult this instead so a missing
        table degrades to an empty/unknown result rather than raising.
        """
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1", (name,)
        ).fetchone()
        return row is not None

    # C3/C4: completed controller-history coverage is distinct from the newest
    # live arrival/sample.  The ``ingest_coverage`` table is created by migration
    # 0011; this writer-side ensure remains as a belt-and-braces guard on the
    # WRITE connection only (never on a read path -- see :meth:`_table_exists`).
    def _ensure_ingest_coverage(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ingest_coverage ("
            "kind TEXT NOT NULL, scope TEXT NOT NULL, interval TEXT NOT NULL, "
            "start_ts INTEGER NOT NULL, end_ts INTEGER NOT NULL, "
            "status TEXT NOT NULL, detail TEXT, updated_ts INTEGER NOT NULL, "
            "PRIMARY KEY (kind, scope, interval, start_ts, end_ts))"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ingest_coverage_lookup "
            "ON ingest_coverage(kind, scope, interval, status, start_ts, end_ts)"
        )

    # C3/C4: record the exact history interval only after its GET completed.
    def record_ingest_coverage(
        self,
        *,
        kind: str,
        scope: str,
        interval: str,
        start_ts: int,
        end_ts: int,
        status: str,
        detail: Optional[str] = None,
    ) -> None:
        if end_ts <= start_ts:
            return
        with self._write() as conn:
            self._ensure_ingest_coverage(conn)
            conn.execute(
                "INSERT INTO ingest_coverage "
                "(kind, scope, interval, start_ts, end_ts, status, detail, updated_ts) "
                "VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(kind, scope, interval, start_ts, end_ts) DO UPDATE SET "
                "status=excluded.status, detail=excluded.detail, updated_ts=excluded.updated_ts",
                (kind, scope, interval, start_ts, end_ts, status, detail, _now()),
            )
            if status == "complete":
                self._reconcile_holes_covered_by_complete(
                    conn,
                    kind=kind,
                    scope=scope,
                    interval=interval,
                    start_ts=start_ts,
                    end_ts=end_ts,
                )

    # CURSOR STRANDING (#w19a): a successful read that COVERS a previously-failed
    # /partial hole must RECONCILE that hole, or the completion cursor
    # (:meth:`latest_ingest_coverage_end`, capped at the earliest still-retryable
    # hole) stays pinned at the hole's start FOREVER even after the gap is fully
    # covered. When a later read records a COMPLETE span whose start/end differ
    # from the failed row's (a wider/overlapping window -> a DIFFERENT primary
    # key), the ``ON CONFLICT`` upsert above never touches the old failed row, so
    # it survives and keeps pinning the cursor. This retires every failed/partial
    # row the complete span fully SUBSUMES, and split-first-retires a partially
    # overlapped one down to only its still-uncovered remainder(s) -- mirroring the
    # backfill split/retire discipline (see ingest/backfill.py Finding #7/#3), so
    # the contiguous-complete cursor advances the instant a hole is actually
    # covered while a genuinely still-open hole is preserved and still caps it.
    @staticmethod
    def _reconcile_holes_covered_by_complete(
        conn: sqlite3.Connection,
        *,
        kind: str,
        scope: str,
        interval: str,
        start_ts: int,
        end_ts: int,
    ) -> None:
        holes = conn.execute(
            "SELECT start_ts, end_ts, status, detail FROM ingest_coverage "
            "WHERE kind=? AND scope=? AND interval=? "
            "AND status IN ('failed','partial') AND end_ts>? AND start_ts<?",
            (kind, scope, interval, start_ts, end_ts),
        ).fetchall()
        for h in holes:
            h_lo, h_hi = int(h["start_ts"]), int(h["end_ts"])
            h_status, h_detail = str(h["status"]), h["detail"]
            # Split-first: re-record the uncovered remainder(s) before retiring the
            # original, so a crash between the two never erases a still-open hole.
            # The covered middle [max(h_lo,start_ts), min(h_hi,end_ts)] is dropped.
            if h_lo < start_ts:
                conn.execute(
                    "INSERT INTO ingest_coverage "
                    "(kind, scope, interval, start_ts, end_ts, status, detail, updated_ts) "
                    "VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(kind, scope, interval, start_ts, end_ts) DO UPDATE SET "
                    "status=excluded.status, detail=excluded.detail, updated_ts=excluded.updated_ts",
                    (kind, scope, interval, h_lo, min(h_hi, start_ts), h_status, h_detail, _now()),
                )
            if h_hi > end_ts:
                conn.execute(
                    "INSERT INTO ingest_coverage "
                    "(kind, scope, interval, start_ts, end_ts, status, detail, updated_ts) "
                    "VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(kind, scope, interval, start_ts, end_ts) DO UPDATE SET "
                    "status=excluded.status, detail=excluded.detail, updated_ts=excluded.updated_ts",
                    (kind, scope, interval, max(h_lo, end_ts), h_hi, h_status, h_detail, _now()),
                )
            conn.execute(
                "DELETE FROM ingest_coverage WHERE kind=? AND scope=? AND interval=? "
                "AND start_ts=? AND end_ts=?",
                (kind, scope, interval, h_lo, h_hi),
            )

    # Finding #7: retire (delete) one coverage row by its exact primary key.
    # When retention clips a failed interval, the retryable window gets a NEW
    # start_ts and therefore a NEW primary key (kind, scope, interval, start_ts,
    # end_ts); the original failed row cannot be updated in place (its start_ts
    # no longer matches) and would otherwise survive as a stale 'failed' hole
    # that regenerates redundant retries forever. The caller splits it: the
    # pre-clip portion is recorded 'unrecoverable' and this drops the original
    # row so nothing beside the new complete/failed clipped row keeps re-firing.
    def retire_ingest_coverage(
        self, *, kind: str, scope: str, interval: str, start_ts: int, end_ts: int
    ) -> None:
        with self._write() as conn:
            self._ensure_ingest_coverage(conn)
            conn.execute(
                "DELETE FROM ingest_coverage WHERE kind=? AND scope=? AND interval=? "
                "AND start_ts=? AND end_ts=?",
                (kind, scope, interval, start_ts, end_ts),
            )

    # C4: failed report chunks remain first-class holes and are retried even
    # after a later successful chunk advances sample timestamps.
    #
    # #w18a-3: a 'partial' window (some rows dropped as unusable/unresolved --
    # backfill.py, or catch-up #w16a-4) is ALSO a retryable hole, not a settled
    # window. It must be re-fetched exactly like a 'failed' one so that once the
    # missing device/data becomes available a re-fetch can complete it; otherwise a
    # partial recorded before a later 'complete' chunk is stranded forever (the
    # retry scan skipped it and the completion cursor advanced past it). Both
    # retryable statuses are returned here; 'unrecoverable' (terminal) is not.
    def failed_ingest_coverage(
        self, *, kind: str, scope: str, interval: Optional[str] = None
    ) -> list[sqlite3.Row]:
        if not self._table_exists("ingest_coverage"):
            return []
        clauses = ["kind=?", "scope=?", "status IN ('failed','partial')"]
        params: list[Any] = [kind, scope]
        if interval is not None:
            clauses.append("interval=?")
            params.append(interval)
        return self._conn.execute(
            "SELECT * FROM ingest_coverage WHERE "
            + " AND ".join(clauses)
            + " ORDER BY start_ts, end_ts",
            params,
        ).fetchall()

    # C4: this is a coverage cursor, never a proxy derived from samples.
    #
    # #w18a-3: the cursor is the end of the contiguous COMPLETE prefix, NOT
    # MAX(complete). A later 'complete' chunk must NOT bury an earlier retryable
    # hole ('failed' or 'partial'): if it did, the production cursor would advance
    # past the hole and the next sweep would only fetch newer intervals, stranding
    # the hole forever. So the cursor may not advance past the earliest retryable
    # hole -- history is "completely read up to T" only through the complete (or
    # permanently-'unrecoverable') prefix that precedes every still-retryable hole.
    # 'unrecoverable' is terminal (the span is genuinely gone), so it does NOT block
    # the cursor -- otherwise it would freeze forever on lost history and re-fetch
    # everything after it every cycle (round-11/12 semantics preserved).
    def latest_ingest_coverage_end(self, *, kind: str, scope: str) -> Optional[int]:
        if not self._table_exists("ingest_coverage"):
            return None
        hole = self._conn.execute(
            "SELECT MIN(start_ts) AS s FROM ingest_coverage "
            "WHERE kind=? AND scope=? AND status IN ('failed','partial')",
            (kind, scope),
        ).fetchone()
        hole_start = None if hole is None or hole["s"] is None else int(hole["s"])
        if hole_start is None:
            row = self._conn.execute(
                "SELECT MAX(end_ts) AS end_ts FROM ingest_coverage "
                "WHERE kind=? AND scope=? AND status='complete'",
                (kind, scope),
            ).fetchone()
            return None if row is None or row["end_ts"] is None else int(row["end_ts"])
        # A retryable hole exists: credit only 'complete' coverage that begins
        # before it, and never report a cursor past the hole's own start.
        row = self._conn.execute(
            "SELECT MAX(end_ts) AS end_ts FROM ingest_coverage "
            "WHERE kind=? AND scope=? AND status='complete' AND start_ts<?",
            (kind, scope, hole_start),
        ).fetchone()
        end = None if row is None or row["end_ts"] is None else int(row["end_ts"])
        if end is None:
            return None
        return min(end, hole_start)

    # B4 (positive-liveness redesign): spans the WS event feed was actually
    # observing, derived from ``job='ws'`` liveness HEARTBEATS in ``poll_runs``
    # (:meth:`record_ws_heartbeat`) -- NOT from ``connected``/``disconnected``
    # transition rows. Each heartbeat is positive proof the feed was connected and
    # draining at that instant; two consecutive beats no further apart than
    # ``_WS_HEARTBEAT_MAX_GAP_S`` bridge the span between them into continuous
    # coverage. This is robust where the old close-event reconstruction was not:
    # a normal shutdown, task cancellation, crash, or failed disconnect-write
    # simply STOPS the beats, so coverage ends at the last heartbeat and never
    # runs through ``end_ts`` on a still-open ``connected`` row (the over-credit
    # that false-cleared issues after restart). A feed that is stuck / not
    # draining likewise emits no beats and leaves a real hole. A single lone beat
    # credits nothing (zero-width) -- coverage needs a sustained, chained run. A
    # heartbeat up to one max-gap before the window bridges into it, so a window
    # entered mid-run starts covered.
    def _ws_observed_intervals(self, start_ts: int, end_ts: int) -> list[tuple[int, int]]:
        lower = start_ts - _WS_HEARTBEAT_MAX_GAP_S
        rows = self._conn.execute(
            "SELECT ts, rowid FROM poll_runs "
            "WHERE job='ws' AND source='live' AND error=? AND ts>=? AND ts<? "
            "ORDER BY ts, rowid",
            (_WS_HEARTBEAT_LABEL, lower, end_ts),
        ).fetchall()
        # #w16a-1 / #w17a-1: recorded WS disconnect transitions in the same span. A
        # disconnect that lands between two heartbeats severs their chain even when
        # they are within the cadence bridge -- the feed was down, so that span is a
        # real hole, not continuous observation. Timestamps are integer-second, so a
        # disconnect frequently SHARES a heartbeat's second; the earlier
        # strictly-between test (a < ts < b) silently ignored those same-second
        # disconnects and let the bridge span a real outage. The sever test is now
        # the CLOSED interval [beat_i, beat_{i+1}] and ties are broken by poll_runs
        # ``rowid`` (insertion order): a disconnect recorded in the same second as,
        # but AFTER, a beat orders after that beat and severs the NEXT bridge, so
        # coverage ends at that beat. Endpoints are (ts, rowid) tuples throughout so
        # the ordering is total and deterministic.
        placeholders = ",".join("?" for _ in _WS_DISCONNECT_LABELS)
        disc_rows = self._conn.execute(
            "SELECT ts, rowid FROM poll_runs "
            f"WHERE job='ws' AND source='live' AND error IN ({placeholders}) "
            "AND ts>=? AND ts<? ORDER BY ts, rowid",
            (*_WS_DISCONNECT_LABELS, lower, end_ts),
        ).fetchall()
        disconnects = [(int(r["ts"]), int(r["rowid"])) for r in disc_rows]

        def _disconnect_between(a: tuple[int, int], b: tuple[int, int]) -> bool:
            # A recorded disconnect whose (ts, rowid) lands in the CLOSED interval
            # [a, b] -- including one sharing either beat's integer second, ordered
            # deterministically by rowid -- means the feed went down between (or
            # exactly at) these two beats, so the covered run must break here.
            i = bisect.bisect_left(disconnects, a)
            return i < len(disconnects) and disconnects[i] <= b

        intervals: list[tuple[int, int]] = []
        run_start: Optional[int] = None
        prev: Optional[tuple[int, int]] = None
        for row in rows:
            key = (int(row["ts"]), int(row["rowid"]))
            ts = key[0]
            if prev is None:
                run_start = ts
            elif ts - prev[0] <= _WS_HEARTBEAT_MAX_GAP_S and not _disconnect_between(prev, key):
                pass  # same continuous run of liveness
            else:
                # Either the cadence gap is too large OR a disconnect was recorded
                # between the two beats: close the run at ``prev`` and start anew.
                assert run_start is not None
                if prev[0] > run_start:
                    intervals.append((run_start, prev[0]))
                run_start = ts
            prev = key
        if prev is not None and run_start is not None and prev[0] > run_start:
            intervals.append((run_start, prev[0]))
        return intervals

    # B4: event-source observation coverage as a fraction of a detector window.
    # Two honest signals are unioned: (1) completed controller-history reads the
    # event catch-up records (``ingest_coverage`` kind='event_history'), and (2)
    # the WS feed's own liveness-heartbeat intervals (see
    # :meth:`_ws_observed_intervals`).  This is NEVER inferred from the presence
    # or absence of event rows (that exact conflation is the B4 false-clear bug):
    # a broken feed stops advancing BOTH signals, so a detector window drifts past
    # the last covered slice and the fraction falls. Read-only: it issues no DDL,
    # so it is safe on a read-only connection, and tolerates the coverage table
    # being absent (returns only the WS-derived coverage) rather than raising.
    def observed_event_coverage(
        self,
        start_ts: int,
        end_ts: int,
        *,
        kind: str = "event_history",
        scope: str = "site",
    ) -> float:
        """Fraction in ``[0, 1]`` of ``[start_ts, end_ts)`` the event source was
        observed for.

        Completed history-read intervals and live WS-connected intervals are
        merged (overlaps counted once, clipped to the window) so double-counting
        cannot push the fraction over 1.0. Returns ``0.0`` for a non-positive
        window or when nothing was observed, which a detector treats as an
        event-feed gap -> UNKNOWN.
        """
        if end_ts <= start_ts:
            return 0.0
        segments: list[tuple[int, int]] = []
        # (1) Completed controller-history reads (may be absent on a fresh /
        # WS-only store, or if the table has not been migrated in yet).
        if self._table_exists("ingest_coverage"):
            for row in self._conn.execute(
                "SELECT start_ts, end_ts FROM ingest_coverage "
                "WHERE kind=? AND scope=? AND status='complete' "
                "AND end_ts>? AND start_ts<? ORDER BY start_ts, end_ts",
                (kind, scope, start_ts, end_ts),
            ).fetchall():
                seg_start = max(int(row["start_ts"]), start_ts)
                seg_end = min(int(row["end_ts"]), end_ts)
                if seg_end > seg_start:
                    segments.append((seg_start, seg_end))
        # (2) Live WS liveness-heartbeat observation (the healthy WS-only signal).
        for seg_start, seg_end in self._ws_observed_intervals(start_ts, end_ts):
            seg_start = max(seg_start, start_ts)
            seg_end = min(seg_end, end_ts)
            if seg_end > seg_start:
                segments.append((seg_start, seg_end))
        if not segments:
            return 0.0
        segments.sort()
        covered = 0
        merged_start, merged_end = segments[0]
        for seg_start, seg_end in segments[1:]:
            if seg_start <= merged_end:
                if seg_end > merged_end:
                    merged_end = seg_end
            else:
                covered += merged_end - merged_start
                merged_start, merged_end = seg_start, seg_end
        covered += merged_end - merged_start
        return min(1.0, covered / (end_ts - start_ts))

    def read_events(
        self,
        start_ts: int,
        end_ts: int,
        *,
        entity_id: Optional[int] = None,
        key: Optional[str] = None,
    ) -> list[sqlite3.Row]:
        clauses = ["ts>=?", "ts<?"]
        params: list[Any] = [start_ts, end_ts]
        if entity_id is not None:
            clauses.append("entity_id=?")
            params.append(entity_id)
        if key is not None:
            clauses.append("key=?")
            params.append(key)
        where = " AND ".join(clauses)
        return self._conn.execute(
            f"SELECT * FROM events WHERE {where} ORDER BY ts", params
        ).fetchall()

    def max_event_ts(self) -> Optional[int]:
        """Timestamp (epoch s) of the most recent stored event, or None if empty.

        The catch-up cursor (``events.catchup_events``) reads this instead of
        loading the whole events table just to inspect the last ts. ``MAX(ts)``
        is answered from ``idx_events_ts`` without materializing any rows.
        """
        row = self._conn.execute("SELECT MAX(ts) AS m FROM events").fetchone()
        return None if row is None or row["m"] is None else int(row["m"])

    # ------------------------------------------------------------------ #
    # Collector accounting + coverage
    # ------------------------------------------------------------------ #

    def record_poll_run(
        self,
        *,
        job: str,
        ok: bool,
        ts: Optional[int] = None,
        duration_ms: Optional[int] = None,
        error: Optional[str] = None,
        source: str = "live",
    ) -> None:
        """Record one collector cycle outcome (the source of truth for gaps)."""
        ts = _now() if ts is None else ts
        with self._write() as conn:
            conn.execute(
                "INSERT INTO poll_runs (ts, job, ok, duration_ms, error, source) "
                "VALUES (?,?,?,?,?,?)",
                (ts, job, 1 if ok else 0, duration_ms, error, source),
            )

    def record_ws_heartbeat(self, *, ts: Optional[int] = None) -> None:
        """Record one WS-event-feed liveness heartbeat (B4 positive liveness).

        Written by the live WS consumer every time it is CONNECTED and has just
        successfully drained (or found empty) its batch -- positive proof the
        event feed was observing at ``ts``. It lands as an ordinary successful
        ``job='ws'`` ``poll_runs`` row (``error='heartbeat'``, ``ok=1``), which
        serves two purposes at once: :meth:`observed_event_coverage` credits only
        spans carrying heartbeats (so a still-open ``connected`` interval can
        never over-credit past the last beat), and, being a fresh *successful* ws
        row, it clears any trailing storage-failure in the health accounting once
        flushing recovers. A shutdown, crash, or failed close simply stops the
        beats -- there is no close row for coverage to depend on.
        """
        self.record_poll_run(job="ws", ok=True, ts=ts, error=_WS_HEARTBEAT_LABEL, source="live")

    def record_ws_break(self, *, ts: Optional[int] = None) -> None:
        """Record a WS coverage BREAK across a span of UNUSABLE events (#w18a-2).

        Written by the live WS consumer when it drained a tick during which one or
        more events were structurally UNUSABLE -- a disconnect frame with no usable
        timestamp, or a parser-surfaced event-frame row lacking ``key``/``_id``
        (#w18a-4). The socket never dropped, so no ``disconnected`` row exists, yet
        the span was NOT a fully-observed, cleanly-draining one: usable events may
        have been discarded alongside the unusable ones. Merely suppressing one
        positive-liveness beat leaves the next clean beat ~2s later within the
        cadence bridge, so :meth:`_ws_observed_intervals` would BRIDGE the drop span
        and over-credit coverage. Instead this lands a durable ``job='ws'`` break
        row (``error='unusable'``, ``ok=0``) that the interval builder treats as a
        disconnect: it SEVERS the heartbeat chain, so coverage ends at the last
        clean beat before the drops and only resumes at the first clean beat after a
        subsequent CLEAN drain -- reusing the disconnect-severing machinery rather
        than a parallel path.
        """
        self.record_poll_run(job="ws", ok=False, ts=ts, error=_WS_UNUSABLE_LABEL, source="live")

    def read_poll_runs(
        self, job: str, start_ts: int, end_ts: int, *, ok_only: bool = False
    ) -> list[sqlite3.Row]:
        clause = "AND ok=1" if ok_only else ""
        return self._conn.execute(
            f"SELECT * FROM poll_runs WHERE job=? AND ts>=? AND ts<? {clause} ORDER BY ts",
            (job, start_ts, end_ts),
        ).fetchall()

    # CLI doctor: enumerate the jobs actually represented in the local store.
    def list_poll_jobs(self) -> list[str]:
        """Distinct recorded poll job names, in stable order."""
        rows = self._conn.execute("SELECT DISTINCT job FROM poll_runs ORDER BY job").fetchall()
        return [str(row["job"]) for row in rows]

    def expected_coverage(
        self,
        job: str,
        start_ts: int,
        end_ts: int,
        interval_s: int,
        *,
        source: Optional[str] = "live",
    ) -> float:
        """Fraction of expected polls that actually succeeded in a window.

        Expected count is ``(end - start) / interval_s`` for a job that should
        run every ``interval_s`` seconds; observed is the number of *successful*
        ``poll_runs`` rows for that job in the window. Returns a value in
        ``[0.0, 1.0]`` (clamped). Detectors treat a window under 0.5 as UNKNOWN
        rather than OK -- a gap is measured here, never inferred from missing
        samples. Returns ``0.0`` for a non-positive window or interval.

        ``source`` defaults to ``"live"``: backfilled polls (``source='backfill'``)
        are coarser evidence than live collection and must **not** be counted as
        live coverage (ARCHITECTURE.md section 4: "detectors treat backfilled
        intervals as partial evidence"). Counting them as live would let a gap
        that backfill only partially reconstructed read as fully covered. Pass
        ``source=None`` to count every successful poll regardless of source, or
        an explicit source string to measure one tier; see
        :meth:`coverage_breakdown` for both at once.
        """
        if interval_s <= 0 or end_ts <= start_ts:
            return 0.0
        expected = (end_ts - start_ts) / interval_s
        if expected <= 0:
            return 0.0
        sql = "SELECT COUNT(*) AS c FROM poll_runs WHERE job=? AND ok=1 AND ts>=? AND ts<?"
        params: list[Any] = [job, start_ts, end_ts]
        if source is not None:
            sql += " AND source=?"
            params.append(source)
        row = self._conn.execute(sql, params).fetchone()
        observed = int(row["c"])
        return min(1.0, observed / expected)

    def coverage_breakdown(
        self, job: str, start_ts: int, end_ts: int, interval_s: int
    ) -> dict[str, float]:
        """Live, backfill, and total coverage fractions for a window, at once.

        Returns ``{"live", "backfill", "total"}``, each clamped to ``[0, 1]``.
        The live fraction is the one detectors gate on; ``backfill`` and ``total``
        let a caller see how much of a gap was reconstructed from controller
        history versus collected live, so backfilled evidence can be weighted
        down rather than trusted as if it were live.
        """
        return {
            "live": self.expected_coverage(job, start_ts, end_ts, interval_s, source="live"),
            "backfill": self.expected_coverage(
                job, start_ts, end_ts, interval_s, source="backfill"
            ),
            "total": self.expected_coverage(job, start_ts, end_ts, interval_s, source=None),
        }

    # ------------------------------------------------------------------ #
    # App metadata (generic key/value cache; migration 0007)
    # ------------------------------------------------------------------ #

    def get_app_meta(self, key: str) -> Optional[str]:
        """A cached value by key, or ``None`` if never set."""
        row = self._conn.execute("SELECT value FROM app_meta WHERE key=?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_app_meta(self, key: str, value: str) -> None:
        """Upsert one key/value pair (e.g. the self-update version-check cache)."""
        with self._write() as conn:
            conn.execute(
                "INSERT INTO app_meta (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # ------------------------------------------------------------------ #
    # Retention
    # ------------------------------------------------------------------ #

    def prune(
        self,
        *,
        now: Optional[int] = None,
        raw_before: Optional[int] = None,
        hourly_before: Optional[int] = None,
    ) -> dict[str, int]:
        """Nightly retention pass: drop everything past its tier's window.

        - ``samples`` (raw metrics), ``poll_runs``, ``events`` and
          ``state_changes`` are all **raw-tier** append-only logs: they share the
          30-day raw retention window. Without pruning them they grow without
          bound on a long-running install (``poll_runs`` alone gets one row per
          job per cadence, forever) -- the raw-tier evidence they hold is only
          needed while raw samples exist to correlate against.
        - ``samples_hourly`` keeps 18 months.
        - Daily rollups are kept forever (year-over-year comparisons).

        Cutoffs default to ``now`` minus the configured retention, but can be
        passed explicitly for tests. Returns a dict of deleted row counts per
        table. One transaction.
        """
        now = _now() if now is None else now
        raw_before = _next_bucket(
            now - self.retention_raw_days * DAY_SECONDS if raw_before is None else raw_before,
            HOUR_SECONDS,
        )
        hourly_before = _next_bucket(
            now - self.retention_hourly_days * DAY_SECONDS
            if hourly_before is None
            else hourly_before,
            DAY_SECONDS,
        )
        with self._write() as conn:
            raw_deleted = conn.execute("DELETE FROM samples WHERE ts < ?", (raw_before,)).rowcount
            hourly_deleted = conn.execute(
                "DELETE FROM samples_hourly WHERE bucket_ts < ?", (hourly_before,)
            ).rowcount
            poll_runs_deleted = conn.execute(
                "DELETE FROM poll_runs WHERE ts < ?", (raw_before,)
            ).rowcount
            events_deleted = conn.execute("DELETE FROM events WHERE ts < ?", (raw_before,)).rowcount
            # state_changes is pruned past the raw window too, but TWO rows per
            # (entity, attr) are always kept even when older than the window,
            # because both answer "what was the value at time T" for a T we still
            # serve:
            #
            #   * the *latest* row -- the current value current_state() reads back,
            #     so dropping it would erase the entity's present state (e.g. a
            #     firmware set once a year ago and never changed since).
            #   * the last row at or before the cutoff -- the value in effect
            #     *entering* the retained window. Without it, any consumer
            #     reconstructing a timeline sees an attribute that appears to
            #     spring into existence mid-window. A port that linked at 2500
            #     once, a year ago, and held it until last week records exactly
            #     one 2500 row, dated a year back: prune it and the whole retained
            #     window looks like the port has only ever run at its degraded
            #     speed. wired.bad_cable's observed-ceiling arm reads precisely
            #     this, and silently stops reporting without it.
            #
            # Both are one row per (entity, attr), so the bound stays trivial.
            state_changes_deleted = conn.execute(
                "DELETE FROM state_changes WHERE ts < ? AND id NOT IN ("
                "  SELECT MAX(id) FROM state_changes GROUP BY entity_id, attr"
                ") AND id NOT IN ("
                "  SELECT MAX(id) FROM state_changes WHERE ts < ? GROUP BY entity_id, attr"
                ")",
                (raw_before, raw_before),
            ).rowcount
        return {
            "raw": int(raw_deleted),
            "hourly": int(hourly_deleted),
            "poll_runs": int(poll_runs_deleted),
            "events": int(events_deleted),
            "state_changes": int(state_changes_deleted),
        }

    # ------------------------------------------------------------------ #
    # Issues + issue_events
    # ------------------------------------------------------------------ #

    def get_issue(self, issue_id: int) -> Optional[sqlite3.Row]:
        return self._conn.execute("SELECT * FROM issues WHERE id=?", (issue_id,)).fetchone()

    def get_open_issue(self, fingerprint: str) -> Optional[sqlite3.Row]:
        """The single non-resolved issue for a fingerprint, if any.

        The partial unique index ``idx_issues_open_fp`` guarantees at most one.
        """
        return self._conn.execute(
            "SELECT * FROM issues WHERE fingerprint=? AND state != 'resolved' LIMIT 1",
            (fingerprint,),
        ).fetchone()

    def get_recent_resolved_issue(
        self, fingerprint: str, resolved_since_ts: int
    ) -> Optional[sqlite3.Row]:
        """Most recently resolved issue for a fingerprint, resolved at or after
        ``resolved_since_ts`` (the reopen-window floor), or ``None``.

        Filtered and ordered in SQL against ``idx_issues_fp_resolved``
        (``fingerprint, resolved_ts``); the issue engine calls this on every
        new-fingerprint fire, so it must not load and scan the whole resolved
        history (which is never pruned).
        """
        return self._conn.execute(
            "SELECT * FROM issues "
            "WHERE fingerprint=? AND state='resolved' "
            "AND resolved_ts IS NOT NULL AND resolved_ts>=? "
            "ORDER BY resolved_ts DESC, id DESC LIMIT 1",
            (fingerprint, resolved_since_ts),
        ).fetchone()

    def insert_issue(
        self,
        *,
        fingerprint: str,
        detector_key: str,
        severity: str,
        state: str,
        first_seen_ts: int,
        last_seen_ts: int,
        title: str,
        entity_id: Optional[int] = None,
        evidence: Optional[dict[str, Any]] = None,
        clear_streak: int = 0,
        occurrences: int = 1,
        resolved_ts: Optional[int] = None,
        ack_ts: Optional[int] = None,
        snooze_until_ts: Optional[int] = None,
        suppressed_ts: Optional[int] = None,
        suppress_until_ts: Optional[int] = None,
        suppressed_severity: Optional[str] = None,
        fix_state: Optional[str] = None,
        reopened_from: Optional[int] = None,
    ) -> int:
        # NOT sort_keys: each detector writes its evidence dict in narrative order
        # (headline measurement, then its comparison, then supporting facts) and
        # the issue detail page renders it in that same order — alphabetising here
        # would silently throw that ordering away on every write.
        evidence_json = json.dumps(evidence or {})
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO issues "
                "(fingerprint, detector_key, entity_id, severity, state, first_seen_ts, "
                " last_seen_ts, resolved_ts, clear_streak, occurrences, ack_ts, "
                " snooze_until_ts, suppressed_ts, suppress_until_ts, suppressed_severity, "
                " title, evidence, fix_state, reopened_from) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    fingerprint,
                    detector_key,
                    entity_id,
                    severity,
                    state,
                    first_seen_ts,
                    last_seen_ts,
                    resolved_ts,
                    clear_streak,
                    occurrences,
                    ack_ts,
                    snooze_until_ts,
                    suppressed_ts,
                    suppress_until_ts,
                    suppressed_severity,
                    title,
                    evidence_json,
                    fix_state,
                    reopened_from,
                ),
            )
            return int(cur.lastrowid)

    _ISSUE_COLUMNS = frozenset(
        {
            "fingerprint",
            "detector_key",
            "entity_id",
            "severity",
            "state",
            "first_seen_ts",
            "last_seen_ts",
            "resolved_ts",
            "clear_streak",
            "occurrences",
            "ack_ts",
            "snooze_until_ts",
            "suppressed_ts",
            "suppress_until_ts",
            "suppressed_severity",
            "title",
            "evidence",
            "fix_state",
            "reopened_from",
        }
    )

    def update_issue(self, issue_id: int, **fields: Any) -> None:
        """Update named columns on an issue. ``evidence`` is JSON-encoded if a dict."""
        if not fields:
            return
        unknown = set(fields) - self._ISSUE_COLUMNS
        if unknown:
            raise ValueError(f"unknown issue column(s): {sorted(unknown)}")
        if isinstance(fields.get("evidence"), (dict, list)):
            # Preserve the detector's narrative key order (see insert_issue).
            fields["evidence"] = json.dumps(fields["evidence"])
        assignments = ", ".join(f"{col}=?" for col in fields)
        params = list(fields.values()) + [issue_id]
        with self._write() as conn:
            conn.execute(f"UPDATE issues SET {assignments} WHERE id=?", params)

    def delete_issue(self, issue_id: int) -> None:
        """Delete an issue and every row that references it, in one transaction.

        Used by the issue engine to discard an unconfirmed ``pending`` issue that
        clears before reaching M (section 7): deleting the row -- rather than
        resolving it -- keeps a later refire from reopening straight to active and
        skipping the M gate. SQL lives here, in the repository, by design (section
        4): callers reach this only through the ``delete_issue`` seam.

        Every table that carries a FK to ``issues(id)`` must be cleared first, or
        SQLite's (immediate) FK check aborts the whole delete. This bit us in
        production: the ``correlate`` job roots an **incident** on an issue while it
        is still pending, so when that issue later cleared unconfirmed the delete
        hit ``FOREIGN KEY constraint failed`` and took down the entire nightly
        detect pass (GitHub #34). ``delete_issue`` originally cleared only
        ``issue_events``; ``incidents`` (0004), ``investigations``, and ``changes``
        were added later and never joined the cascade. The semantics per child:

        * ``incidents`` this issue **roots**: the incident's identity is that root,
          so it goes too (its symptom members are freed, not deleted).
        * ``incident_members``: this issue's membership in any incident is dropped.
        * ``investigations``: an investigation of a discarded issue is moot.
        * ``changes``: a real applied-config audit record -- detached (its
          ``issue_id`` is nullable by design), not deleted.
        * ``issues.reopened_from``: a later issue's lineage pointer back to this one
          is nulled so the back-reference cannot dangle.
        """
        with self._write() as conn:
            rooted = [
                int(r[0])
                for r in conn.execute(
                    "SELECT id FROM incidents WHERE root_issue_id=?", (issue_id,)
                ).fetchall()
            ]
            for inc_id in rooted:
                conn.execute("DELETE FROM incident_members WHERE incident_id=?", (inc_id,))
                conn.execute("DELETE FROM incidents WHERE id=?", (inc_id,))
            conn.execute("DELETE FROM incident_members WHERE issue_id=?", (issue_id,))
            conn.execute("DELETE FROM investigations WHERE issue_id=?", (issue_id,))
            conn.execute("UPDATE changes SET issue_id=NULL WHERE issue_id=?", (issue_id,))
            conn.execute("UPDATE issues SET reopened_from=NULL WHERE reopened_from=?", (issue_id,))
            conn.execute("DELETE FROM issue_events WHERE issue_id=?", (issue_id,))
            conn.execute("DELETE FROM issues WHERE id=?", (issue_id,))

    def list_issues(
        self,
        *,
        state: Optional[str] = None,
        severity: Optional[str] = None,
        entity_id: Optional[int] = None,
        open_only: bool = False,
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if open_only:
            clauses.append("state != 'resolved'")
        if state is not None:
            clauses.append("state=?")
            params.append(state)
        if severity is not None:
            clauses.append("severity=?")
            params.append(severity)
        if entity_id is not None:
            clauses.append("entity_id=?")
            params.append(entity_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self._conn.execute(
            f"SELECT * FROM issues {where} ORDER BY last_seen_ts DESC, id DESC", params
        ).fetchall()

    def list_issue_history(self, fingerprint: str, *, limit: int = 50) -> list[sqlite3.Row]:
        """Every issue ever recorded for a fingerprint, most recent onset first.

        :meth:`get_open_issue` finds the one live instance and
        :meth:`get_recent_resolved_issue` the one reopen candidate; this returns
        the whole recurrence chain, resolved instances included, which is what
        "has this happened before?" actually means (``docs/MCP_SERVER.md``
        section 2, tool 3). Each row carries its own ``first_seen_ts`` /
        ``resolved_ts``, so the caller derives per-occurrence durations without a
        second query. Ordered by onset (not ``last_seen_ts``) because a
        recurrence chain reads as a sequence of *starts*; ``limit`` caps a
        pathologically flappy fingerprint.
        """
        return self._conn.execute(
            "SELECT * FROM issues WHERE fingerprint=? "
            "ORDER BY first_seen_ts DESC, id DESC LIMIT ?",
            (fingerprint, max(1, int(limit))),
        ).fetchall()

    def list_issues_for_entities(self, entity_ids: Iterable[int]) -> dict[int, list[sqlite3.Row]]:
        """Group every issue for a set of entities by ``entity_id`` in one query.

        The dossier's related-issues section correlates across an entity's children;
        doing that with one ``list_issues`` call per child is an N+1. This resolves
        the whole set in a single ``IN`` query and buckets the rows, preserving the
        same newest-first order as :meth:`list_issues`. Entities with no issues map
        to an empty list so callers can index without a membership check.
        """
        ids = [int(e) for e in dict.fromkeys(entity_ids) if e is not None]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            f"SELECT * FROM issues WHERE entity_id IN ({placeholders}) "
            "ORDER BY last_seen_ts DESC, id DESC",
            ids,
        ).fetchall()
        out: dict[int, list[sqlite3.Row]] = {i: [] for i in ids}
        for row in rows:
            out[int(row["entity_id"])].append(row)
        return out

    def record_issue_event(
        self,
        issue_id: int,
        kind: str,
        *,
        ts: Optional[int] = None,
        detail: Optional[dict[str, Any]] = None,
    ) -> int:
        """Append one entry to an issue's lifecycle trail (section 7)."""
        ts = _now() if ts is None else ts
        # NOT sort_keys: the lifecycle trail reads this back in the order the
        # engine wrote it (e.g. escalated's "reason" before its "occurrences").
        detail_json = json.dumps(detail or {})
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO issue_events (issue_id, ts, kind, detail) VALUES (?,?,?,?)",
                (issue_id, ts, kind, detail_json),
            )
            return int(cur.lastrowid)

    def list_issue_events(self, issue_id: int) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM issue_events WHERE issue_id=? ORDER BY ts, id", (issue_id,)
        ).fetchall()

    def issue_streak_reset_counts(
        self, issue_ids: Iterable[int], *, since_ts: int
    ) -> dict[int, int]:
        """How many times each issue's clear streak was killed since ``since_ts``.

        The number behind the "Recurring" label (Gitea #39). A clear streak dies
        exactly two ways, and the engine writes both down as they happen:

        * ``escalated`` with ``reason: refire_during_resolving`` — the issue was
          clearing and fired again, so the streak went back to zero.
        * ``reopened`` — it had already resolved and came back inside the reopen
          window, onto the same row.

        Counting those rows is the only honest measure of "this keeps coming
        back". ``issues.occurrences`` is not: it increments on every fire cycle,
        so an issue that burns steadily for a week racks up hundreds without ever
        flapping, while a genuinely intermittent one can oscillate all week on a
        modest count. The distinction is the whole point of the label, so the
        query reads the event trail rather than the counter.

        Returns ``{issue_id: count}`` for the issues that have any; ones with
        none are absent, so callers default to 0. Issues are batched into one
        grouped query — the issues list asks about every row it renders.

        ``json_valid`` guards the extract: ``json_extract`` raises on malformed
        JSON, and one bad ``detail`` blob (a hand-edited row, a future writer)
        would otherwise take out the whole issues list rather than costing one
        uncounted reset.
        """
        ids = [int(i) for i in dict.fromkeys(issue_ids)]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            "SELECT issue_id, COUNT(*) AS n FROM issue_events "
            f"WHERE issue_id IN ({placeholders}) AND ts >= ? "
            "  AND (kind = ? "
            "       OR (kind = ? AND json_valid(detail) "
            "           AND json_extract(detail, '$.reason') = ?)) "
            "GROUP BY issue_id",
            (
                *ids,
                int(since_ts),
                EventKind.REOPENED,
                EventKind.ESCALATED,
                REASON_REFIRE_DURING_RESOLVING,
            ),
        ).fetchall()
        return {int(r["issue_id"]): int(r["n"]) for r in rows}

    # ------------------------------------------------------------------ #
    # Server-surface read helpers (name resolution, inventory rollups, events)
    #
    # The API layer (netadmin.server) resolves entity names, rolls up per-device
    # state/metrics, and queries events for the UI. Section 4 keeps SQL in this
    # module, so those joins live here rather than in the routers. All read-only.
    # ------------------------------------------------------------------ #

    def entities_by_ids(self, ids: Iterable[int]) -> dict[int, sqlite3.Row]:
        """Resolve a set of entity_ids to their rows, for name/type resolution.

        Returns ``{entity_id: row}`` for the ids that exist (missing ids are just
        absent). One ``IN`` query so the router can batch-resolve the entities an
        issue list, event feed, or offender ranking references without N lookups.
        """
        id_list = [int(i) for i in dict.fromkeys(ids) if i is not None]
        if not id_list:
            return {}
        placeholders = ",".join("?" for _ in id_list)
        rows = self._conn.execute(
            f"SELECT * FROM entities WHERE entity_id IN ({placeholders})", id_list
        ).fetchall()
        return {int(r["entity_id"]): r for r in rows}

    def children(self, parent_id: int) -> list[sqlite3.Row]:
        """Direct children of an entity (a switch's ports, an AP's radios)."""
        return self._conn.execute(
            "SELECT * FROM entities WHERE parent_id=? ORDER BY entity_type, entity_id",
            (parent_id,),
        ).fetchall()

    def current_states(self, entity_id: int) -> dict[str, Optional[str]]:
        """Latest recorded value of every tracked attribute for an entity.

        The discrete state history (firmware, up/down, link speed, channel, ip,
        uplink type...) collapsed to its present value per attr -- the current
        row for each ``attr`` is the one with the greatest ``id``. Read-only;
        used by the device/client detail rollups.
        """
        rows = self._conn.execute(
            "SELECT attr, new_value FROM state_changes "
            "WHERE entity_id=? AND id IN ("
            "  SELECT MAX(id) FROM state_changes WHERE entity_id=? GROUP BY attr"
            ") ORDER BY attr",
            (entity_id, entity_id),
        ).fetchall()
        return {str(r["attr"]): r["new_value"] for r in rows}

    def latest_samples(self, entity_id: int) -> list[dict[str, Any]]:
        """Most-recent raw sample per series for an entity (current metric values).

        Returns ``[{"metric", "unit", "ts", "value"}, ...]`` -- the latest reading
        of each series the entity owns, so a device page can show "current" gauge
        values (cpu, rssi, temperature) without pulling a window. The correlated
        ``MAX(ts)`` rides the ``samples`` primary key ``(series_id, ts)``.
        """
        rows = self._conn.execute(
            "SELECT se.metric AS metric, se.unit AS unit, s.ts AS ts, s.value AS value "
            "FROM series se JOIN samples s ON s.series_id = se.series_id "
            "WHERE se.entity_id=? AND s.ts = ("
            "  SELECT MAX(ts) FROM samples WHERE series_id = se.series_id"
            ") ORDER BY se.metric",
            (entity_id,),
        ).fetchall()
        return [
            {"metric": str(r["metric"]), "unit": r["unit"], "ts": int(r["ts"]), "value": r["value"]}
            for r in rows
        ]

    def current_states_bulk(self, entity_ids: Sequence[int]) -> dict[int, dict[str, Optional[str]]]:
        """Current value of every tracked attribute, for many entities at once.

        The batched form of :meth:`current_states`: the same collapse-to-latest
        per ``attr`` (greatest ``id`` wins) but over an id set in one query, so an
        inventory list resolves N entities' states without N correlated reads on
        the event loop. Entities with no state history are simply absent from the
        map (callers default to ``{}``).
        """
        ids = [int(e) for e in entity_ids]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            "SELECT entity_id, attr, new_value FROM state_changes WHERE id IN ("
            "  SELECT MAX(id) FROM state_changes "
            f"  WHERE entity_id IN ({placeholders}) GROUP BY entity_id, attr"
            ") ORDER BY entity_id, attr",
            ids,
        ).fetchall()
        out: dict[int, dict[str, Optional[str]]] = {}
        for r in rows:
            out.setdefault(int(r["entity_id"]), {})[str(r["attr"])] = r["new_value"]
        return out

    def latest_samples_bulk(self, entity_ids: Sequence[int]) -> dict[int, list[dict[str, Any]]]:
        """Latest raw sample per series, for many entities at once.

        The batched form of :meth:`latest_samples`: one statement over an id set
        instead of a query per entity. A grouped ``MAX(ts)`` per series (riding the
        ``samples`` PK ``(series_id, ts)``) picks each series' current reading.
        Entities with no series are absent from the map (callers default to ``[]``).
        """
        ids = [int(e) for e in entity_ids]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            "SELECT se.entity_id AS entity_id, se.metric AS metric, se.unit AS unit, "
            "       s.ts AS ts, s.value AS value "
            "FROM series se "
            "JOIN samples s ON s.series_id = se.series_id "
            "JOIN ("
            "  SELECT s2.series_id AS series_id, MAX(s2.ts) AS mts "
            "  FROM samples s2 JOIN series se2 ON se2.series_id = s2.series_id "
            f"  WHERE se2.entity_id IN ({placeholders}) "
            "  GROUP BY s2.series_id"
            ") m ON m.series_id = se.series_id AND s.ts = m.mts "
            f"WHERE se.entity_id IN ({placeholders}) "
            "ORDER BY se.entity_id, se.metric",
            ids + ids,
        ).fetchall()
        out: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(int(r["entity_id"]), []).append(
                {
                    "metric": str(r["metric"]),
                    "unit": r["unit"],
                    "ts": int(r["ts"]),
                    "value": r["value"],
                }
            )
        return out

    def open_issue_counts(self) -> dict[int, dict[str, int]]:
        """Open (non-resolved) issue counts per entity, split by severity.

        Returns ``{entity_id: {"p1", "p2", "p3", "total"}}`` for every entity that
        owns at least one open issue. One GROUP BY feeds the whole inventory list's
        issue badges instead of a per-device query.
        """
        rows = self._conn.execute(
            "SELECT entity_id, severity, COUNT(*) AS c FROM issues "
            "WHERE state != 'resolved' AND entity_id IS NOT NULL "
            "GROUP BY entity_id, severity"
        ).fetchall()
        out: dict[int, dict[str, int]] = {}
        for r in rows:
            eid = int(r["entity_id"])
            sev = str(r["severity"])
            count = int(r["c"])
            bucket = out.setdefault(eid, {"p1": 0, "p2": 0, "p3": 0, "total": 0})
            if sev in bucket:
                bucket[sev] += count
            bucket["total"] += count
        return out

    def sle_fail_minutes_by_attributed(
        self, start_ts: int, end_ts: int, *, sles: Optional[Sequence[str]] = None
    ) -> dict[int, float]:
        """Failed SLE minutes attributed to each infrastructure entity.

        One ``GROUP BY attributed_entity_id`` over ``sle_minutes`` in
        ``[start_ts, end_ts)``, excluding the ``ok`` classifier (only *failed*
        minutes are grief) and unattributed rows (``attributed_entity_id IS
        NULL`` — a failure the SLE engine could not pin on a device is not that
        device's fault, and blaming NULL would be exactly the mis-attribution the
        offender ranking must avoid). Returns ``{entity_id: failed_minutes}`` for
        every entity the failed minutes pin on; entities with none are absent.

        ``sles`` picks the axis (:data:`SLE_CLIENT_AXIS_SLES` /
        :data:`SLE_DEVICE_AXIS_SLES`). The default of ``None`` sums **both**,
        which mixes client-minutes with device down-minutes and is therefore
        only sound as a relative *ranking* input, never as a figure shown to a
        reader as "minutes clients lost" (Gitea #36). Pass the axis you mean
        whenever the number reaches a surface.
        """
        clause = ""
        params: list[Any] = [start_ts, end_ts]
        if sles is not None:
            names = list(sles)
            if not names:
                return {}
            clause = f"AND sle IN ({','.join('?' for _ in names)}) "
            params.extend(names)
        rows = self._conn.execute(
            "SELECT attributed_entity_id AS eid, SUM(minutes) AS m FROM sle_minutes "
            "WHERE bucket_ts>=? AND bucket_ts<? "
            f"{clause}"
            "AND classifier != 'ok' AND attributed_entity_id != 0 "
            "GROUP BY attributed_entity_id",
            params,
        ).fetchall()
        return {int(r["eid"]): float(r["m"] or 0.0) for r in rows}

    def sle_minutes_axis_spans(
        self, start_ts: int, end_ts: int
    ) -> dict[str, Optional[tuple[int, int]]]:
        """First/last judged bucket per axis inside ``[start_ts, end_ts)``.

        Returns ``{"client": (lo, hi) | None, "infra": (lo, hi) | None}`` — the
        exposure probe behind every "not measured" answer, kept per axis because
        the two are judged by different code paths and can be present
        independently (a fresh install can have infra state history but no
        client-minute judgement yet, and vice versa on a site whose SLE job has
        only just started).

        A caller asking what a window cost cannot tell an honest zero (the
        engine judged the window and found nothing wrong) from a measurement gap
        (it never judged it at all) without this. ``None`` for an axis means the
        engine wrote nothing on that axis in the window, so any figure on it
        must render as "not measured", never as ``0``.
        """
        client_places = ",".join("?" for _ in SLE_CLIENT_AXIS_SLES)
        rows = self._conn.execute(
            f"SELECT CASE WHEN sle IN ({client_places}) THEN 'client' ELSE 'infra' END AS axis, "
            "MIN(bucket_ts) AS lo, MAX(bucket_ts) AS hi FROM sle_minutes "
            "WHERE bucket_ts>=? AND bucket_ts<? GROUP BY axis",
            (*SLE_CLIENT_AXIS_SLES, start_ts, end_ts),
        ).fetchall()
        spans: dict[str, Optional[tuple[int, int]]] = {"client": None, "infra": None}
        for r in rows:
            if r["lo"] is not None:
                spans[str(r["axis"])] = (int(r["lo"]), int(r["hi"]))
        return spans

    def sle_measured_client_count(self, start_ts: int, end_ts: int) -> int:
        """How many distinct clients the SLE engine judged in ``[start_ts, end_ts)``.

        The **denominator** every client-axis figure is quoted against: "3
        clients" means nothing until the reader knows whether 4 or 400 were
        being watched. Counts client-axis rows only (``entity_id`` there is
        always the client), pass and fail alike — being judged and coming out
        clean still counts as measured.
        """
        places = ",".join("?" for _ in SLE_CLIENT_AXIS_SLES)
        row = self._conn.execute(
            "SELECT COUNT(DISTINCT entity_id) AS n FROM sle_minutes "
            f"WHERE bucket_ts>=? AND bucket_ts<? AND sle IN ({places})",
            (start_ts, end_ts, *SLE_CLIENT_AXIS_SLES),
        ).fetchone()
        return int(row["n"] or 0) if row is not None else 0

    def issue_impact_minutes(
        self, issue_ids: Iterable[int], *, start_ts: int, end_ts: int
    ) -> dict[int, IssueImpactMinutes]:
        """What each issue cost in ``[start_ts, end_ts)``, split by axis.

        The per-issue form of :meth:`sle_fail_minutes_by_attributed`, and the
        figure the issue list is read by. Returns an
        :class:`IssueImpactMinutes` per issue that has any judged minutes;
        issues with none are **absent** from the result rather than mapped to
        zero, so the caller keeps "not measured" and "measured, cost nothing"
        apart. Four things make it an *issue's* impact rather than its entity's:

        * **Two axes, never one total.** Client-axis minutes (coverage, roaming,
          capacity, connect, wan — rows a real client owns) and infra
          down-minutes (the device's own state timeline) are summed separately
          and returned separately. Adding them would invent client-minutes
          nobody experienced, which is exactly the bug this shape prevents
          (Gitea #36).
        * **The client axis carries its own count.** ``clients`` is the number
          of distinct clients those failed minutes belong to, so the figure can
          be read as "N clients for M minutes" instead of a bare total that
          cannot distinguish one client for an hour from sixty for a minute.
        * **Clipped to the issue's own life.** Only buckets in
          ``[first_seen_ts, resolved_ts or end_ts)`` count, so an issue opened an
          hour ago is never charged with a day of its AP's grief, and one
          resolved before the window opened returns nothing at all.
        * **Blame follows what the SLE engine can actually pin.** For an issue
          on infrastructure the minutes are the ones *attributed* to it
          (``attributed_entity_id``); for an issue on a client they are that
          client's *own* failed minutes (``entity_id``). The engine never
          attributes to a port or a WLAN, so issues on those entity types are
          absent here rather than reported as zero -- see
          :data:`SLE_ATTRIBUTED_ENTITY_TYPES`.

        ``[start_ts, end_ts)`` bounds the ``sle_minutes`` scan; pass a recent
        window (the API uses 24 h) rather than all of history, since the table
        holds every bucket the daemon has ever computed.
        """
        ids = [int(i) for i in dict.fromkeys(issue_ids)]
        if not ids:
            return {}
        id_places = ",".join("?" for _ in ids)
        type_places = ",".join("?" for _ in SLE_ATTRIBUTED_ENTITY_TYPES)
        client_places = ",".join("?" for _ in SLE_CLIENT_AXIS_SLES)
        device_places = ",".join("?" for _ in SLE_DEVICE_AXIS_SLES)
        rows = self._conn.execute(
            "SELECT i.id AS issue_id, "
            f" SUM(CASE WHEN m.sle IN ({client_places}) THEN m.minutes ELSE 0 END) AS client_m, "
            f" COUNT(DISTINCT CASE WHEN m.sle IN ({client_places}) THEN m.entity_id END) AS n_cl, "
            f" SUM(CASE WHEN m.sle IN ({device_places}) THEN m.minutes ELSE 0 END) AS infra_m "
            "FROM issues i "
            "JOIN entities e ON e.entity_id = i.entity_id "
            "JOIN sle_minutes m "
            "  ON m.bucket_ts >= i.first_seen_ts "
            " AND m.bucket_ts < COALESCE(i.resolved_ts, ?) "
            " AND ((e.entity_type = ? AND m.entity_id = i.entity_id) "
            "   OR (e.entity_type != ? AND m.attributed_entity_id = i.entity_id)) "
            f"WHERE i.id IN ({id_places}) "
            f"  AND e.entity_type IN ({type_places}) "
            "  AND m.classifier != 'ok' "
            "  AND m.bucket_ts >= ? AND m.bucket_ts < ? "
            "GROUP BY i.id",
            (
                *SLE_CLIENT_AXIS_SLES,
                *SLE_CLIENT_AXIS_SLES,
                *SLE_DEVICE_AXIS_SLES,
                end_ts,
                EntityType.CLIENT.value,
                EntityType.CLIENT.value,
                *ids,
                *SLE_ATTRIBUTED_ENTITY_TYPES,
                start_ts,
                end_ts,
            ),
        ).fetchall()
        return {
            int(r["issue_id"]): IssueImpactMinutes(
                client_fail_minutes=float(r["client_m"] or 0.0),
                clients=int(r["n_cl"] or 0),
                infra_down_minutes=float(r["infra_m"] or 0.0),
            )
            for r in rows
        }

    def event_counts_by_entity(
        self, start_ts: int, end_ts: int, keys: Sequence[str]
    ) -> dict[int, int]:
        """Count events per subject entity in ``[start_ts, end_ts)`` for ``keys``.

        One ``GROUP BY entity_id`` over ``events``, filtered to the given event
        ``key`` set (disconnect / roam keys for the offender ranking) and a
        half-open time window, excluding rows with no ``entity_id``. Returns
        ``{entity_id: count}``; an empty ``keys`` yields ``{}`` (no key set, no
        volume — never "count everything").

        Deliberately keyed on ``entity_id`` (the event's own subject — the client
        that roamed or disconnected), **not** ``related_entity_id``: pinning a
        client's disconnect on the AP it left is a causal guess, and the offender
        ranking pins device blame only through the rigorously-attributed
        ``sle_minutes`` term (section 17: rules, never guessing).
        """
        key_list = [k for k in keys if k]
        if not key_list:
            return {}
        placeholders = ",".join("?" for _ in key_list)
        rows = self._conn.execute(
            f"SELECT entity_id AS eid, COUNT(*) AS c FROM events "
            "WHERE ts>=? AND ts<? AND entity_id IS NOT NULL "
            f"AND key IN ({placeholders}) "
            "GROUP BY entity_id",
            (start_ts, end_ts, *key_list),
        ).fetchall()
        return {int(r["eid"]): int(r["c"]) for r in rows}

    def event_count_for_entity(
        self, entity_id: int, start_ts: int, end_ts: int, keys: Sequence[str]
    ) -> int:
        """Count one entity's events in ``[start_ts, end_ts)`` for ``keys``.

        The single-entity form of :meth:`event_counts_by_entity` (a client detail
        page needs one count, not the whole site's), riding the same
        ``idx_events_entity_ts`` index. An empty ``keys`` yields ``0``.
        """
        key_list = [k for k in keys if k]
        if not key_list:
            return 0
        placeholders = ",".join("?" for _ in key_list)
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM events "
            "WHERE entity_id=? AND ts>=? AND ts<? "
            f"AND key IN ({placeholders})",
            (entity_id, start_ts, end_ts, *key_list),
        ).fetchone()
        return int(row["c"]) if row is not None else 0

    def query_events(
        self,
        *,
        since_ts: Optional[int] = None,
        until_ts: Optional[int] = None,
        keys: Optional[Sequence[str]] = None,
        entity_id: Optional[int] = None,
        limit: int = 200,
    ) -> list[sqlite3.Row]:
        """Recent events for the UI feed, newest first, capped at ``limit``.

        Unlike :meth:`read_events` (a bounded ascending window used by the catch-up
        machinery), this powers the dashboard ticker and entity journeys: an open
        ``since_ts`` lower bound, an optional ``keys`` set (``key IN (...)``), an
        optional entity filter, and a hard ``LIMIT`` so a busy site cannot ship an
        unbounded feed. Rows come back most-recent-first.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if since_ts is not None:
            clauses.append("ts>=?")
            params.append(int(since_ts))
        if until_ts is not None:
            clauses.append("ts<?")
            params.append(int(until_ts))
        if entity_id is not None:
            clauses.append("entity_id=?")
            params.append(int(entity_id))
        key_list = [k for k in (keys or []) if k]
        if key_list:
            placeholders = ",".join("?" for _ in key_list)
            clauses.append(f"key IN ({placeholders})")
            params.extend(key_list)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        return self._conn.execute(
            f"SELECT * FROM events {where} ORDER BY ts DESC, id DESC LIMIT ?", params
        ).fetchall()

    # ------------------------------------------------------------------ #
    # Baselines
    # ------------------------------------------------------------------ #

    def upsert_baseline(
        self, series_id: int, bucket: str, stat: str, value: float, ts: Optional[int] = None
    ) -> None:
        ts = _now() if ts is None else ts
        with self._write() as conn:
            conn.execute(
                "INSERT INTO baselines (series_id, bucket, stat, value, updated_ts) "
                "VALUES (?,?,?,?,?) "
                "ON CONFLICT(series_id, bucket, stat) DO UPDATE SET "
                "  value=excluded.value, updated_ts=excluded.updated_ts",
                (series_id, bucket, stat, value, ts),
            )

    def upsert_baselines(self, rows: Iterable[tuple[int, str, str, float, int]]) -> None:
        """Upsert many ``(series_id, bucket, stat, value, updated_ts)`` rows in one
        write transaction (or the one already open).

        The baseline pass computes a whole cycle first and lands it here, so the
        write lock is held only for these inserts, never for its reads.
        """
        with self._write() as conn:
            conn.executemany(
                "INSERT INTO baselines (series_id, bucket, stat, value, updated_ts) "
                "VALUES (?,?,?,?,?) "
                "ON CONFLICT(series_id, bucket, stat) DO UPDATE SET "
                "  value=excluded.value, updated_ts=excluded.updated_ts",
                rows,
            )

    def get_baseline(self, series_id: int, bucket: str, stat: str) -> Optional[float]:
        row = self._conn.execute(
            "SELECT value FROM baselines WHERE series_id=? AND bucket=? AND stat=?",
            (series_id, bucket, stat),
        ).fetchone()
        return None if row is None else float(row["value"])

    def get_baselines(self, series_id: int, bucket: Optional[str] = None) -> list[sqlite3.Row]:
        if bucket is None:
            return self._conn.execute(
                "SELECT * FROM baselines WHERE series_id=? ORDER BY bucket, stat", (series_id,)
            ).fetchall()
        return self._conn.execute(
            "SELECT * FROM baselines WHERE series_id=? AND bucket=? ORDER BY stat",
            (series_id, bucket),
        ).fetchall()

    # ------------------------------------------------------------------ #
    # Changes (config change ledger, with revert)
    # ------------------------------------------------------------------ #

    def insert_change(
        self,
        *,
        action: str,
        before: dict[str, Any],
        after: dict[str, Any],
        status: str,
        ts: Optional[int] = None,
        issue_id: Optional[int] = None,
        entity_id: Optional[int] = None,
    ) -> int:
        ts = _now() if ts is None else ts
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO changes "
                "(ts, issue_id, entity_id, action, before_json, after_json, status, reverted_ts) "
                "VALUES (?,?,?,?,?,?,?,NULL)",
                (
                    ts,
                    issue_id,
                    entity_id,
                    action,
                    json.dumps(before, sort_keys=True),
                    json.dumps(after, sort_keys=True),
                    status,
                ),
            )
            return int(cur.lastrowid)

    def update_change_status(
        self, change_id: int, status: str, *, reverted_ts: Optional[int] = None
    ) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE changes SET status=?, reverted_ts=? WHERE id=?",
                (status, reverted_ts, change_id),
            )

    def get_change(self, change_id: int) -> Optional[sqlite3.Row]:
        return self._conn.execute("SELECT * FROM changes WHERE id=?", (change_id,)).fetchone()

    def list_changes(
        self, *, issue_id: Optional[int] = None, entity_id: Optional[int] = None
    ) -> list[sqlite3.Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if issue_id is not None:
            clauses.append("issue_id=?")
            params.append(issue_id)
        if entity_id is not None:
            clauses.append("entity_id=?")
            params.append(entity_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self._conn.execute(
            f"SELECT * FROM changes {where} ORDER BY ts DESC, id DESC", params
        ).fetchall()

    # ------------------------------------------------------------------ #
    # SLE minutes
    # ------------------------------------------------------------------ #

    def upsert_sle_minute(
        self,
        *,
        bucket_ts: int,
        sle: str,
        classifier: str,
        entity_id: int,
        minutes: float,
        attributed_entity_id: Optional[int] = None,
    ) -> None:
        """Set the minutes for one fully attributed SLE cell.

        Replaces rather than accumulates: the SLE engine computes a bucket's
        minutes and writes them idempotently, so a recompute of the same bucket
        overwrites cleanly.
        """
        # ``sle_minutes`` is a WITHOUT ROWID table, whose primary-key columns
        # are necessarily non-null. Keep the public/reader representation of an
        # unknown attribution as NULL while using 0 for its storage identity.
        attributed_key = 0 if attributed_entity_id is None else int(attributed_entity_id)
        with self._write() as conn:
            conn.execute(
                "INSERT INTO sle_minutes "
                "(bucket_ts, sle, classifier, entity_id, attributed_entity_id, minutes) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(bucket_ts, sle, classifier, entity_id, attributed_entity_id) "
                "DO UPDATE SET minutes=excluded.minutes",
                (bucket_ts, sle, classifier, entity_id, attributed_key, minutes),
            )

    def add_sle_minutes(
        self,
        *,
        bucket_ts: int,
        sle: str,
        classifier: str,
        entity_id: int,
        minutes: float,
        attributed_entity_id: Optional[int] = None,
    ) -> None:
        """Accumulate minutes into a cell (for incremental attribution)."""
        attributed_key = 0 if attributed_entity_id is None else int(attributed_entity_id)
        with self._write() as conn:
            conn.execute(
                "INSERT INTO sle_minutes "
                "(bucket_ts, sle, classifier, entity_id, attributed_entity_id, minutes) "
                "VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(bucket_ts, sle, classifier, entity_id, attributed_entity_id) "
                "DO UPDATE SET minutes = minutes + excluded.minutes",
                (bucket_ts, sle, classifier, entity_id, attributed_key, minutes),
            )

    def delete_sle_minutes(self, bucket_ts: int) -> int:
        """Delete every ``sle_minutes`` row for one bucket; returns rows removed.

        Used only by a bucket **recompute** (:meth:`SleMinutesJob.run_bucket` /
        ``run_range`` with ``clear_existing=True``, e.g. after a report backfill
        refines a bucket's activity data): the plain upsert in
        :meth:`upsert_sle_minute` replaces a cell it writes, but it never touches
        a cell the *previous* computation wrote that the new one no longer
        produces (a classifier the byte-accurate pass drops, or a client the
        byte-accurate gate now excludes). Delete-then-rewrite is the only way a
        recompute cannot strand a stale row.
        """
        with self._write() as conn:
            cur = conn.execute("DELETE FROM sle_minutes WHERE bucket_ts=?", (bucket_ts,))
            return cur.rowcount

    def query_sle_minutes(
        self,
        start_ts: int,
        end_ts: int,
        *,
        group_by: Sequence[str] = ("sle", "classifier"),
    ) -> list[dict[str, Any]]:
        """Aggregate SLE minutes over a window, grouped by the given dimensions.

        The health score and its explanation are the same GROUP BY (section 8):
        pass ``("sle",)`` for the headline blend, ``("sle", "classifier")`` for
        the breakdown, add ``"attributed_entity_id"`` to pin blame.
        """
        allowed = {"sle", "classifier", "entity_id", "attributed_entity_id", "bucket_ts"}
        cols = list(group_by)
        bad = set(cols) - allowed
        if bad:
            raise ValueError(f"cannot group SLE minutes by {sorted(bad)}")

        sql = "SELECT "
        if cols:
            sql += (
                ", ".join(
                    "NULLIF(attributed_entity_id, 0) AS attributed_entity_id"
                    if col == "attributed_entity_id"
                    else col
                    for col in cols
                )
                + ", "
            )
        sql += "SUM(minutes) AS minutes FROM sle_minutes WHERE bucket_ts>=? AND bucket_ts<?"
        if cols:
            sql += " GROUP BY " + ", ".join(cols) + " ORDER BY " + ", ".join(cols)

        rows = self._conn.execute(sql, (start_ts, end_ts)).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            entry: dict[str, Any] = {col: r[col] for col in cols}
            entry["minutes"] = r["minutes"]
            result.append(entry)
        return result

    # ------------------------------------------------------------------ #
    # Investigations (LLM)
    # ------------------------------------------------------------------ #

    def insert_investigation(
        self,
        *,
        issue_id: int,
        provider: str,
        dossier_md: str,
        status: str = "pending",
        ts: Optional[int] = None,
        response_md: Optional[str] = None,
    ) -> int:
        ts = _now() if ts is None else ts
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO investigations "
                "(issue_id, ts, provider, dossier_md, response_md, status) "
                "VALUES (?,?,?,?,?,?)",
                (issue_id, ts, provider, dossier_md, response_md, status),
            )
            return int(cur.lastrowid)

    def attach_investigation_response(
        self, investigation_id: int, response_md: str, *, status: str = "answered"
    ) -> None:
        with self._write() as conn:
            conn.execute(
                "UPDATE investigations SET response_md=?, status=? WHERE id=?",
                (response_md, status, investigation_id),
            )

    def get_investigation(self, investigation_id: int) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM investigations WHERE id=?", (investigation_id,)
        ).fetchone()

    def list_investigations(self, issue_id: int) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM investigations WHERE issue_id=? ORDER BY ts, id", (issue_id,)
        ).fetchall()

    # ------------------------------------------------------------------ #
    # Correlation: incidents + incident_members + the reads the engine needs
    #
    # The correlation engine (docs/ARCHITECTURE.md section 17) is pure logic over
    # the open-issue set + entity topology; its only I/O is this repository. SQL
    # stays here (section 4). The engine reasons only over *confirmed* open issues
    # (active/resolving; pending excluded) and preserves incident identity by the
    # partial unique index on the open fingerprint.
    # ------------------------------------------------------------------ #

    def list_correlatable_issues(self) -> list[sqlite3.Row]:
        """Confirmed open issues eligible for correlation.

        ``active`` and ``resolving`` only: ``pending`` is unconfirmed (excluded per
        section 17, step 1) and ``resolved`` is closed. Ordered by id for a
        deterministic pass.
        """
        return self._conn.execute(
            "SELECT * FROM issues WHERE state IN ('active','resolving') ORDER BY id"
        ).fetchall()

    def entity_topology(self, *, site_id: Optional[str] = None) -> list[sqlite3.Row]:
        """The parent/child tree the engine correlates over.

        Just the columns correlation needs (id, type, parent, site, name,
        native_id) for every entity in the site, so the engine can resolve
        ancestry between two issues' entities — and match a detector's recorded
        attributed-AP hint (name or MAC) — without pulling full rows.
        """
        site = site_id or self.site_id
        return self._conn.execute(
            "SELECT entity_id, entity_type, parent_id, site_id, name, native_id "
            "FROM entities WHERE site_id=? ORDER BY entity_id",
            (site,),
        ).fetchall()

    def feeder_edges(self, *, site_id: Optional[str] = None) -> list[tuple[int, int]]:
        """Physical wired-feeder edges ``(feeder_entity_id, fed_entity_id)``.

        Distinct from ``parent_id`` containment: a device is *contained* in its
        site but *fed* by the upstream switch/port it hangs off. Reconstructed
        from the ``uplink_mac`` / ``uplink_remote_port`` the ingest layer records
        in each device's meta (the GET ``stat/device`` ``uplink`` block) -- no
        controller call, and no schema of its own.

        For every device that reports an uplink, up to two edges *into* that
        device are emitted:

        * from the upstream **switch** device (``native_id == uplink_mac``) --
          this roots switch-scoped faults such as ``wired.broadcast_storm``;
        * from that switch **port** (``native_id == "<uplink_mac>:<port>"``),
          when the remote port is known -- this roots port-scoped faults
          (``wired.port_flapping`` / ``wired.bad_cable`` / ``wired.stp_loop``).

        Edges whose feeder is not (yet) an entity in this site are skipped, so a
        half-ingested inventory yields fewer edges rather than dangling ones.
        """
        site = site_id or self.site_id
        rows = self._conn.execute(
            "SELECT entity_id, native_id, meta FROM entities WHERE site_id=?",
            (site,),
        ).fetchall()
        id_by_native: dict[str, int] = {}
        uplink_by_id: dict[int, tuple[str, Optional[int]]] = {}
        for row in rows:
            native_id = row["native_id"]
            if native_id is not None:
                id_by_native[native_id] = int(row["entity_id"])
            try:
                meta = json.loads(row["meta"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            feeder_mac = meta.get("uplink_mac")
            if feeder_mac:
                uplink_by_id[int(row["entity_id"])] = (
                    str(feeder_mac),
                    meta.get("uplink_remote_port"),
                )

        edges: list[tuple[int, int]] = []
        for fed_id, (feeder_mac, remote_port) in uplink_by_id.items():
            switch_id = id_by_native.get(feeder_mac)
            if switch_id is not None and switch_id != fed_id:
                edges.append((switch_id, fed_id))
            if remote_port is not None:
                port_id = id_by_native.get(f"{feeder_mac}:{remote_port}")
                if port_id is not None and port_id != fed_id:
                    edges.append((port_id, fed_id))
        return edges

    def get_incident(self, incident_id: int) -> Optional[sqlite3.Row]:
        return self._conn.execute("SELECT * FROM incidents WHERE id=?", (incident_id,)).fetchone()

    def get_open_incident(self, fingerprint: str) -> Optional[sqlite3.Row]:
        """The single non-resolved incident for a fingerprint, if any.

        The partial unique index ``idx_incidents_open_fp`` guarantees at most one.
        """
        return self._conn.execute(
            "SELECT * FROM incidents WHERE fingerprint=? AND state != 'resolved' LIMIT 1",
            (fingerprint,),
        ).fetchone()

    # An incident earns the presentation-tier word "incident" only once it
    # actually groups something: the root plus at least one symptom. Below that
    # it is the engine's own incident-of-one bookkeeping (correlate/engine.py --
    # real and load-bearing there, so it is never deleted), but everywhere this
    # repository is asked "is this a genuine incident", the answer is this one
    # predicate. The incidents router, the issues read-model join and MCP all
    # call through it (directly or via `genuine_only=`) so "genuine" cannot
    # drift between them (Gitea #21).
    GENUINE_INCIDENT_MIN_MEMBERS = 2

    @classmethod
    def is_genuine_incident(cls, member_count: int) -> bool:
        return member_count >= cls.GENUINE_INCIDENT_MIN_MEMBERS

    def list_incidents(
        self, *, open_only: bool = False, genuine_only: bool = False
    ) -> list[sqlite3.Row]:
        """Incident rows, most-recently-seen first.

        ``genuine_only`` applies :meth:`is_genuine_incident` -- only rows with
        2+ members survive. This filters in Python against a batched member
        count rather than a SQL ``HAVING``, so the one genuineness predicate
        lives in exactly one place instead of being re-expressed as SQL here.
        """
        where = "WHERE state != 'resolved' " if open_only else ""
        rows = self._conn.execute(
            f"SELECT * FROM incidents {where}ORDER BY last_seen_ts DESC, id DESC"
        ).fetchall()
        if not genuine_only:
            return rows
        counts = self.incident_member_counts([int(r["id"]) for r in rows])
        return [r for r in rows if self.is_genuine_incident(counts.get(int(r["id"]), 0))]

    def insert_incident(
        self,
        *,
        fingerprint: str,
        root_issue_id: int,
        severity: str,
        state: str,
        first_seen_ts: int,
        last_seen_ts: int,
        title: str,
        summary: str = "",
        resolved_ts: Optional[int] = None,
    ) -> int:
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO incidents "
                "(fingerprint, root_issue_id, severity, state, first_seen_ts, "
                " last_seen_ts, resolved_ts, title, summary) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    fingerprint,
                    root_issue_id,
                    severity,
                    state,
                    first_seen_ts,
                    last_seen_ts,
                    resolved_ts,
                    title,
                    summary,
                ),
            )
            return int(cur.lastrowid)

    _INCIDENT_COLUMNS = frozenset(
        {
            "fingerprint",
            "root_issue_id",
            "severity",
            "state",
            "first_seen_ts",
            "last_seen_ts",
            "resolved_ts",
            "title",
            "summary",
        }
    )

    def update_incident(self, incident_id: int, **fields: Any) -> None:
        """Update named columns on an incident."""
        if not fields:
            return
        unknown = set(fields) - self._INCIDENT_COLUMNS
        if unknown:
            raise ValueError(f"unknown incident column(s): {sorted(unknown)}")
        assignments = ", ".join(f"{col}=?" for col in fields)
        params = list(fields.values()) + [incident_id]
        with self._write() as conn:
            conn.execute(f"UPDATE incidents SET {assignments} WHERE id=?", params)

    def replace_incident_members(self, incident_id: int, members: Sequence[dict[str, Any]]) -> None:
        """Atomically replace an incident's member set (delete-then-insert).

        Correlation recomputes membership every pass, so the stored set is
        authoritative each run. Each member dict carries ``issue_id``, ``role``,
        ``rule`` and ``rationale``. Both statements ride one transaction.
        """
        with self._write() as conn:
            conn.execute("DELETE FROM incident_members WHERE incident_id=?", (incident_id,))
            for m in members:
                conn.execute(
                    "INSERT INTO incident_members "
                    "(incident_id, issue_id, role, rule, rationale) VALUES (?,?,?,?,?)",
                    (incident_id, m["issue_id"], m["role"], m["rule"], m["rationale"]),
                )

    # C5: correlation history is append-only; unlike replace_incident_members,
    # this reconciles the *current* set while retaining every prior member.
    def reconcile_incident_members(
        self, incident_id: int, members: Sequence[dict[str, Any]], *, ts: int
    ) -> None:
        """Persist current membership without erasing the incident's history.

        Newly-seen members receive ``joined_ts``.  Current members are reopened
        (``cleared_ts=NULL``) and refresh their audit explanation; members absent
        from this pass remain stored and receive their first ``cleared_ts``.
        """
        current_ids = [int(m["issue_id"]) for m in members]
        with self._write() as conn:
            for m in members:
                conn.execute(
                    "INSERT INTO incident_members "
                    "(incident_id, issue_id, role, rule, rationale, joined_ts, cleared_ts) "
                    "VALUES (?,?,?,?,?,?,NULL) "
                    "ON CONFLICT(incident_id, issue_id) DO UPDATE SET "
                    "role=excluded.role, rule=excluded.rule, rationale=excluded.rationale, "
                    "cleared_ts=NULL",
                    (
                        incident_id,
                        m["issue_id"],
                        m["role"],
                        m["rule"],
                        m["rationale"],
                        ts,
                    ),
                )
            if current_ids:
                placeholders = ",".join("?" for _ in current_ids)
                conn.execute(
                    "UPDATE incident_members SET cleared_ts=COALESCE(cleared_ts, ?) "
                    f"WHERE incident_id=? AND issue_id NOT IN ({placeholders})",
                    [ts, incident_id, *current_ids],
                )
            else:
                conn.execute(
                    "UPDATE incident_members SET cleared_ts=COALESCE(cleared_ts, ?) "
                    "WHERE incident_id=?",
                    (ts, incident_id),
                )

    def list_incident_members(self, incident_id: int) -> list[sqlite3.Row]:
        """Members of an incident, root first (role ordering), then by issue id."""
        return self._conn.execute(
            "SELECT * FROM incident_members WHERE incident_id=? "
            "ORDER BY CASE role WHEN 'root' THEN 0 ELSE 1 END, issue_id",
            (incident_id,),
        ).fetchall()

    # C5: distinguish the current association from the historical member rows.
    def current_incident_issue_ids(self, incident_id: int) -> set[int]:
        """Issue ids currently attached to an incident (cleared history excluded)."""
        rows = self._conn.execute(
            "SELECT issue_id FROM incident_members " "WHERE incident_id=? AND cleared_ts IS NULL",
            (incident_id,),
        ).fetchall()
        return {int(row["issue_id"]) for row in rows}

    def incident_id_for_issue(self, issue_id: int) -> Optional[int]:
        """The open incident an issue currently belongs to, if any.

        Powers the issue read model's ``incident_id`` join (section 17): a member
        row scoped to the one non-resolved incident.
        """
        row = self._conn.execute(
            "SELECT im.incident_id AS incident_id FROM incident_members im "
            "JOIN incidents i ON i.id = im.incident_id "
            "WHERE im.issue_id=? AND im.cleared_ts IS NULL "
            "AND i.state != 'resolved' LIMIT 1",
            (issue_id,),
        ).fetchone()
        return None if row is None else int(row["incident_id"])

    def incident_brief_for_issues(self, issue_ids: Iterable[int]) -> dict[int, sqlite3.Row]:
        """Batch the ``incident_id`` + ``incident_role`` + incident label join for
        a set of issues (section 17: the issue read model gains these via a join,
        never a stored column, so issue lifecycle stays untouched).

        Returns ``{issue_id: row}`` where each row carries ``incident_id``,
        ``incident_role``, ``incident_title``, ``incident_summary``,
        ``incident_severity`` and ``incident_member_count`` for the one *open*
        incident that issue belongs to. ``incident_member_count`` is what callers
        pass to :meth:`is_genuine_incident` to decide whether to surface a
        presentation-tier "incident" (Gitea #21) -- it is a correlated subquery
        here rather than a second batched call so the join stays one query.
        Issues in no open incident are simply absent from the map (callers
        default them to ``None``). One ``IN`` query, so a list endpoint never
        fans into N per-row lookups.
        """
        ids = [int(i) for i in dict.fromkeys(issue_ids) if i is not None]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            "SELECT im.issue_id AS issue_id, im.incident_id AS incident_id, "
            "im.role AS incident_role, i.title AS incident_title, "
            "i.summary AS incident_summary, i.severity AS incident_severity, "
            "(SELECT COUNT(*) FROM incident_members im2 WHERE im2.incident_id = i.id) "
            "  AS incident_member_count "
            "FROM incident_members im JOIN incidents i ON i.id = im.incident_id "
            f"WHERE i.state != 'resolved' AND im.cleared_ts IS NULL "
            f"AND im.issue_id IN ({placeholders})",
            ids,
        ).fetchall()
        return {int(r["issue_id"]): r for r in rows}

    def incident_member_counts(self, incident_ids: Iterable[int]) -> dict[int, int]:
        """Member count per incident, batched in one ``GROUP BY`` (section 17).

        Powers the ``GET /api/incidents`` list card ("+N related"): the number of
        issues grouped under each incident, root included. Incidents with no rows
        (should not happen — the root is always a member) map to ``0``.
        """
        ids = [int(i) for i in dict.fromkeys(incident_ids) if i is not None]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            "SELECT incident_id, COUNT(*) AS n FROM incident_members "
            f"WHERE incident_id IN ({placeholders}) GROUP BY incident_id",
            ids,
        ).fetchall()
        counts = {i: 0 for i in ids}
        for r in rows:
            counts[int(r["incident_id"])] = int(r["n"])
        return counts

    # C5: current *total* membership (root + symptoms still attached), batched
    # like incident_member_counts but scoped to cleared_ts IS NULL -- the list
    # endpoint's "member_count"/"symptom_count" cards must reflect the
    # incident's present state, not the append-only historical union (which is
    # what incident_member_counts/is_genuine_incident deliberately keep using).
    def current_incident_member_counts(self, incident_ids: Iterable[int]) -> dict[int, int]:
        """Currently-attached member count per incident (cleared history excluded)."""
        ids = [int(i) for i in dict.fromkeys(incident_ids) if i is not None]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            "SELECT incident_id, COUNT(*) AS n FROM incident_members "
            "WHERE cleared_ts IS NULL "
            f"AND incident_id IN ({placeholders}) GROUP BY incident_id",
            ids,
        ).fetchall()
        counts = {i: 0 for i in ids}
        for row in rows:
            counts[int(row["incident_id"])] = int(row["n"])
        return counts

    # C5: current symptom counts are deliberately separate from historical
    # member counts, which keep resolved incidents visible as genuine incidents.
    def incident_open_symptom_counts(self, incident_ids: Iterable[int]) -> dict[int, int]:
        """Currently-attached symptom count per incident (cleared history excluded)."""
        ids = [int(i) for i in dict.fromkeys(incident_ids) if i is not None]
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        rows = self._conn.execute(
            "SELECT incident_id, COUNT(*) AS n FROM incident_members "
            "WHERE role='symptom' AND cleared_ts IS NULL "
            f"AND incident_id IN ({placeholders}) GROUP BY incident_id",
            ids,
        ).fetchall()
        counts = {i: 0 for i in ids}
        for row in rows:
            counts[int(row["incident_id"])] = int(row["n"])
        return counts
