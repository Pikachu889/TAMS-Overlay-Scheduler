"""Deterministic shared-bandwidth discrete-event network simulator (Phase 63).

Models realistic overlay transport physics independently of scheduler choices:
  - Processor-sharing link capacity: concurrent requests transmitting on the
    same route divide that route's current bandwidth ``B_i(t) / n_tx``.
  - Time-indexed network conditions (bandwidth shifts, outages, latency jitter)
    are pre-generated from ``(scenario, seed, route, t)`` so every scheduler
    experiences the exact same underlying network trace.
  - Per-destination and provider-global token-bucket rate limits emitting
    accurate HTTP 429 responses with ``Retry-After`` delays.
  - Identical virtual monotonic clock injected into both ``MultipathPool``
    (``rr``, ``tams_original``) and ``CompletionTimePool`` (``tams_*``).

All results produced by this module are strictly labeled ``mode="simulated"``.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import random
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from tams.completion_scheduler import (
    CompletionTimeConfig,
    CompletionTimePool,
    classify_failure,
)
from tams.contracts import (
    DestinationRef,
    ProviderCapabilities,
    ProviderError,
    ProviderErrorCode,
    ProviderOperation,
    ProviderResult,
    RateLimitInfo,
    RateLimitScope,
    RemoteObjectRef,
)
from tams.multipath_scheduler import MultipathPool, RouteDescriptor

_JITTER_GRID_S = 0.1
_MIB = 1024 * 1024
_KIB = 1024


@dataclass(frozen=True, slots=True)
class RouteProfile:
    """Declarative, scheduler-independent link and rate-limit profile."""

    provider: str
    alias: str
    base_bandwidth_bps: float
    base_latency_s: float
    max_chunk_bytes: int | None = 16 * _MIB
    emits_quota_headers: bool = True
    rate_limit: int | None = None
    rate_window_s: float = 1.0
    rate_scope: RateLimitScope = RateLimitScope.PER_DESTINATION
    bandwidth_shifts: tuple[tuple[float, float, float], ...] = ()
    outage_windows: tuple[tuple[float, float], ...] = ()
    jitter_range_s: tuple[float, float] = (0.0, 0.0)
    outage_timeout_s: float = 0.25
    via_relay: bool = False

    @property
    def route_key(self) -> str:
        return f"{self.provider}:{self.alias}"


@dataclass(frozen=True, slots=True)
class ScenarioSpec:
    """Deterministic multi-route workload scenario definition."""

    scenario_id: str
    title: str
    description: str
    routes: tuple[RouteProfile, ...]
    file_chunk_sizes: tuple[tuple[int, ...], ...]
    num_workers: int = 4
    default_retry_delay: float = 0.25
    max_attempts_per_chunk: int = 30
    shared_uplink_bps: float | None = None
    relay_bottleneck_bps: float | None = None
    relay_bandwidth_shifts: tuple[tuple[float, float, float], ...] = ()
    relay_outage_windows: tuple[tuple[float, float], ...] = ()

    @property
    def total_bytes(self) -> int:
        return sum(sum(f) for f in self.file_chunk_sizes)

    @property
    def total_chunks(self) -> int:
        return sum(len(f) for f in self.file_chunk_sizes)


SCENARIO_IDS: tuple[str, ...] = (
    "equal_speeds",
    "one_fast_two_slow",
    "sudden_slowdown",
    "variable_latency",
    "temporary_outage",
    "rate_limit_responses",
    "route_recovery",
    "different_chunk_sizes",
    "multiple_concurrent_files",
    "large_transfers",
)


def _uniform_files(num_files: int, chunks_per_file: int, chunk_bytes: int) -> tuple[tuple[int, ...], ...]:
    return tuple(tuple(chunk_bytes for _ in range(chunks_per_file)) for _ in range(num_files))


SCENARIOS: dict[str, ScenarioSpec] = {
    "equal_speeds": ScenarioSpec(
        scenario_id="equal_speeds",
        title="Equal route speeds",
        description="Three homogeneous routes (2 MB/s, 40 ms RTT), no failures or 429s.",
        routes=(
            RouteProfile("discord", "tams-test-1", 2.0e6, 0.040, max_chunk_bytes=8 * _MIB),
            RouteProfile("discord", "tams-test-2", 2.0e6, 0.040, max_chunk_bytes=8 * _MIB),
            RouteProfile("r2", "tams-r2-1", 2.0e6, 0.040, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
        ),
        file_chunk_sizes=_uniform_files(1, 24, 512 * _KIB),
        num_workers=3,
    ),
    "one_fast_two_slow": ScenarioSpec(
        scenario_id="one_fast_two_slow",
        title="One fast route and two slow routes",
        description="Headerless R2 at 8 MB/s (15 ms) alongside two Discord routes at 0.8 MB/s (90 ms).",
        routes=(
            RouteProfile("discord", "tams-test-1", 0.8e6, 0.090, max_chunk_bytes=8 * _MIB),
            RouteProfile("discord", "tams-test-2", 0.8e6, 0.090, max_chunk_bytes=8 * _MIB),
            RouteProfile("r2", "tams-r2-1", 8.0e6, 0.015, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
        ),
        file_chunk_sizes=_uniform_files(1, 24, 512 * _KIB),
        num_workers=3,
    ),
    "sudden_slowdown": ScenarioSpec(
        scenario_id="sudden_slowdown",
        title="Sudden slowdown",
        description="Initially fastest route (6 MB/s) drops to 0.4 MB/s (250 ms) at t=0.8s.",
        routes=(
            RouteProfile(
                "r2", "tams-r2-1", 6.0e6, 0.020, emits_quota_headers=False,
                bandwidth_shifts=((0.8, 0.4e6, 0.250),),
            ),
            RouteProfile("discord", "tams-test-1", 2.5e6, 0.035, max_chunk_bytes=8 * _MIB),
            RouteProfile("seaweedfs", "sw-1", 2.5e6, 0.035, emits_quota_headers=False),
        ),
        file_chunk_sizes=_uniform_files(1, 30, 512 * _KIB),
        num_workers=3,
    ),
    "variable_latency": ScenarioSpec(
        scenario_id="variable_latency",
        title="Variable latency",
        description="Seeded time-indexed RTT jitter; Discord routes swing heavily (0–180 ms).",
        routes=(
            RouteProfile("discord", "tams-test-1", 2.5e6, 0.040, jitter_range_s=(0.0, 0.180)),
            RouteProfile("discord", "tams-test-2", 2.5e6, 0.040, jitter_range_s=(0.0, 0.180)),
            RouteProfile("r2", "tams-r2-1", 2.5e6, 0.035, emits_quota_headers=False, jitter_range_s=(0.0, 0.020)),
        ),
        file_chunk_sizes=_uniform_files(1, 24, 512 * _KIB),
        num_workers=3,
    ),
    "temporary_outage": ScenarioSpec(
        scenario_id="temporary_outage",
        title="Temporary outage",
        description="Primary Discord route experiences outage from t=0.6s to t=2.0s while peers remain up.",
        routes=(
            RouteProfile(
                "discord", "tams-test-1", 4.0e6, 0.025,
                outage_windows=((0.6, 2.0),), outage_timeout_s=0.20,
            ),
            RouteProfile("discord", "tams-test-2", 2.0e6, 0.040),
            RouteProfile("r2", "tams-r2-1", 2.0e6, 0.040, emits_quota_headers=False),
        ),
        file_chunk_sizes=_uniform_files(1, 28, 512 * _KIB),
        num_workers=3,
    ),
    "rate_limit_responses": ScenarioSpec(
        scenario_id="rate_limit_responses",
        title="Rate-limit responses",
        description="Discord per-dest quota (2 req / 0.8s) + Telegram shared GLOBAL quota (3 req / 1.0s) + R2.",
        routes=(
            RouteProfile(
                "discord", "tams-test-1", 3.0e6, 0.030,
                rate_limit=2, rate_window_s=0.80, rate_scope=RateLimitScope.PER_DESTINATION,
            ),
            RouteProfile(
                "telegram", "tams-test-1", 3.0e6, 0.035, emits_quota_headers=False,
                rate_limit=3, rate_window_s=1.00, rate_scope=RateLimitScope.GLOBAL,
            ),
            RouteProfile(
                "telegram", "tams-test-2", 3.0e6, 0.035, emits_quota_headers=False,
                rate_limit=3, rate_window_s=1.00, rate_scope=RateLimitScope.GLOBAL,
            ),
            RouteProfile("r2", "tams-r2-1", 2.5e6, 0.035, emits_quota_headers=False),
        ),
        file_chunk_sizes=_uniform_files(1, 24, 512 * _KIB),
        num_workers=4,
    ),
    "route_recovery": ScenarioSpec(
        scenario_id="route_recovery",
        title="Route recovery",
        description="Fast R2 route degrades at t=0.5s then recovers to 8 MB/s at t=2.0s.",
        routes=(
            RouteProfile(
                "r2", "tams-r2-1", 8.0e6, 0.015, emits_quota_headers=False,
                bandwidth_shifts=((0.5, 0.4e6, 0.220), (2.0, 8.0e6, 0.015)),
            ),
            RouteProfile("discord", "tams-test-1", 2.0e6, 0.045),
            RouteProfile("seaweedfs", "sw-1", 2.0e6, 0.045, emits_quota_headers=False),
        ),
        file_chunk_sizes=_uniform_files(1, 40, 512 * _KIB),
        num_workers=3,
    ),
    "different_chunk_sizes": ScenarioSpec(
        scenario_id="different_chunk_sizes",
        title="Different chunk sizes",
        description="Mixed 64 KiB, 256 KiB, 1 MiB, and 4 MiB chunks across heterogeneous routes.",
        routes=(
            RouteProfile("discord", "tams-test-1", 1.5e6, 0.060, max_chunk_bytes=8 * _MIB),
            RouteProfile("telegram", "tams-test-1", 2.5e6, 0.050, max_chunk_bytes=15 * _MIB, emits_quota_headers=False),
            RouteProfile("r2", "tams-r2-1", 6.0e6, 0.020, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
        ),
        file_chunk_sizes=(
            (
                64 * _KIB, 4 * _MIB, 256 * _KIB, 1 * _MIB, 64 * _KIB, 4 * _MIB,
                512 * _KIB, 2 * _MIB, 128 * _KIB, 4 * _MIB, 256 * _KIB, 1 * _MIB,
                64 * _KIB, 2 * _MIB, 512 * _KIB, 4 * _MIB,
            ),
        ),
        num_workers=3,
    ),
    "multiple_concurrent_files": ScenarioSpec(
        scenario_id="multiple_concurrent_files",
        title="Multiple concurrent files",
        description="Four concurrent files competing over shared route bandwidth and per-dest rate limits.",
        routes=(
            RouteProfile(
                "discord", "tams-test-1", 2.0e6, 0.050,
                rate_limit=4, rate_window_s=0.9, rate_scope=RateLimitScope.PER_DESTINATION,
            ),
            RouteProfile("discord", "tams-test-2", 1.0e6, 0.080),
            RouteProfile("r2", "tams-r2-1", 5.0e6, 0.020, emits_quota_headers=False),
            RouteProfile("seaweedfs", "sw-1", 3.0e6, 0.030, emits_quota_headers=False),
        ),
        file_chunk_sizes=(
            tuple(256 * _KIB for _ in range(8)),
            tuple(512 * _KIB for _ in range(6)),
            tuple(1 * _MIB for _ in range(4)),
            tuple(256 * _KIB for _ in range(10)),
        ),
        num_workers=4,
    ),
    "large_transfers": ScenarioSpec(
        scenario_id="large_transfers",
        title="Large transfers",
        description="128 MiB multi-provider transfer (64 x 2 MiB chunks) with asymmetric capacities and 429s.",
        routes=(
            RouteProfile(
                "discord", "tams-test-1", 2.0e6, 0.055, max_chunk_bytes=8 * _MIB,
                rate_limit=5, rate_window_s=1.0, rate_scope=RateLimitScope.PER_DESTINATION,
            ),
            RouteProfile("discord", "tams-test-2", 1.5e6, 0.070, max_chunk_bytes=8 * _MIB),
            RouteProfile("r2", "tams-r2-1", 10.0e6, 0.018, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
            RouteProfile("seaweedfs", "sw-1", 5.0e6, 0.025, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
        ),
        file_chunk_sizes=_uniform_files(1, 64, 2 * _MIB),
        num_workers=4,
    ),
}


class _StubSimAdapter:
    """Metadata stub adapter exposing declared ``ProviderCapabilities``."""

    def __init__(self, profile: RouteProfile) -> None:
        self.profile = profile

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.profile.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=(self.profile.provider in ("r2", "seaweedfs")),
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self.profile.max_chunk_bytes,
        )

    async def upload(self, destination: DestinationRef, chunk_id: int, data: bytes, **kwargs: Any):
        raise RuntimeError("Use run_simulated_transfer() for virtual-clock discrete-event simulation.")

    async def lookup(self, destination: DestinationRef, remote_id: str):
        raise NotImplementedError

    async def list_objects(self, destination: DestinationRef, *, limit: int = 100, cursor: str | None = None):
        raise NotImplementedError

    async def download(self, remote_ref: RemoteObjectRef):
        raise NotImplementedError

    async def delete(self, remote_ref: RemoteObjectRef):
        raise NotImplementedError


@dataclass(slots=True)
class _ActiveRequest:
    worker_id: int
    route_key: str
    profile: RouteProfile
    state_obj: Any
    file_id: int
    chunk_id: int
    size_bytes: int
    attempt: int
    dispatch_t: float
    last_route_key: str | None
    exclude_routes: set[str]
    rtt_remaining_s: float
    bytes_remaining: float
    outcome: Literal["ok", "429", "timeout"]
    retry_after_s: float | None = None
    rl_info: RateLimitInfo | None = None
    timeout_remaining_s: float = 0.0
    transmitting: bool = False


class SharedBandwidthNetwork:
    """Time-indexed, scheduler-independent network conditions (seed-deterministic)."""

    def __init__(self, scenario: ScenarioSpec, seed: int) -> None:
        self.scenario = scenario
        self.seed = seed
        self._profiles = {r.route_key: r for r in scenario.routes}
        self._jitter_cache: dict[tuple[str, int], float] = {}
        self._dest_buckets: dict[str, tuple[int, float]] = {}
        self._prov_buckets: dict[str, tuple[int, float]] = {}

        for r in scenario.routes:
            if r.rate_limit is not None:
                if r.rate_scope == RateLimitScope.GLOBAL:
                    self._prov_buckets.setdefault(r.provider, (r.rate_limit, r.rate_window_s))
                else:
                    self._dest_buckets[r.route_key] = (r.rate_limit, r.rate_window_s)

    def relay_state_at(self, t: float) -> tuple[float | None, float]:
        """Return ``(relay_cap_bps, added_latency_s)`` at virtual time ``t``."""
        cap = self.scenario.relay_bottleneck_bps
        added_lat = 0.0
        for shift_t, new_cap, extra_lat in sorted(self.scenario.relay_bandwidth_shifts, key=lambda x: x[0]):
            if t >= shift_t:
                cap = new_cap
                added_lat = extra_lat
        return cap, added_lat

    def relay_in_outage_at(self, t: float) -> bool:
        return any(start <= t < end for start, end in self.scenario.relay_outage_windows)

    def earliest_disruption_start(self) -> float | None:
        starts: list[float] = [s for s, _ in self.scenario.relay_outage_windows]
        starts.extend(s for s, _, _ in self.scenario.relay_bandwidth_shifts)
        for p in self._profiles.values():
            starts.extend(s for s, _ in p.outage_windows)
            starts.extend(s for s, _, _ in p.bandwidth_shifts)
        return min(starts) if starts else None

    def link_state_at(self, route_key: str, t: float) -> tuple[float, float]:
        """Return ``(bandwidth_bps, base_latency_s)`` at virtual time ``t``."""
        p = self._profiles[route_key]
        bw = p.base_bandwidth_bps
        lat = p.base_latency_s
        for shift_t, new_bw, new_lat in sorted(p.bandwidth_shifts, key=lambda x: x[0]):
            if t >= shift_t:
                bw = new_bw
                lat = new_lat
        return bw, lat

    def latency_at(self, route_key: str, t: float) -> float:
        """Return time-indexed ``L_i(t)`` independent of scheduler decisions."""
        _, base_lat = self.link_state_at(route_key, t)
        p = self._profiles[route_key]
        if p.via_relay:
            _, relay_lat = self.relay_state_at(t)
            base_lat += relay_lat
        j_lo, j_hi = p.jitter_range_s
        if j_hi <= j_lo:
            return base_lat
        slot = int(t / _JITTER_GRID_S)
        cache_key = (route_key, slot)
        jitter = self._jitter_cache.get(cache_key)
        if jitter is None:
            h = hashlib.blake2b(
                f"{self.seed}:{route_key}:{slot}".encode("utf-8"), digest_size=8
            ).digest()
            u = int.from_bytes(h, "big") / float(2**64 - 1)
            jitter = j_lo + u * (j_hi - j_lo)
            self._jitter_cache[cache_key] = jitter
        return base_lat + jitter

    def in_outage_at(self, route_key: str, t: float) -> bool:
        p = self._profiles[route_key]
        if p.via_relay and self.relay_in_outage_at(t):
            return True
        return any(start <= t < end for start, end in p.outage_windows)

    def next_boundary_after(self, t: float) -> float | None:
        nxt: float | None = None
        for shift_t, _, _ in self.scenario.relay_bandwidth_shifts:
            if shift_t > t + 1e-12 and (nxt is None or shift_t < nxt):
                nxt = shift_t
        for start, end in self.scenario.relay_outage_windows:
            if start > t + 1e-12 and (nxt is None or start < nxt):
                nxt = start
            if end > t + 1e-12 and (nxt is None or end < nxt):
                nxt = end
        for p in self._profiles.values():
            for shift_t, _, _ in p.bandwidth_shifts:
                if shift_t > t + 1e-12 and (nxt is None or shift_t < nxt):
                    nxt = shift_t
            for start, end in p.outage_windows:
                if start > t + 1e-12 and (nxt is None or start < nxt):
                    nxt = start
                if end > t + 1e-12 and (nxt is None or end < nxt):
                    nxt = end
        return nxt

    def compute_active_rates(self, tx_requests: list[_ActiveRequest], t: float) -> dict[int, float]:
        """Compute instantaneous transmit byte/s per active request under route, relay, and uplink caps."""
        if not tx_requests:
            return {}
        tx_by_route: dict[str, int] = {}
        relay_count = 0
        for req in tx_requests:
            tx_by_route[req.route_key] = tx_by_route.get(req.route_key, 0) + 1
            if req.profile.via_relay:
                relay_count += 1

        relay_cap, _ = self.relay_state_at(t)
        uplink_cap = self.scenario.shared_uplink_bps

        # Step 1: per-route processor sharing
        rates: dict[int, float] = {}
        for req in tx_requests:
            bw, _ = self.link_state_at(req.route_key, t)
            rates[id(req)] = max(1.0, bw / float(max(1, tx_by_route[req.route_key])))

        # Step 2: cap relayed requests jointly by relay bottleneck (water-filling proportional cap)
        if relay_cap is not None and relay_count > 0:
            relayed = [r for r in tx_requests if r.profile.via_relay]
            total_r = sum(rates[id(r)] for r in relayed)
            if total_r > relay_cap:
                scale = max(1.0, relay_cap) / total_r
                for r in relayed:
                    rates[id(r)] = max(1.0, rates[id(r)] * scale)

        # Step 3: cap all active requests jointly by shared client uplink
        if uplink_cap is not None:
            total_all = sum(rates[id(r)] for r in tx_requests)
            if total_all > uplink_cap:
                scale = max(1.0, uplink_cap) / total_all
                for r in tx_requests:
                    rates[id(r)] = max(1.0, rates[id(r)] * scale)

        return rates

    def consume_token(self, route_key: str, t: float) -> tuple[bool, RateLimitInfo | None]:
        """Check and consume a rate-limit token at virtual time ``t``."""
        p = self._profiles[route_key]
        if p.rate_limit is None:
            return True, None

        if p.rate_scope == RateLimitScope.GLOBAL:
            store = self._prov_buckets
            key = p.provider
        else:
            store = self._dest_buckets
            key = route_key

        rem, reset_at = store[key]
        if t >= reset_at:
            rem = p.rate_limit
            reset_at = t + p.rate_window_s
            store[key] = (rem, reset_at)

        reset_after = max(0.01, reset_at - t)
        if rem <= 0:
            rl = RateLimitInfo(
                limit=p.rate_limit,
                remaining=0,
                reset_after=reset_after,
                retry_after=reset_after,
                scope=p.rate_scope,
            )
            return False, rl

        rem -= 1
        store[key] = (rem, reset_at)
        rl_ok = (
            RateLimitInfo(
                limit=p.rate_limit,
                remaining=rem,
                reset_after=reset_after,
                scope=p.rate_scope,
            )
            if p.emits_quota_headers
            else None
        )
        return True, rl_ok


@dataclass(frozen=True, slots=True)
class SimRunResult:
    """Structured output for one deterministic simulation run."""

    scenario_id: str
    policy: str
    repetition: int
    seed: int
    files_count: int
    total_chunks: int
    total_bytes: int
    completion_time_s: float
    goodput_mbps: float
    total_attempts: int
    retry_count: int
    rate_limited_attempts: int
    failed_requests: int
    temporary_failures: int
    permanent_failures: int
    wait_time_seconds: float
    route_changes: int
    recovery_events: int
    recovery_time_seconds: float
    scheduling_overhead_seconds: float
    per_route_bytes: dict[str, int]
    per_route_chunks: dict[str, int]
    integrity_verified: bool
    mode: Literal["simulated"] = "simulated"
    timeline_samples: list[dict[str, float]] = field(default_factory=list)
    trace_events: list[dict[str, Any]] = field(default_factory=list)
    first_success_after_disruption_s: float | None = None
    shared_failure_detected: bool = False
    shared_failure_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _chunk_digest(seed: int, file_id: int, chunk_id: int, size_bytes: int) -> str:
    return hashlib.sha256(f"{seed}:{file_id}:{chunk_id}:{size_bytes}".encode("utf-8")).hexdigest()


def run_simulated_transfer(
    scenario: ScenarioSpec,
    policy: str,
    *,
    repetition: int = 1,
    seed: int = 6300,
    config_override: CompletionTimeConfig | None = None,
    record_timeline: bool = False,
    record_trace: bool = False,
) -> SimRunResult:
    """Execute one deterministic shared-bandwidth simulation using the real scheduler pools."""
    if policy not in (
        "rr",
        "tams_original",
        "tams",
        "tams_completion",
        "tams_ema",
        "tams_reliability",
        "tams_adaptive",
    ):
        raise ValueError(f"Unsupported policy {policy!r}.")

    sim_t = 0.0
    clock = lambda: sim_t
    net = SharedBandwidthNetwork(scenario, seed)
    routes = [
        RouteDescriptor(DestinationRef(p.provider, p.alias), _StubSimAdapter(p))
        for p in scenario.routes
    ]
    profiles_by_key = {p.route_key: p for p in scenario.routes}

    use_completion = policy in (
        "tams",
        "tams_completion",
        "tams_ema",
        "tams_reliability",
        "tams_adaptive",
    )
    if config_override is not None:
        ct_cfg = config_override
    else:
        ct_cfg = CompletionTimeConfig.for_policy(
            policy, default_retry_delay=scenario.default_retry_delay
        )
        if ct_cfg.exploration_seed is None:
            ct_cfg = CompletionTimeConfig(
                epsilon_bps=ct_cfg.epsilon_bps,
                default_latency_s=ct_cfg.default_latency_s,
                default_throughput_bps=ct_cfg.default_throughput_bps,
                stale_after_s=ct_cfg.stale_after_s,
                stale_decay_weight=ct_cfg.stale_decay_weight,
                latency_overhead_fraction=ct_cfg.latency_overhead_fraction,
                cold_start_probe_first=ct_cfg.cold_start_probe_first,
                default_retry_delay=ct_cfg.default_retry_delay,
                transient_backoff_s=ct_cfg.transient_backoff_s,
                use_ema=ct_cfg.use_ema,
                ema_alpha=ct_cfg.ema_alpha,
                use_reliability=ct_cfg.use_reliability,
                reliability_lambda=ct_cfg.reliability_lambda,
                failure_ema_alpha=ct_cfg.failure_ema_alpha,
                exploration_prob=ct_cfg.exploration_prob,
                exploration_seed=seed,
                fairness_penalty=ct_cfg.fairness_penalty,
                backoff_factor=ct_cfg.backoff_factor,
                max_backoff_s=ct_cfg.max_backoff_s,
                recovery_max_in_flight=ct_cfg.recovery_max_in_flight,
                recovery_ramp_successes=ct_cfg.recovery_ramp_successes,
                max_route_consecutive_failures=ct_cfg.max_route_consecutive_failures,
            )

    rr_pool = MultipathPool(
        routes, default_retry_delay=scenario.default_retry_delay, clock=clock
    )
    ct_pool = CompletionTimePool(
        routes, config=ct_cfg, clock=clock, rng=random.Random(seed)
    )

    # Interleave chunks across files when multiple concurrent files are present
    pending: deque[tuple[int, int, int, int, str | None, set[str]]] = deque()
    expected_digests: dict[tuple[int, int], str] = {}
    max_chunks = max((len(f) for f in scenario.file_chunk_sizes), default=0)
    for cid in range(max_chunks):
        for fid, f_chunks in enumerate(scenario.file_chunk_sizes):
            if cid < len(f_chunks):
                sz = f_chunks[cid]
                pending.append((fid, cid, sz, 0, None, set()))
                expected_digests[(fid, cid)] = _chunk_digest(seed, fid, cid, sz)

    committed: dict[tuple[int, int], str] = {}
    active: list[_ActiveRequest] = []
    worker_wake_at: dict[int, float | None] = {w: 0.0 for w in range(scenario.num_workers)}
    worker_waiting_item: dict[int, tuple[int, int, int, int, str | None, set[str]]] = {}

    total_attempts = 0
    retry_count = 0
    rate_limited = 0
    failed_requests = 0
    wait_time_s = 0.0
    route_changes = 0
    sched_overhead_s = 0.0
    per_route_bytes: dict[str, int] = {}
    per_route_chunks: dict[str, int] = {}
    rr_temp_fail = 0
    rr_perm_fail = 0
    timeline: list[dict[str, float]] = []
    trace_events: list[dict[str, Any]] = []
    next_sample_t = 0.25
    disruption_start_t = net.earliest_disruption_start()
    first_success_after_disruption: float | None = None
    all_routes_relayed = bool(scenario.routes) and all(r.via_relay for r in scenario.routes)
    saw_relay_outage = False

    loop = asyncio.new_event_loop()
    try:
        def _dispatch_worker(wid: int) -> bool:
            nonlocal sched_overhead_s, wait_time_s
            if wid in worker_waiting_item:
                item = worker_waiting_item.pop(wid)
            elif pending:
                item = pending.popleft()
            else:
                worker_wake_at[wid] = None
                return False

            fid, cid, sz, attempt, last_rk, excl = item
            attempt += 1
            if attempt > scenario.max_attempts_per_chunk:
                raise RuntimeError(
                    f"Simulated chunk (file={fid}, chunk={cid}) exceeded {scenario.max_attempts_per_chunk} attempts "
                    f"under policy={policy!r} in scenario={scenario.scenario_id!r}."
                )

            if use_completion:
                t0 = time.perf_counter()
                state, sleep_s, has_cap = loop.run_until_complete(
                    ct_pool.acquire_route(sz, exclude_routes=excl)
                )
                sched_overhead_s += time.perf_counter() - t0
                if not has_cap:
                    raise RuntimeError(f"No capable route left for chunk {(fid, cid)}.")
                if state is None:
                    worker_waiting_item[wid] = (fid, cid, sz, attempt - 1, last_rk, excl)
                    worker_wake_at[wid] = sim_t + max(0.01, sleep_s)
                    wait_time_s += max(0.01, sleep_s)
                    return False
            elif policy == "tams_original":
                t0 = time.perf_counter()
                state, sleep_s, has_cap = loop.run_until_complete(
                    rr_pool.acquire_route(sz, exclude_routes=excl)
                )
                sched_overhead_s += time.perf_counter() - t0
                if not has_cap:
                    raise RuntimeError(f"No capable route left for chunk {(fid, cid)}.")
                if state is None:
                    worker_waiting_item[wid] = (fid, cid, sz, attempt - 1, last_rk, excl)
                    worker_wake_at[wid] = sim_t + max(0.01, sleep_s)
                    wait_time_s += max(0.01, sleep_s)
                    return False
            else:
                t0 = time.perf_counter()
                state = loop.run_until_complete(rr_pool.acquire_static_rr(cid, sz))
                sched_overhead_s += time.perf_counter() - t0

            rk = state.route.route_key
            prof = profiles_by_key[rk]
            worker_wake_at[wid] = None

            if net.in_outage_at(rk, sim_t):
                if prof.via_relay and net.relay_in_outage_at(sim_t):
                    saw_relay_outage = True
                active.append(
                    _ActiveRequest(
                        wid, rk, prof, state, fid, cid, sz, attempt, sim_t, last_rk, set(excl),
                        rtt_remaining_s=0.0, bytes_remaining=0.0,
                        outcome="timeout", timeout_remaining_s=prof.outage_timeout_s,
                    )
                )
                return True

            token_ok, rl_info = net.consume_token(rk, sim_t)
            lat = net.latency_at(rk, sim_t)
            if not token_ok:
                active.append(
                    _ActiveRequest(
                        wid, rk, prof, state, fid, cid, sz, attempt, sim_t, last_rk, set(excl),
                        rtt_remaining_s=lat, bytes_remaining=0.0,
                        outcome="429", retry_after_s=(rl_info.retry_after if rl_info else scenario.default_retry_delay),
                        rl_info=rl_info,
                    )
                )
                return True

            active.append(
                _ActiveRequest(
                    wid, rk, prof, state, fid, cid, sz, attempt, sim_t, last_rk, set(excl),
                    rtt_remaining_s=lat, bytes_remaining=float(sz),
                    outcome="ok", rl_info=rl_info,
                )
            )
            return True

        while True:
            # Dispatch any ready idle worker at current sim_t
            progressed = True
            while progressed:
                progressed = False
                for wid in range(scenario.num_workers):
                    wt = worker_wake_at[wid]
                    if wt is not None and wt <= sim_t + 1e-12:
                        if _dispatch_worker(wid):
                            progressed = True

            if not active and not pending and not worker_waiting_item:
                break

            # Determine next event dt across active requests, worker wakeups, and network shifts
            dt_candidates: list[float] = []
            tx_reqs = [req for req in active if req.outcome == "ok" and req.rtt_remaining_s <= 1e-12]
            active_rates = net.compute_active_rates(tx_reqs, sim_t)

            for req in active:
                if req.outcome == "timeout":
                    dt_candidates.append(max(1e-6, req.timeout_remaining_s))
                elif req.rtt_remaining_s > 1e-12:
                    dt_candidates.append(max(1e-6, req.rtt_remaining_s))
                else:
                    rate = max(1.0, active_rates.get(id(req), 1.0))
                    dt_candidates.append(max(1e-6, req.bytes_remaining / rate))

            for wt in worker_wake_at.values():
                if wt is not None and wt > sim_t + 1e-12:
                    dt_candidates.append(wt - sim_t)

            if active:
                bnd = net.next_boundary_after(sim_t)
                if bnd is not None:
                    dt_candidates.append(bnd - sim_t)

            if not dt_candidates:
                break
            dt = min(dt_candidates)
            if dt <= 0.0:
                dt = 1e-6

            # Advance all active requests over [sim_t, sim_t + dt]
            next_t = sim_t + dt
            finished: list[_ActiveRequest] = []
            still_active: list[_ActiveRequest] = []
            for req in active:
                if req.outcome == "timeout":
                    req.timeout_remaining_s -= dt
                    if req.timeout_remaining_s <= 1e-9:
                        finished.append(req)
                    else:
                        still_active.append(req)
                elif req.outcome == "429":
                    req.rtt_remaining_s -= dt
                    if req.rtt_remaining_s <= 1e-9:
                        finished.append(req)
                    else:
                        still_active.append(req)
                else:
                    if net.in_outage_at(req.route_key, sim_t):
                        if req.profile.via_relay and net.relay_in_outage_at(sim_t):
                            saw_relay_outage = True
                        req.outcome = "timeout"
                        req.timeout_remaining_s = 0.0
                        finished.append(req)
                    elif req.rtt_remaining_s > 1e-12:
                        req.rtt_remaining_s -= dt
                        if req.rtt_remaining_s <= 1e-9:
                            req.rtt_remaining_s = 0.0
                            req.transmitting = True
                        if req.bytes_remaining <= 1e-9 and req.rtt_remaining_s <= 1e-9:
                            finished.append(req)
                        else:
                            still_active.append(req)
                    else:
                        rate = max(1.0, active_rates.get(id(req), 1.0))
                        req.bytes_remaining -= rate * dt
                        if req.bytes_remaining <= 1e-6:
                            finished.append(req)
                        else:
                            still_active.append(req)

            sim_t = next_t
            active = still_active

            if record_timeline and sim_t >= next_sample_t:
                done_bytes = sum(per_route_bytes.values())
                mbps = (done_bytes * 8.0) / (sim_t * 1_000_000.0) if sim_t > 0 else 0.0
                timeline.append({"t": round(sim_t, 3), "cum_bytes": float(done_bytes), "goodput_mbps": round(mbps, 3)})
                next_sample_t = sim_t + 0.25

            for req in finished:
                total_attempts += 1
                if req.attempt > 1:
                    retry_count += 1
                if req.last_route_key is not None and req.route_key != req.last_route_key:
                    route_changes += 1

                dest = DestinationRef(req.profile.provider, req.profile.alias)
                elapsed_ms = max(0.1, (sim_t - req.dispatch_t) * 1000.0)
                if req.outcome == "ok":
                    ref = RemoteObjectRef(
                        provider=req.profile.provider,
                        destination_alias=req.profile.alias,
                        remote_id=f"sim-{req.file_id}-{req.chunk_id}",
                        size_bytes=req.size_bytes,
                        checksum_sha256=_chunk_digest(seed, req.file_id, req.chunk_id, req.size_bytes),
                    )
                    res: ProviderResult[object] = ProviderResult(
                        ProviderOperation.UPLOAD, dest, True, req.dispatch_t, sim_t, elapsed_ms,
                        value=ref, bytes_transferred=req.size_bytes, status_code=200, rate_limit=req.rl_info,
                    )
                elif req.outcome == "429":
                    rate_limited += 1
                    res = ProviderResult(
                        ProviderOperation.UPLOAD, dest, False, req.dispatch_t, sim_t, elapsed_ms,
                        status_code=429, rate_limit=req.rl_info,
                        error=ProviderError(ProviderErrorCode.RATE_LIMITED, "Simulated 429", True, 429, req.rl_info),
                    )
                else:
                    failed_requests += 1
                    res = ProviderResult(
                        ProviderOperation.UPLOAD, dest, False, req.dispatch_t, sim_t, elapsed_ms,
                        error=ProviderError(ProviderErrorCode.TIMEOUT, "Simulated outage timeout", True),
                    )

                t_rec = time.perf_counter()
                if use_completion:
                    loop.run_until_complete(
                        ct_pool.record_outcome(
                            req.state_obj, res, chunk_bytes=req.size_bytes, elapsed_s=sim_t - req.dispatch_t
                        )
                    )
                else:
                    loop.run_until_complete(rr_pool.record_outcome(req.state_obj, res))
                sched_overhead_s += time.perf_counter() - t_rec

                if req.outcome == "ok":
                    if (
                        disruption_start_t is not None
                        and sim_t >= disruption_start_t
                        and first_success_after_disruption is None
                    ):
                        first_success_after_disruption = sim_t
                    ck = (req.file_id, req.chunk_id)
                    if ck not in committed:
                        committed[ck] = _chunk_digest(seed, req.file_id, req.chunk_id, req.size_bytes)
                        per_route_bytes[req.route_key] = per_route_bytes.get(req.route_key, 0) + req.size_bytes
                        per_route_chunks[req.route_key] = per_route_chunks.get(req.route_key, 0) + 1
                    worker_wake_at[req.worker_id] = sim_t
                else:
                    kind = classify_failure(res)
                    if not use_completion:
                        if kind in ("permanent_route", "permanent_payload"):
                            rr_perm_fail += 1
                        else:
                            rr_temp_fail += 1
                    pending.appendleft((req.file_id, req.chunk_id, req.size_bytes, req.attempt, req.route_key, req.exclude_routes))
                    if policy == "rr" and req.outcome == "429":
                        delay = req.retry_after_s or scenario.default_retry_delay
                        wait_time_s += delay
                        worker_wake_at[req.worker_id] = sim_t + delay
                    else:
                        worker_wake_at[req.worker_id] = sim_t

                if record_trace:
                    bw_now, _ = net.link_state_at(req.route_key, sim_t)
                    trace_events.append(
                        {
                            "t_dispatch": round(req.dispatch_t, 4),
                            "t_complete": round(sim_t, 4),
                            "chunk_id": int(req.chunk_id),
                            "file_id": int(req.file_id),
                            "route_key": req.route_key,
                            "provider": req.profile.provider,
                            "size_bytes": int(req.size_bytes),
                            "outcome": req.outcome,
                            "latency_ms": round(elapsed_ms, 1),
                            "bandwidth_mbps": round((bw_now * 8.0) / 1_000_000.0, 2),
                            "retry_after_s": (
                                round(float(req.retry_after_s), 3)
                                if req.retry_after_s is not None
                                else None
                            ),
                            "rerouted": bool(
                                req.last_route_key is not None and req.route_key != req.last_route_key
                            ),
                            "prev_route_key": req.last_route_key,
                            "active_on_route": sum(
                                1 for r_act in active if r_act.route_key == req.route_key
                            ) + 1,
                            "cumulative_bytes": int(sum(per_route_bytes.values())),
                        }
                    )
    finally:
        loop.close()

    total_bytes = scenario.total_bytes
    integrity_ok = (committed == expected_digests) and (sum(per_route_bytes.values()) == total_bytes)
    goodput_mbps = (total_bytes * 8.0) / (sim_t * 1_000_000.0) if sim_t > 0 else 0.0

    return SimRunResult(
        scenario_id=scenario.scenario_id,
        policy=policy,
        repetition=repetition,
        seed=seed,
        files_count=len(scenario.file_chunk_sizes),
        total_chunks=scenario.total_chunks,
        total_bytes=total_bytes,
        completion_time_s=round(sim_t, 6),
        goodput_mbps=round(goodput_mbps, 4),
        total_attempts=total_attempts,
        retry_count=retry_count,
        rate_limited_attempts=rate_limited,
        failed_requests=failed_requests,
        temporary_failures=(ct_pool.temporary_failures if use_completion else rr_temp_fail),
        permanent_failures=(ct_pool.permanent_failures if use_completion else rr_perm_fail),
        wait_time_seconds=round(wait_time_s, 6),
        route_changes=route_changes,
        recovery_events=(ct_pool.recovery_events if use_completion else 0),
        recovery_time_seconds=round(ct_pool.total_recovery_time_s if use_completion else 0.0, 6),
        scheduling_overhead_seconds=round(sched_overhead_s, 6),
        per_route_bytes=per_route_bytes,
        per_route_chunks=per_route_chunks,
        integrity_verified=integrity_ok,
        mode="simulated",
        timeline_samples=timeline,
        trace_events=trace_events,
        first_success_after_disruption_s=(
            round(first_success_after_disruption, 6)
            if first_success_after_disruption is not None
            else None
        ),
        shared_failure_detected=bool(all_routes_relayed and saw_relay_outage),
        shared_failure_reason=(
            "All active routes share one relay failure domain"
            if (all_routes_relayed and saw_relay_outage)
            else None
        ),
    )


def run_scenario_repetitions(
    scenario_id: str,
    policies: list[str],
    *,
    repetitions: int = 10,
    base_seed: int = 6300,
    record_timeline: bool = False,
) -> list[SimRunResult]:
    """Run paired deterministic simulations for ``policies`` over ``repetitions`` seeds."""
    if repetitions < 1:
        raise ValueError("repetitions must be >= 1.")
    spec = SCENARIOS[scenario_id]
    results: list[SimRunResult] = []
    for rep in range(1, repetitions + 1):
        seed = base_seed + rep
        for pol in policies:
            results.append(
                run_simulated_transfer(
                    spec, pol, repetition=rep, seed=seed, record_timeline=record_timeline
                )
            )
    return results


def build_live_alternating_order(policies: list[str], repetitions: int) -> list[list[str]]:
    """Alternate policy execution order across repetitions for fair live comparisons."""
    if not policies or repetitions < 1:
        return []
    n = len(policies)
    return [list(policies[r % n :]) + list(policies[: r % n]) for r in range(repetitions)]
