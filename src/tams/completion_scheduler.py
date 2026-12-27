"""Custom predicted completion-time scheduler for TAMS (Phase 60).

Implements the configurable completion-time model:

    E_i = L_i + C / max(B_i, epsilon) + Q_i + W_i

where:
    - L_i: estimated fixed request latency in seconds
    - C:   next chunk size in bytes
    - B_i: estimated throughput in bytes per second
    - Q_i: predicted remaining queued in-flight work in seconds (net of W_i)
    - W_i: remaining mandatory cooldown / token-reset wait time in seconds
    - epsilon: positive lower bound preventing division by zero

Design invariants:
    - Zero double-counting between L_i and C / B_i when decomposing transfer times.
    - Zero double-counting between Q_i and mandatory wait W_i (Q_i + W_i = max(raw_Q_i, W_i)).
    - Mandatory provider waits (W_i > 0) are strictly honored; routes are never
      dispatched early while dormant or exhausted.
    - Cold-start, missing, and stale observations degrade safely to neutral peer/default priors.
"""

from __future__ import annotations

import asyncio
import random
import statistics
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from tams.contracts import ProviderErrorCode, ProviderResult, RateLimitScope

FailureKind = Literal["none", "temporary", "permanent_route", "permanent_payload"]


def classify_failure(result: ProviderResult[object]) -> FailureKind:
    """Classify a provider result into none, temporary, permanent_route, or permanent_payload."""
    if result.ok:
        return "none"
    if result.is_rate_limited:
        return "temporary"
    code = result.error.code if result.error is not None else ProviderErrorCode.UNKNOWN
    if code == ProviderErrorCode.PAYLOAD_TOO_LARGE:
        return "permanent_payload"
    if code in (
        ProviderErrorCode.AUTH_ERROR,
        ProviderErrorCode.UNSUPPORTED,
        ProviderErrorCode.NOT_FOUND,
    ):
        return "permanent_route"
    return "temporary"


@dataclass(frozen=True, slots=True)
class CompletionTimeConfig:
    """Configurable parameters for the Phase 60 completion-time model."""

    epsilon_bps: float = 1.0
    default_latency_s: float = 0.05
    default_throughput_bps: float = 2_000_000.0
    stale_after_s: float = 30.0
    stale_decay_weight: float = 0.5
    latency_overhead_fraction: float = 0.15
    cold_start_probe_first: bool = True
    default_retry_delay: float = 0.5
    transient_backoff_s: float = 0.15
    use_ema: bool = False
    ema_alpha: float = 0.25
    use_reliability: bool = False
    reliability_lambda: float = 1.5
    failure_ema_alpha: float | None = None
    exploration_prob: float = 0.0
    exploration_seed: int | None = None
    fairness_penalty: float = 0.0
    backoff_factor: float = 2.0
    max_backoff_s: float = 30.0
    recovery_max_in_flight: int = 1
    recovery_ramp_successes: int = 2
    max_route_consecutive_failures: int | None = None

    def __post_init__(self) -> None:
        if self.epsilon_bps <= 0:
            raise ValueError("epsilon_bps must be positive.")
        if self.default_latency_s < 0:
            raise ValueError("default_latency_s must be non-negative.")
        if self.default_throughput_bps <= 0:
            raise ValueError("default_throughput_bps must be positive.")
        if self.stale_after_s <= 0:
            raise ValueError("stale_after_s must be positive.")
        if not (0.0 <= self.stale_decay_weight <= 1.0):
            raise ValueError("stale_decay_weight must be between 0.0 and 1.0.")
        if not (0.0 <= self.latency_overhead_fraction <= 0.5):
            raise ValueError("latency_overhead_fraction must be between 0.0 and 0.5.")
        if self.default_retry_delay <= 0:
            raise ValueError("default_retry_delay must be positive.")
        if self.transient_backoff_s < 0:
            raise ValueError("transient_backoff_s must be non-negative.")
        if not (0.0 < self.ema_alpha <= 1.0):
            raise ValueError("ema_alpha must be in (0.0, 1.0].")
        if self.reliability_lambda < 0.0:
            raise ValueError("reliability_lambda must be non-negative.")
        if self.failure_ema_alpha is not None and not (0.0 < self.failure_ema_alpha <= 1.0):
            raise ValueError("failure_ema_alpha must be in (0.0, 1.0].")
        if not (0.0 <= self.exploration_prob <= 1.0):
            raise ValueError("exploration_prob must be between 0.0 and 1.0.")
        if not (0.0 <= self.fairness_penalty <= 1.0):
            raise ValueError("fairness_penalty must be between 0.0 and 1.0.")
        if self.backoff_factor < 1.0:
            raise ValueError("backoff_factor must be >= 1.0.")
        if self.max_backoff_s < self.transient_backoff_s:
            raise ValueError("max_backoff_s must be >= transient_backoff_s.")
        if self.recovery_max_in_flight < 1:
            raise ValueError("recovery_max_in_flight must be >= 1.")
        if self.recovery_ramp_successes < 1:
            raise ValueError("recovery_ramp_successes must be >= 1.")
        if self.max_route_consecutive_failures is not None and self.max_route_consecutive_failures < 1:
            raise ValueError("max_route_consecutive_failures must be >= 1 when set.")

    @classmethod
    def for_policy(
        cls,
        policy: str,
        *,
        default_retry_delay: float = 0.5,
    ) -> CompletionTimeConfig:
        """Return ablation preset config matching the named scheduler policy."""
        pol = policy.strip().lower()
        if pol == "tams_completion":
            return cls(
                default_retry_delay=default_retry_delay,
                use_ema=False,
                use_reliability=False,
                exploration_prob=0.0,
            )
        if pol == "tams_ema":
            return cls(
                default_retry_delay=default_retry_delay,
                use_ema=True,
                ema_alpha=0.25,
                use_reliability=False,
                exploration_prob=0.0,
            )
        if pol == "tams_reliability":
            return cls(
                default_retry_delay=default_retry_delay,
                use_ema=True,
                ema_alpha=0.25,
                use_reliability=True,
                reliability_lambda=1.5,
                exploration_prob=0.0,
            )
        # Default "tams" and "tams_adaptive": full adaptive configuration
        return cls(
            default_retry_delay=default_retry_delay,
            use_ema=True,
            ema_alpha=0.25,
            use_reliability=True,
            reliability_lambda=1.5,
            exploration_prob=0.05,
        )


@dataclass(frozen=True, slots=True)
class RouteScore:
    """Breakdown of predicted completion time E_i and reliability score R_i."""

    route_key: str
    latency_s: float
    transfer_s: float
    queued_work_s: float
    wait_s: float
    predicted_completion_s: float
    is_cold: bool
    is_stale: bool
    eligible_now: bool
    failure_rate: float = 0.0
    reliability_score: float = 0.0
    in_flight: int = 0
    in_flight_bytes: int = 0
    recovering: bool = False
    consecutive_failures: int = 0


def update_ema(prev: float | None, sample: float, alpha: float) -> float:
    """Compute ``x_hat = alpha * sample + (1 - alpha) * prev``."""
    if not (0.0 < alpha <= 1.0):
        raise ValueError("alpha must be in (0.0, 1.0].")
    s = float(sample)
    if prev is None:
        return s
    return float(alpha) * s + (1.0 - float(alpha)) * float(prev)


def compute_reliability_score(
    predicted_completion_s: float,
    failure_rate: float,
    *,
    reliability_lambda: float = 1.5,
) -> float:
    """Compute ``R_i = E_i * (1 + lambda * F_i)`` with ``F_i`` bounded to ``[0, 1]``."""
    if reliability_lambda < 0.0:
        raise ValueError("reliability_lambda must be non-negative.")
    f_bounded = min(1.0, max(0.0, float(failure_rate)))
    return max(0.0, float(predicted_completion_s)) * (1.0 + float(reliability_lambda) * f_bounded)


def compute_completion_time(
    latency_s: float,
    chunk_size_bytes: int,
    throughput_bps: float,
    queued_work_s: float,
    wait_s: float,
    *,
    epsilon_bps: float = 1.0,
) -> float:
    """Compute ``E_i = L_i + C / max(B_i, epsilon) + Q_i + W_i``."""
    if epsilon_bps <= 0:
        raise ValueError("epsilon_bps must be positive.")
    if chunk_size_bytes < 0:
        raise ValueError("chunk_size_bytes must be non-negative.")
    lat = max(0.0, float(latency_s))
    q_s = max(0.0, float(queued_work_s))
    w_s = max(0.0, float(wait_s))
    eff_bw = max(float(throughput_bps), float(epsilon_bps))
    transfer_s = float(chunk_size_bytes) / eff_bw
    return lat + transfer_s + q_s + w_s


def decompose_transfer_observation(
    duration_s: float,
    size_bytes: int,
    *,
    prev_size_bytes: int | None = None,
    prev_duration_s: float | None = None,
    default_latency_s: float = 0.05,
    overhead_fraction: float = 0.15,
) -> tuple[float, float | None]:
    """Split observed request duration into ``(L_obs, B_obs)`` without double-counting.

    Guarantees ``L_obs + size_bytes / B_obs == duration_s`` whenever ``B_obs``
    is returned. When ``size_bytes == 0``, returns ``(duration_s, None)`` so
    pure latency probes never inject fabricated throughput.
    """
    dur = float(duration_s)
    if dur <= 0.0:
        return max(0.0, float(default_latency_s)), None
    if size_bytes <= 0:
        return dur, None

    if (
        prev_size_bytes is not None
        and prev_duration_s is not None
        and prev_size_bytes > 0
        and prev_duration_s > 0.0
        and size_bytes != prev_size_bytes
    ):
        delta_bytes = size_bytes - prev_size_bytes
        delta_t = dur - prev_duration_s
        if delta_bytes != 0 and (delta_t / delta_bytes) > 0.0:
            bw_obs = float(delta_bytes) / float(delta_t)
            lat_obs = max(0.0, dur - (float(size_bytes) / bw_obs))
            if lat_obs < dur:
                return lat_obs, bw_obs

    lat_obs = min(max(0.0, float(default_latency_s)), dur * float(overhead_fraction))
    if lat_obs >= dur:
        lat_obs = dur * float(overhead_fraction)
    transfer_s = max(dur - lat_obs, 1e-6)
    bw_obs = float(size_bytes) / transfer_s
    return lat_obs, bw_obs


@dataclass(slots=True)
class CompletionRouteState:
    """Mutable per-route rate-limit, concurrency, and observation state."""

    route: Any
    index: int
    limit: int | None = None
    remaining_tokens: int | None = None
    reset_at_mono: float | None = None
    dormant_until_mono: float = 0.0
    disabled: bool = False
    successes: int = 0
    rate_limits: int = 0
    errors: int = 0
    observed_latency_s: float | None = None
    observed_throughput_bps: float | None = None
    last_observation_mono: float | None = None
    last_size_bytes: int | None = None
    last_duration_s: float | None = None
    observations: int = 0
    in_flight: int = 0
    in_flight_bytes: int = 0
    busy_since_mono: float | None = None
    failure_rate_ema: float = 0.0
    total_bytes_sent: int = 0
    consecutive_failures: int = 0
    recovering: bool = False
    recovery_successes: int = 0
    degraded_since_mono: float | None = None

    def supports_size(self, size_bytes: int) -> bool:
        caps = getattr(self.route.adapter, "capabilities", None)
        cap = getattr(caps, "max_chunk_bytes", None) if caps is not None else None
        return cap is None or size_bytes <= cap


class CompletionTimePool:
    """Selects eligible routes minimizing predicted completion time E_i."""

    def __init__(
        self,
        routes: list[Any],
        *,
        config: CompletionTimeConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        if not routes:
            raise ValueError("CompletionTimePool requires at least one route.")
        self.config = config or CompletionTimeConfig()
        self._clock = clock
        self._rng = (
            rng
            if rng is not None
            else (
                random.Random(self.config.exploration_seed)
                if self.config.exploration_seed is not None
                else random.Random()
            )
        )
        self._states = [CompletionRouteState(route=r, index=i) for i, r in enumerate(routes)]
        self._provider_dormant_until: dict[str, float] = {}
        self._lock = asyncio.Lock()
        self.exploration_dispatches: int = 0
        self.recovery_events: int = 0
        self.total_recovery_time_s: float = 0.0
        self.temporary_failures: int = 0
        self.permanent_failures: int = 0

    @property
    def states(self) -> list[CompletionRouteState]:
        return list(self._states)

    def _refresh_token_bucket(self, state: CompletionRouteState, now: float) -> float:
        provider = state.route.destination.provider
        prov_wake = self._provider_dormant_until.get(provider, 0.0)
        effective_dormant = max(state.dormant_until_mono, prov_wake)

        if (
            state.reset_at_mono is not None
            and now >= state.reset_at_mono
            and effective_dormant <= now
        ):
            state.remaining_tokens = state.limit
            state.reset_at_mono = None

        if state.remaining_tokens == 0:
            wake = state.reset_at_mono or (now + self.config.default_retry_delay)
            effective_dormant = max(effective_dormant, wake)

        return max(0.0, effective_dormant - now)

    def _peer_priors(self, now: float) -> tuple[float, float]:
        fresh_lats = [
            s.observed_latency_s
            for s in self._states
            if not s.disabled
            and s.observed_latency_s is not None
            and s.last_observation_mono is not None
            and (now - s.last_observation_mono) <= self.config.stale_after_s
        ]
        fresh_bws = [
            s.observed_throughput_bps
            for s in self._states
            if not s.disabled
            and s.observed_throughput_bps is not None
            and s.last_observation_mono is not None
            and (now - s.last_observation_mono) <= self.config.stale_after_s
        ]
        prior_l = float(statistics.median(fresh_lats)) if fresh_lats else self.config.default_latency_s
        prior_b = (
            float(statistics.median(fresh_bws)) if fresh_bws else self.config.default_throughput_bps
        )
        return prior_l, max(prior_b, self.config.epsilon_bps)

    def score_route(
        self,
        state: CompletionRouteState,
        chunk_size_bytes: int,
        *,
        now: float | None = None,
    ) -> RouteScore:
        """Compute current ``RouteScore`` breakdown without mutating dispatch counts."""
        ts = self._clock() if now is None else now
        wait_s = self._refresh_token_bucket(state, ts)
        prior_l, prior_b = self._peer_priors(ts)

        is_cold = (
            state.observed_latency_s is None
            or state.observed_throughput_bps is None
            or state.last_observation_mono is None
        )
        is_stale = False
        if is_cold:
            lat_i = state.observed_latency_s if state.observed_latency_s is not None else prior_l
            bw_i = (
                state.observed_throughput_bps
                if state.observed_throughput_bps is not None
                else prior_b
            )
        elif (ts - state.last_observation_mono) > self.config.stale_after_s:
            is_stale = True
            w = self.config.stale_decay_weight
            lat_i = (1.0 - w) * state.observed_latency_s + w * prior_l
            bw_i = (1.0 - w) * state.observed_throughput_bps + w * prior_b
        else:
            lat_i = state.observed_latency_s
            bw_i = state.observed_throughput_bps

        bw_eff = max(float(bw_i), self.config.epsilon_bps)
        if state.in_flight <= 0:
            raw_queue_s = 0.0
        else:
            elapsed_busy = (
                max(0.0, ts - state.busy_since_mono)
                if state.busy_since_mono is not None
                else 0.0
            )
            total_in_flight_work = (state.in_flight * lat_i) + (
                float(state.in_flight_bytes) / bw_eff
            )
            raw_queue_s = max(0.0, total_in_flight_work - elapsed_busy)

        # Prevent double-counting mandatory wait W_i with queued work Q_i:
        # Q_i + W_i == max(raw_queue_s, W_i).
        queued_work_s = max(0.0, raw_queue_s - wait_s)
        predicted = compute_completion_time(
            lat_i,
            chunk_size_bytes,
            bw_eff,
            queued_work_s,
            wait_s,
            epsilon_bps=self.config.epsilon_bps,
        )
        transfer_s = float(chunk_size_bytes) / bw_eff
        f_i = min(1.0, max(0.0, state.failure_rate_ema))
        rel_score = (
            compute_reliability_score(
                predicted, f_i, reliability_lambda=self.config.reliability_lambda
            )
            if self.config.use_reliability
            else predicted
        )
        if self.config.fairness_penalty > 0.0:
            total_bytes = sum(s.total_bytes_sent for s in self._states)
            if total_bytes > 0:
                share = float(state.total_bytes_sent) / float(total_bytes)
                rel_score *= 1.0 + self.config.fairness_penalty * share

        return RouteScore(
            route_key=state.route.route_key,
            latency_s=lat_i,
            transfer_s=transfer_s,
            queued_work_s=queued_work_s,
            wait_s=wait_s,
            predicted_completion_s=predicted,
            is_cold=is_cold,
            is_stale=is_stale,
            eligible_now=(wait_s <= 0.0),
            failure_rate=f_i,
            reliability_score=rel_score,
            in_flight=state.in_flight,
            in_flight_bytes=state.in_flight_bytes,
            recovering=state.recovering,
            consecutive_failures=state.consecutive_failures,
        )

    def snapshot_scores(self, chunk_size_bytes: int) -> list[RouteScore]:
        now = self._clock()
        return [self.score_route(s, chunk_size_bytes, now=now) for s in self._states]

    async def acquire_route(
        self,
        size_bytes: int,
        *,
        exclude_routes: set[str] | None = None,
        include_routes: set[str] | None = None,
        exclude_providers: set[str] | None = None,
    ) -> tuple[CompletionRouteState | None, float, bool]:
        """Select eligible route with lowest predicted completion time E_i."""
        excluded = exclude_routes or set()
        excl_provs = {p.lower() for p in (exclude_providers or set())}
        async with self._lock:
            now = self._clock()
            capable = [
                s
                for s in self._states
                if not s.disabled
                and s.supports_size(size_bytes)
                and s.route.route_key not in excluded
                and (include_routes is None or s.route.route_key in include_routes)
                and s.route.destination.provider.lower() not in excl_provs
            ]
            if not capable:
                return None, 0.0, False

            scored = [(s, self.score_route(s, size_bytes, now=now)) for s in capable]
            ready = [(s, sc) for s, sc in scored if sc.eligible_now]

            if not ready:
                min_wait = min(sc.wait_s for _, sc in scored)
                return None, max(0.01, min_wait), True

            # Enforce gradual restoration concurrency cap on recovering routes.
            dispatchable = [
                (s, sc)
                for s, sc in ready
                if (not s.recovering) or (s.in_flight < self.config.recovery_max_in_flight)
            ]
            if not dispatchable:
                return None, 0.02, True

            chosen_state: CompletionRouteState | None = None
            if self.config.cold_start_probe_first:
                unprobed = [
                    (s, sc) for s, sc in dispatchable if s.observations == 0 and s.in_flight == 0
                ]
                if unprobed:
                    chosen_state, _ = min(unprobed, key=lambda pair: (pair[0].errors, pair[0].index))

            if chosen_state is None and self.config.exploration_prob > 0.0:
                stale_ready = [
                    (s, sc)
                    for s, sc in dispatchable
                    if sc.is_stale and not sc.is_cold and s.in_flight == 0
                ]
                if stale_ready and self._rng.random() < self.config.exploration_prob:
                    chosen_state, _ = min(
                        stale_ready,
                        key=lambda pair: (
                            pair[0].last_observation_mono if pair[0].last_observation_mono is not None else 0.0,
                            pair[0].errors,
                            pair[0].index,
                        ),
                    )
                    self.exploration_dispatches += 1

            if chosen_state is None:
                chosen_state, _ = min(
                    dispatchable,
                    key=lambda pair: (
                        pair[1].reliability_score,
                        pair[1].predicted_completion_s,
                        pair[0].in_flight,
                        pair[0].errors,
                        pair[0].index,
                    ),
                )

            if chosen_state.in_flight == 0:
                chosen_state.busy_since_mono = now
            chosen_state.in_flight += 1
            chosen_state.in_flight_bytes += max(0, int(size_bytes))
            if chosen_state.remaining_tokens is not None:
                chosen_state.remaining_tokens = max(0, chosen_state.remaining_tokens - 1)
            return chosen_state, 0.0, True

    async def record_outcome(
        self,
        state: CompletionRouteState,
        result: ProviderResult[object],
        *,
        chunk_bytes: int = 0,
        elapsed_s: float | None = None,
    ) -> None:
        """Update concurrency, rate-limit state, and observed L_i / B_i."""
        async with self._lock:
            now = self._clock()
            state.in_flight = max(0, state.in_flight - 1)
            state.in_flight_bytes = max(0, state.in_flight_bytes - max(0, int(chunk_bytes)))
            if state.in_flight == 0:
                state.busy_since_mono = None
            else:
                state.busy_since_mono = now

            rl = result.rate_limit
            if rl is not None:
                if rl.limit is not None:
                    state.limit = rl.limit
                if rl.reset_after is not None and rl.reset_after >= 0:
                    state.reset_at_mono = now + rl.reset_after

            fail_alpha = (
                self.config.failure_ema_alpha
                if self.config.failure_ema_alpha is not None
                else self.config.ema_alpha
            )

            if result.ok:
                state.successes += 1
                state.consecutive_failures = 0
                if state.recovering:
                    state.recovery_successes += 1
                    if state.recovery_successes >= self.config.recovery_ramp_successes:
                        state.recovering = False
                        state.recovery_successes = 0
                        if state.degraded_since_mono is not None:
                            self.recovery_events += 1
                            self.total_recovery_time_s += max(0.0, now - state.degraded_since_mono)
                            state.degraded_since_mono = None
                state.failure_rate_ema = min(
                    1.0, max(0.0, update_ema(state.failure_rate_ema, 0.0, fail_alpha))
                )
                if rl is not None and rl.remaining is not None:
                    state.remaining_tokens = max(0, rl.remaining)
                    if state.remaining_tokens == 0 and state.reset_at_mono is not None:
                        state.dormant_until_mono = max(
                            state.dormant_until_mono, state.reset_at_mono
                        )
                else:
                    state.remaining_tokens = None

                dur = (
                    (float(result.latency_ms) / 1000.0)
                    if result.latency_ms and result.latency_ms > 0
                    else (float(elapsed_s) if elapsed_s is not None and elapsed_s > 0 else 0.0)
                )
                measured_bytes = (
                    int(result.bytes_transferred)
                    if result.bytes_transferred and result.bytes_transferred > 0
                    else max(0, int(chunk_bytes))
                )
                state.total_bytes_sent += measured_bytes
                lat_obs, bw_obs = decompose_transfer_observation(
                    dur,
                    measured_bytes,
                    prev_size_bytes=state.last_size_bytes,
                    prev_duration_s=state.last_duration_s,
                    default_latency_s=self.config.default_latency_s,
                    overhead_fraction=self.config.latency_overhead_fraction,
                )
                if self.config.use_ema:
                    state.observed_latency_s = max(
                        0.0, update_ema(state.observed_latency_s, lat_obs, self.config.ema_alpha)
                    )
                    if bw_obs is not None:
                        state.observed_throughput_bps = max(
                            update_ema(state.observed_throughput_bps, bw_obs, self.config.ema_alpha),
                            self.config.epsilon_bps,
                        )
                else:
                    state.observed_latency_s = lat_obs
                    if bw_obs is not None:
                        state.observed_throughput_bps = max(bw_obs, self.config.epsilon_bps)
                state.last_observation_mono = now
                if measured_bytes > 0 and dur > 0.0:
                    state.last_size_bytes = measured_bytes
                    state.last_duration_s = dur
                state.observations += 1
                return

            state.failure_rate_ema = min(
                1.0, max(0.0, update_ema(state.failure_rate_ema, 1.0, fail_alpha))
            )

            kind = classify_failure(result)
            if result.is_rate_limited:
                self.temporary_failures += 1
                state.rate_limits += 1
                state.consecutive_failures += 1
                state.recovering = True
                state.recovery_successes = 0
                if state.degraded_since_mono is None:
                    state.degraded_since_mono = now
                delay = result.retry_after
                if delay is None or delay <= 0:
                    delay = self.config.default_retry_delay
                wake_at = now + delay
                if result.rate_limit_scope == RateLimitScope.GLOBAL:
                    provider = state.route.destination.provider
                    self._provider_dormant_until[provider] = max(
                        self._provider_dormant_until.get(provider, 0.0),
                        wake_at,
                    )
                else:
                    state.dormant_until_mono = max(state.dormant_until_mono, wake_at)
                    state.remaining_tokens = 0
                return

            state.errors += 1
            if kind in ("permanent_route", "permanent_payload"):
                self.permanent_failures += 1
                state.disabled = True
                return

            self.temporary_failures += 1
            state.consecutive_failures += 1
            state.recovering = True
            state.recovery_successes = 0
            if state.degraded_since_mono is None:
                state.degraded_since_mono = now
            if (
                self.config.max_route_consecutive_failures is not None
                and state.consecutive_failures >= self.config.max_route_consecutive_failures
            ):
                state.disabled = True
                return
            backoff = min(
                self.config.transient_backoff_s
                * (self.config.backoff_factor ** max(0, state.consecutive_failures - 1)),
                self.config.max_backoff_s,
            )
            state.remaining_tokens = None
            state.dormant_until_mono = max(state.dormant_until_mono, now + backoff)

    async def abort_in_flight(
        self,
        state: CompletionRouteState,
        *,
        chunk_bytes: int = 0,
    ) -> None:
        """Safely release in-flight counters after an unexpected adapter exception."""
        async with self._lock:
            now = self._clock()
            state.in_flight = max(0, state.in_flight - 1)
            state.in_flight_bytes = max(0, state.in_flight_bytes - max(0, int(chunk_bytes)))
            state.busy_since_mono = None if state.in_flight == 0 else now
            state.errors += 1
            state.consecutive_failures += 1
            state.recovering = True
            state.recovery_successes = 0
            if state.degraded_since_mono is None:
                state.degraded_since_mono = now
            self.temporary_failures += 1
            fail_alpha = (
                self.config.failure_ema_alpha
                if self.config.failure_ema_alpha is not None
                else self.config.ema_alpha
            )
            state.failure_rate_ema = min(
                1.0, max(0.0, update_ema(state.failure_rate_ema, 1.0, fail_alpha))
            )
            backoff = min(
                self.config.transient_backoff_s
                * (self.config.backoff_factor ** max(0, state.consecutive_failures - 1)),
                self.config.max_backoff_s,
            )
            state.remaining_tokens = None
            state.dormant_until_mono = max(state.dormant_until_mono, now + backoff)
