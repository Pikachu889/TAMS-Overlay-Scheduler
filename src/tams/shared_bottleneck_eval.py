"""Part 2: Shared-bottleneck topologies and relay-failure evaluation suite.

Covers BOTH:
  - Deterministic discrete-event simulation (``mode="simulated"``, n=10)
    across independently constrained routes, shared client uplink, shared relay,
    relay slowdown, single-upstream outage, and complete relay outage (with and
    without a direct fallback route).
  - Real loopback HTTP tests (``mode="actual_local_http"``) with a shared
    byte-rate-limited relay server competing across concurrent routes plus
    repeatable slowdown, single-upstream 503 outage, complete relay 503 outage
    with recovery, and hybrid direct fallback.

Zero credentials, personal paths, or raw file contents appear in outputs.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import threading
import time
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

from tams.adapters.relay_adapter import RelayProviderAdapter
from tams.benchmark_stats import summarize_sample
from tams.contracts import (
    DestinationRef,
    ProviderCapabilities,
    ProviderError,
    ProviderErrorCode,
    ProviderOperation,
    ProviderResult,
    RemoteObjectRef,
)
from tams.e2e_benchmark import (
    AdapterMetrics,
    InstrumentedAdapter,
    LocalHTTPProviderServer,
    LocalRouteSpec,
    LoopbackHTTPProviderAdapter,
    _MultiAliasRouterAdapter,
    _synthetic_bytes,
)
from tams.local_store import reassemble_file_streaming, split_file_streaming
from tams.multipath_scheduler import (
    RouteDescriptor,
    schedule_download_multipath,
    schedule_upload_multipath,
)
from tams.network_sim import RouteProfile, ScenarioSpec, run_simulated_transfer
from tams.relay_server import RelayRuntime, make_relay_handler

_KIB = 1024
_MIB = 1024 * 1024
PART2_BASE_SEED = 7200


def build_bottleneck_scenarios() -> dict[str, ScenarioSpec]:
    """Return all Part 2 topology and relay-failure simulation scenarios."""
    files = (tuple(256 * _KIB for _ in range(24)),)  # 6 MiB total
    return {
        "independent_routes": ScenarioSpec(
            scenario_id="independent_routes",
            title="Independent routes (no shared bottleneck)",
            description="3 routes (6 MB/s R2 + two 2 MB/s Discord) with independent links (sum = 10 MB/s).",
            routes=(
                RouteProfile("discord", "tams-test-1", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB),
                RouteProfile("discord", "tams-test-2", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB),
                RouteProfile("r2", "tams-r2-1", 6.0e6, 0.012, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
            ),
            file_chunk_sizes=files,
            num_workers=3,
        ),
        "shared_client_uplink": ScenarioSpec(
            scenario_id="shared_client_uplink",
            title="Shared client uplink (4.0 MB/s cap)",
            description="Same 3 routes sharing a single 4.0 MB/s client uplink.",
            routes=(
                RouteProfile("discord", "tams-test-1", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB),
                RouteProfile("discord", "tams-test-2", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB),
                RouteProfile("r2", "tams-r2-1", 6.0e6, 0.012, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
            ),
            file_chunk_sizes=files,
            num_workers=3,
            shared_uplink_bps=4.0e6,
        ),
        "shared_relay": ScenarioSpec(
            scenario_id="shared_relay",
            title="Shared relay (4.0 MB/s cap)",
            description="All 3 routes traverse one shared 4.0 MB/s relay.",
            routes=(
                RouteProfile("discord", "tams-test-1", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB, via_relay=True),
                RouteProfile("discord", "tams-test-2", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB, via_relay=True),
                RouteProfile("r2", "tams-r2-1", 6.0e6, 0.012, max_chunk_bytes=16 * _MIB, emits_quota_headers=False, via_relay=True),
            ),
            file_chunk_sizes=files,
            num_workers=3,
            relay_bottleneck_bps=4.0e6,
        ),
        "relay_slowdown": ScenarioSpec(
            scenario_id="relay_slowdown",
            title="Relay slowdown [0.6s, 2.0s]",
            description="Shared relay drops from 4.0 MB/s to 0.6 MB/s (+120 ms RTT) during [0.6s, 2.0s] then recovers.",
            routes=(
                RouteProfile("discord", "tams-test-1", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB, via_relay=True),
                RouteProfile("discord", "tams-test-2", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB, via_relay=True),
                RouteProfile("r2", "tams-r2-1", 6.0e6, 0.012, max_chunk_bytes=16 * _MIB, emits_quota_headers=False, via_relay=True),
            ),
            file_chunk_sizes=files,
            num_workers=3,
            relay_bottleneck_bps=4.0e6,
            relay_bandwidth_shifts=((0.6, 0.6e6, 0.120), (2.0, 4.0e6, 0.0)),
        ),
        "single_upstream_outage": ScenarioSpec(
            scenario_id="single_upstream_outage",
            title="Single upstream outage via relay",
            description="discord:tams-test-1 fails during [0.6s, 2.0s]; healthy relayed peers remain reachable.",
            routes=(
                RouteProfile("discord", "tams-test-1", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB, via_relay=True, outage_windows=((0.6, 2.0),)),
                RouteProfile("discord", "tams-test-2", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB, via_relay=True),
                RouteProfile("r2", "tams-r2-1", 6.0e6, 0.012, max_chunk_bytes=16 * _MIB, emits_quota_headers=False, via_relay=True),
            ),
            file_chunk_sizes=files,
            num_workers=3,
            relay_bottleneck_bps=4.0e6,
        ),
        "complete_relay_outage_all_relayed": ScenarioSpec(
            scenario_id="complete_relay_outage_all_relayed",
            title="Complete relay outage (all relayed)",
            description="All 3 routes share one relay; relay outage [0.6s, 1.8s] stalls everything until recovery.",
            routes=(
                RouteProfile("discord", "tams-test-1", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB, via_relay=True),
                RouteProfile("discord", "tams-test-2", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB, via_relay=True),
                RouteProfile("r2", "tams-r2-1", 6.0e6, 0.012, max_chunk_bytes=16 * _MIB, emits_quota_headers=False, via_relay=True),
            ),
            file_chunk_sizes=files,
            num_workers=3,
            relay_bottleneck_bps=4.0e6,
            relay_outage_windows=((0.6, 1.8),),
        ),
        "complete_relay_outage_with_direct_fallback": ScenarioSpec(
            scenario_id="complete_relay_outage_with_direct_fallback",
            title="Complete relay outage + direct R2 fallback",
            description="Discord routes traverse the relay (down [0.6s, 1.8s]); direct R2 remains reachable.",
            routes=(
                RouteProfile("discord", "tams-test-1", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB, via_relay=True),
                RouteProfile("discord", "tams-test-2", 2.0e6, 0.030, max_chunk_bytes=8 * _MIB, via_relay=True),
                RouteProfile("r2", "tams-r2-1", 4.0e6, 0.015, max_chunk_bytes=16 * _MIB, emits_quota_headers=False, via_relay=False),
            ),
            file_chunk_sizes=files,
            num_workers=3,
            relay_bottleneck_bps=4.0e6,
            relay_outage_windows=((0.6, 1.8),),
        ),
    }


class SharedCapacityRelayAdapter:
    """Thread-safe shared-capacity bottleneck wrapper used inside local HTTP RelayRuntime."""

    def __init__(
        self,
        inner: Any,
        *,
        shared_cap_bps: float,
        start_mono: float,
        slowdown_window: tuple[float, float, float, float] | None = None,
        outage_window: tuple[float, float] | None = None,
        failed_providers: set[str] | None = None,
    ) -> None:
        self._inner = inner
        self.shared_cap_bps = float(shared_cap_bps)
        self.start_mono = start_mono
        self.slowdown_window = slowdown_window  # (start_s, end_s, slow_bps, added_lat_s)
        self.outage_window = outage_window      # (start_s, end_s)
        self.failed_providers = set(failed_providers or ())
        self._lock = threading.Lock()
        self._next_free = start_mono
        self.relay_outage_hits = 0

    def reset(self, *, failed_providers: set[str] | None = None, outage_window: tuple[float, float] | None = None, slowdown_window: tuple[float, float, float, float] | None = None) -> None:
        with self._lock:
            now = time.monotonic()
            self.start_mono = now
            self._next_free = now
            self.relay_outage_hits = 0
            if failed_providers is not None:
                self.failed_providers = set(failed_providers)
            if outage_window is not None:
                self.outage_window = outage_window
            if slowdown_window is not None:
                self.slowdown_window = slowdown_window

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._inner.capabilities

    def _apply_relay_policy(self, provider: str, nbytes: int) -> tuple[bool, str]:
        elapsed = time.monotonic() - self.start_mono
        if self.outage_window is not None and self.outage_window[0] <= elapsed < self.outage_window[1]:
            with self._lock:
                self.relay_outage_hits += 1
            return False, "Shared relay outage (injected 503)"
        if provider.lower() in self.failed_providers:
            return False, f"Upstream provider {provider} outage (injected 503)"
        cap = self.shared_cap_bps
        extra_lat = 0.0
        if self.slowdown_window is not None and self.slowdown_window[0] <= elapsed < self.slowdown_window[1]:
            cap = self.slowdown_window[2]
            extra_lat = self.slowdown_window[3]
        tx_s = float(nbytes) / max(1.0, cap)
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next_free)
            finish = start + tx_s
            self._next_free = finish
        wait_s = max(0.0, finish - now) + extra_lat
        if wait_s > 0:
            time.sleep(wait_s)
        return True, ""

    async def upload(self, destination: DestinationRef, chunk_id: int, data: bytes, **kwargs: Any):
        ok, reason = self._apply_relay_policy(destination.provider, len(data))
        if not ok:
            now = time.time()
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, now, now, 5.0,
                status_code=503,
                error=ProviderError(ProviderErrorCode.SERVER_ERROR, reason, True, 503),
            )
        return await self._inner.upload(destination, chunk_id, data, **kwargs)

    async def lookup(self, destination: DestinationRef, remote_id: str):
        return await self._inner.lookup(destination, remote_id)

    async def list_objects(self, destination: DestinationRef, **kwargs: Any):
        return await self._inner.list_objects(destination, **kwargs)

    async def download(self, remote_ref: RemoteObjectRef):
        ok, reason = self._apply_relay_policy(remote_ref.provider, int(remote_ref.size_bytes or 65536))
        if not ok:
            now = time.time()
            dest = DestinationRef(remote_ref.provider, remote_ref.destination_alias)
            return ProviderResult(
                ProviderOperation.DOWNLOAD, dest, False, now, now, 5.0,
                status_code=503,
                error=ProviderError(ProviderErrorCode.SERVER_ERROR, reason, True, 503),
            )
        return await self._inner.download(remote_ref)

    async def delete(self, remote_ref: RemoteObjectRef):
        return await self._inner.delete(remote_ref)


def run_local_http_bottleneck_test(
    case_name: str,
    *,
    file_size_bytes: int = 768 * _KIB,
    chunk_size_bytes: int = 64 * _KIB,
    shared_cap_bps: float = 2.5e6,
    seed: int = PART2_BASE_SEED,
) -> dict[str, Any]:
    """Run one real loopback HTTP shared-capacity / relay-failure test case."""
    route_specs = (
        LocalRouteSpec("discord", "tams-test-1", 4.0e6, 0.010, max_chunk_bytes=8 * _MIB),
        LocalRouteSpec("discord", "tams-test-2", 4.0e6, 0.010, max_chunk_bytes=8 * _MIB),
        LocalRouteSpec("r2", "tams-r2-1", 6.0e6, 0.008, max_chunk_bytes=16 * _MIB, emits_quota_headers=False),
    )
    servers = {r.route_key: LocalHTTPProviderServer(r) for r in route_specs}
    start_m = time.monotonic()

    slowdown = (0.12, 0.45, 0.6e6, 0.04) if case_name == "relay_slowdown" else None
    outage = (0.10, 0.42) if case_name in ("all_relayed_outage", "hybrid_direct_fallback") else None
    failed_provs = {"discord"} if case_name == "single_upstream_outage" else set()

    relay_wrappers: dict[str, SharedCapacityRelayAdapter] = {}
    by_prov: dict[str, dict[str, tuple[LocalRouteSpec, str]]] = {}
    dest_list: list[dict[str, Any]] = []
    for r in route_specs:
        by_prov.setdefault(r.provider, {})[r.alias] = (r, servers[r.route_key].base_url)
        dest_list.append({"provider": r.provider, "alias": r.alias, "configured": True, "max_chunk_mib": 16})

    for prov, amap in by_prov.items():
        router = _MultiAliasRouterAdapter(amap)
        relay_wrappers[prov] = SharedCapacityRelayAdapter(
            router,
            shared_cap_bps=shared_cap_bps,
            start_mono=start_m,
            slowdown_window=slowdown,
            outage_window=outage,
            failed_providers=failed_provs,
        )

    runtime = RelayRuntime(adapter_overrides=relay_wrappers, override_destinations=dest_list, rate_limit_rpm=0)
    relay_srv = ThreadingHTTPServer(("127.0.0.1", 0), make_relay_handler(runtime))
    threading.Thread(target=relay_srv.serve_forever, daemon=True).start()
    relay_url = f"http://127.0.0.1:{relay_srv.server_address[1]}"
    metrics = AdapterMetrics()

    try:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "bottle.bin"
            out = base / "verified.bin"
            mf = base / "manifest.json"
            cdir = base / "chunks"
            ddir = base / "dl"
            data = _synthetic_bytes(file_size_bytes, seed)
            src.write_bytes(data)
            expected_sha = hashlib.sha256(data).hexdigest()
            split_file_streaming(src, cdir, mf, chunk_size_bytes, transfer_id=f"p2-{uuid.uuid4().hex[:8]}")

            async def _run() -> dict[str, Any]:
                to_close: list[Any] = []
                routes: list[RouteDescriptor] = []
                try:
                    for r in route_specs:
                        if case_name == "hybrid_direct_fallback" and r.provider == "r2":
                            ad = LoopbackHTTPProviderAdapter(r, servers[r.route_key].base_url)
                            await ad.__aenter__()
                            to_close.append(ad)
                            routes.append(RouteDescriptor(DestinationRef(r.provider, r.alias), InstrumentedAdapter(ad, metrics)))
                        else:
                            ra = RelayProviderAdapter(r.provider, relay_url, timeout_s=30.0)
                            await ra.__aenter__()
                            to_close.append(ra)
                            routes.append(RouteDescriptor(DestinationRef(r.provider, r.alias), InstrumentedAdapter(ra, metrics)))

                    for w in relay_wrappers.values():
                        w.reset(failed_providers=failed_provs, outage_window=outage, slowdown_window=slowdown)

                    t0 = time.perf_counter()
                    _, up_sum = await schedule_upload_multipath(
                        routes, mf, cdir, policy="tams", num_workers=3, default_retry_delay=0.10, max_attempts_per_chunk=25,
                    )
                    up_s = time.perf_counter() - t0
                    _, dl_sum = await schedule_download_multipath(
                        routes, mf, ddir, num_workers=3, default_retry_delay=0.10,
                    )
                    reassemble_file_streaming(mf, ddir, out, overwrite=True)
                    verified = hashlib.sha256(out.read_bytes()).hexdigest() == expected_sha
                    total_relay_hits = sum(w.relay_outage_hits for w in relay_wrappers.values())
                    return {
                        "mode": "actual_local_http",
                        "case": case_name,
                        "shared_cap_mbps": round((shared_cap_bps * 8.0) / 1_000_000.0, 2),
                        "file_size_bytes": file_size_bytes,
                        "upload_time_s": round(up_s, 4),
                        "aggregate_upload_mbps": round((file_size_bytes * 8.0) / (up_s * 1_000_000.0), 3) if up_s > 0 else 0.0,
                        "retries": int(up_sum.retry_count),
                        "per_route_useful_bytes": dict(up_sum.per_destination_bytes),
                        "shared_relay_outage_hits": total_relay_hits,
                        "shared_failure_detected": bool(case_name == "all_relayed_outage" and total_relay_hits > 0),
                        "verified_sha256": verified,
                    }
                finally:
                    for ad in to_close:
                        if hasattr(ad, "aclose"):
                            await ad.aclose()

            return asyncio.run(_run())
    finally:
        relay_srv.shutdown()
        relay_srv.server_close()
        for s in servers.values():
            s.close()


def run_part2_bottlenecks(*, output_dir: Path, repeats: int = 10, base_seed: int = PART2_BASE_SEED) -> dict[str, Any]:
    """Execute Part 2 simulated + actual local HTTP bottleneck & relay-failure suites."""
    output_dir.mkdir(parents=True, exist_ok=True)
    scenarios = build_bottleneck_scenarios()
    sim_trials: list[dict[str, Any]] = []
    sim_summary: list[dict[str, Any]] = []

    for s_idx, (sid, spec) in enumerate(scenarios.items()):
        for pol in ("rr", "tams"):
            times: list[float] = []
            goodputs: list[float] = []
            retries: list[float] = []
            first_ok: list[float] = []
            shared_flags: list[bool] = []
            last_bytes: dict[str, int] = {}
            for rep in range(repeats):
                seed = base_seed + s_idx * 100 + rep
                r = run_simulated_transfer(spec, pol, repetition=rep + 1, seed=seed)
                sim_trials.append(r.to_dict())
                times.append(r.completion_time_s)
                goodputs.append(r.goodput_mbps)
                retries.append(float(r.retry_count))
                if r.first_success_after_disruption_s is not None:
                    first_ok.append(r.first_success_after_disruption_s)
                shared_flags.append(r.shared_failure_detected)
                last_bytes = dict(r.per_route_bytes)
            sim_summary.append({
                "mode": "simulated",
                "scenario_id": sid,
                "title": spec.title,
                "policy": pol,
                "completion_time_s": summarize_sample(times),
                "goodput_mbps": summarize_sample(goodputs),
                "retries": summarize_sample(retries),
                "first_success_after_disruption_s": summarize_sample(first_ok) if first_ok else None,
                "shared_failure_detected": any(shared_flags),
                "per_route_bytes_sample": last_bytes,
            })

    http_cases = (
        "shared_relay_cap",
        "relay_slowdown",
        "single_upstream_outage",
        "all_relayed_outage",
        "hybrid_direct_fallback",
    )
    http_results = [run_local_http_bottleneck_test(c, seed=base_seed + 900 + i) for i, c in enumerate(http_cases)]

    out_trials = output_dir / "part2_bottleneck_trials.json"
    out_summary = output_dir / "part2_bottleneck_summary.json"
    out_trials.write_text(json.dumps({"simulated_trials": sim_trials, "local_http_trials": http_results}, indent=2) + "\n", encoding="utf-8")
    summary = {
        "schema_version": "1.0",
        "base_seed": base_seed,
        "repeats_per_scenario": repeats,
        "live_wan_status": "UNRUN / PENDING AUTHORIZATION",
        "simulated": sim_summary,
        "local_http": http_results,
    }
    out_summary.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary
