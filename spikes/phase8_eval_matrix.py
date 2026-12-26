"""TAMS Phase 8 — End-to-end evaluation matrix and headline interrupted/resumed demo.

Runs both:
  1. Deterministic MOCK suite (tiny, boundary, varied formats, RR vs TAMS under
     asymmetric 429s across 6 Discord+Telegram routes, resume & failover).
  2. LIVE dual-provider suite (Discord tams-test-1..3 + Cloudflare R2 tams-r2-1),
     including a 12 MiB headline run interrupted mid-transfer, resumed without
     re-sending completed chunks, downloaded concurrently, SHA-256 verified, and
     cleaned up remotely.

Exports zero-secret artifacts to ``phase8-output/``:
  - ``matrix_results.csv``
  - ``matrix_results.json``
  - ``phase8_summary.png``

Separately records ``bytes_uploaded``, ``bytes_downloaded``, and
``bytes_verified`` for every run.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.adapters import CloudflareR2Adapter, DiscordWebhookAdapter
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
from tams.local_store import (
    load_manifest,
    reassemble_file_streaming,
    split_file_streaming,
    verify_reassembled_file,
)
from tams.manifest import TransferState
from tams.multipath_scheduler import (
    RouteDescriptor,
    schedule_download_multipath,
    schedule_upload_multipath,
)

OUT_DIR = ROOT / "phase8-output"


class EvalMockAdapter:
    """Deterministic in-memory adapter with optional asymmetric 429 throttling."""

    def __init__(
        self,
        provider: str,
        *,
        max_chunk_bytes: int = 16 * 1024 * 1024,
        throttle_alias: str | None = None,
        retry_after_s: float = 0.25,
    ) -> None:
        self.provider = provider
        self._max_chunk_bytes = max_chunk_bytes
        self._throttle_alias = throttle_alias
        self._retry_after_s = retry_after_s
        self._blobs: dict[str, bytes] = {}
        self._hits: dict[str, int] = {}

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider=self.provider,
            supports_upload=True,
            supports_lookup=True,
            supports_list=False,
            supports_download=True,
            supports_delete=True,
            max_chunk_bytes=self._max_chunk_bytes,
        )

    async def upload(
        self,
        destination: DestinationRef,
        chunk_id: int,
        data: bytes,
        *,
        filename: str | None = None,
        transfer_id: str | None = None,
    ) -> ProviderResult[RemoteObjectRef]:
        t0 = time.time()
        alias = destination.alias
        hits = self._hits.get(alias, 0) + 1
        self._hits[alias] = hits
        if alias == self._throttle_alias and hits <= 3:
            rl = RateLimitInfo(limit=5, remaining=0, retry_after=self._retry_after_s, scope=RateLimitScope.PER_DESTINATION)
            return ProviderResult(
                ProviderOperation.UPLOAD, destination, False, t0, time.time(), 1.0,
                status_code=429, rate_limit=rl,
                error=ProviderError(ProviderErrorCode.RATE_LIMITED, "Simulated 429", True, 429, rl),
            )
        await asyncio.sleep(0.01)
        rid = f"{self.provider}-{alias}-c{chunk_id}"
        self._blobs[rid] = data
        t1 = time.time()
        rl_ok = RateLimitInfo(limit=10, remaining=9, scope=RateLimitScope.PER_DESTINATION)
        ref = RemoteObjectRef(self.provider, alias, rid, size_bytes=len(data), checksum_sha256=hashlib.sha256(data).hexdigest())
        return ProviderResult(ProviderOperation.UPLOAD, destination, True, t0, t1, (t1 - t0) * 1000.0, value=ref, bytes_transferred=len(data), status_code=200, rate_limit=rl_ok)

    async def lookup(self, destination: DestinationRef, remote_id: str) -> ProviderResult[RemoteObjectRef]:
        raise NotImplementedError

    async def list_objects(self, destination: DestinationRef, *, limit: int = 100, cursor: str | None = None):
        raise NotImplementedError

    async def download(self, remote_ref: RemoteObjectRef) -> ProviderResult[bytes]:
        t0 = time.time()
        await asyncio.sleep(0.005)
        dest = DestinationRef(self.provider, remote_ref.destination_alias)
        blob = self._blobs.get(remote_ref.remote_id)
        t1 = time.time()
        if blob is None:
            return ProviderResult(ProviderOperation.DOWNLOAD, dest, False, t0, t1, (t1 - t0) * 1000.0, status_code=404)
        return ProviderResult(ProviderOperation.DOWNLOAD, dest, True, t0, t1, (t1 - t0) * 1000.0, value=blob, bytes_transferred=len(blob), status_code=200)

    async def delete(self, remote_ref: RemoteObjectRef) -> ProviderResult[bool]:
        self._blobs.pop(remote_ref.remote_id, None)
        now = time.time()
        return ProviderResult(ProviderOperation.DELETE, DestinationRef(self.provider, remote_ref.destination_alias), True, now, now, 0.0, value=True, status_code=204)


def _record(
    case_id: str,
    mode: str,
    policy: str,
    filename: str,
    size_bytes: int,
    chunk_size_bytes: int,
    chunks: int,
    bytes_uploaded: int,
    bytes_downloaded: int,
    bytes_verified: int,
    duration_s: float,
    upload_mbps: float,
    http_429s: int,
    reroutes: int,
    resumed: bool,
    sha_verified: bool,
    providers: dict[str, int],
    notes: str = "",
) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "mode": mode,
        "policy": policy,
        "filename": filename,
        "size_bytes": size_bytes,
        "chunk_size_bytes": chunk_size_bytes,
        "chunks": chunks,
        "bytes_uploaded": bytes_uploaded,
        "bytes_downloaded": bytes_downloaded,
        "bytes_verified": bytes_verified,
        "duration_s": round(duration_s, 3),
        "upload_mbps": round(upload_mbps, 2),
        "http_429s": http_429s,
        "reroutes": reroutes,
        "resumed": resumed,
        "sha_verified": sha_verified,
        "providers": json.dumps(providers, sort_keys=True),
        "notes": notes,
    }


async def _run_mock_case(
    case_id: str,
    filename: str,
    payload: bytes,
    chunk_size: int,
    *,
    policy: str = "tams",
    throttle_discord: bool = False,
    interrupt_after: int | None = None,
) -> dict[str, Any]:
    discord = EvalMockAdapter("discord", max_chunk_bytes=8 * 1024 * 1024, throttle_alias="tams-test-1" if throttle_discord else None, retry_after_s=0.25)
    telegram = EvalMockAdapter("telegram", max_chunk_bytes=15 * 1024 * 1024)
    routes = [RouteDescriptor(DestinationRef("discord", f"tams-test-{i}"), discord) for i in (1, 2, 3)] + [
        RouteDescriptor(DestinationRef("telegram", f"tams-test-{i}"), telegram) for i in (1, 2, 3)
    ]

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        src = base / filename
        cdir = base / "chunks"
        dldir = base / "dl"
        mf = base / "manifest.json"
        out = base / f"verified_{filename}"
        src.write_bytes(payload)

        split_mf = split_file_streaming(src, cdir, mf, chunk_size)
        if len(payload) == 0:
            done = reassemble_file_streaming(mf, cdir, out)
            return _record(case_id, "mock", policy, filename, 0, chunk_size, 0, 0, 0, 0, 0.0, 0.0, 0, 0, False, done.state == TransferState.VERIFIED, {}, "empty edge case")

        t0 = time.perf_counter()
        resumed = False
        up_bytes = 0
        up_429 = 0
        up_reroutes = 0
        up_provs: dict[str, int] = {}
        up_mbps = 0.0

        if interrupt_after is not None:
            _, s1 = await schedule_upload_multipath(routes, mf, cdir, policy=policy, num_workers=3, max_chunks=interrupt_after)
            _, s2 = await schedule_upload_multipath(routes, mf, cdir, policy=policy, num_workers=3)
            resumed = True
            up_bytes = s1.bytes_uploaded + s2.bytes_uploaded
            up_429 = s1.rate_limited_attempts + s2.rate_limited_attempts
            up_reroutes = s1.rerouted_chunks + s2.rerouted_chunks
            for p, c in {**s1.per_provider_chunks}.items():
                up_provs[p] = up_provs.get(p, 0) + c
            for p, c in s2.per_provider_chunks.items():
                up_provs[p] = up_provs.get(p, 0) + c
            up_mbps = s2.goodput_mbps
        else:
            _, up_sum = await schedule_upload_multipath(routes, mf, cdir, policy=policy, num_workers=6)
            up_bytes = up_sum.bytes_uploaded
            up_429 = up_sum.rate_limited_attempts
            up_reroutes = up_sum.rerouted_chunks
            up_provs = dict(up_sum.per_provider_chunks)
            up_mbps = up_sum.goodput_mbps

        _, dl_sum = await schedule_download_multipath(routes, mf, dldir, num_workers=6)
        done = reassemble_file_streaming(mf, dldir, out)
        ok = verify_reassembled_file(done, out)
        dur = time.perf_counter() - t0
        return _record(
            case_id, "mock", policy, filename, len(payload), chunk_size, split_mf.chunk_count,
            up_bytes, dl_sum.bytes_downloaded, dl_sum.bytes_verified if ok else 0,
            dur, up_mbps, up_429, up_reroutes, resumed, ok and done.state == TransferState.VERIFIED,
            up_provs,
            "asymmetric 429 test" if throttle_discord else ("interrupted & resumed" if resumed else ""),
        )


async def _run_live_case(
    case_id: str,
    routes: list[RouteDescriptor],
    adapters: dict[str, Any],
    filename: str,
    payload: bytes,
    chunk_size: int,
    *,
    interrupt_after: int | None = None,
    notes: str = "",
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        src = base / filename
        cdir = base / "chunks"
        dldir = base / "dl"
        mf = base / "manifest.json"
        out = base / f"verified_{filename}"
        src.write_bytes(payload)

        split_mf = split_file_streaming(src, cdir, mf, chunk_size)
        t0 = time.perf_counter()
        resumed = False
        up_bytes = 0
        up_429 = 0
        up_reroutes = 0
        up_provs: dict[str, int] = {}
        up_mbps = 0.0
        try:
            if interrupt_after is not None:
                _, s1 = await schedule_upload_multipath(routes, mf, cdir, policy="tams", num_workers=4, max_chunks=interrupt_after)
                _, s2 = await schedule_upload_multipath(routes, mf, cdir, policy="tams", num_workers=4)
                resumed = True
                up_bytes = s1.bytes_uploaded + s2.bytes_uploaded
                up_429 = s1.rate_limited_attempts + s2.rate_limited_attempts
                up_reroutes = s1.rerouted_chunks + s2.rerouted_chunks
                for src_d in (s1.per_provider_chunks, s2.per_provider_chunks):
                    for p, c in src_d.items():
                        up_provs[p] = up_provs.get(p, 0) + c
                elapsed_up = max(1e-6, s1.elapsed_seconds + s2.elapsed_seconds)
                up_mbps = (up_bytes * 8.0) / (elapsed_up * 1_000_000.0)
            else:
                _, up_sum = await schedule_upload_multipath(routes, mf, cdir, policy="tams", num_workers=4)
                up_bytes = up_sum.bytes_uploaded
                up_429 = up_sum.rate_limited_attempts
                up_reroutes = up_sum.rerouted_chunks
                up_provs = dict(up_sum.per_provider_chunks)
                up_mbps = up_sum.goodput_mbps

            _, dl_sum = await schedule_download_multipath(routes, mf, dldir, num_workers=4)
            done = reassemble_file_streaming(mf, dldir, out)
            ok = verify_reassembled_file(done, out)
            dur = time.perf_counter() - t0
            return _record(
                case_id, "live", "tams", filename, len(payload), chunk_size, split_mf.chunk_count,
                up_bytes, dl_sum.bytes_downloaded, dl_sum.bytes_verified if ok else 0,
                dur, up_mbps, up_429, up_reroutes, resumed, ok and done.state == TransferState.VERIFIED,
                up_provs, notes,
            )
        finally:
            final_mf = load_manifest(mf)
            for rec in final_mf.chunks:
                for ref in rec.remote_refs:
                    adapter = adapters.get(ref.provider)
                    if adapter is not None:
                        await adapter.delete(ref)


def _generate_chart(rows: list[dict[str, Any]], out_png: Path) -> None:
    import matplotlib.pyplot as plt

    rr = next((r for r in rows if r["case_id"] == "mock_rr_429"), None)
    tams = next((r for r in rows if r["case_id"] == "mock_tams_429"), None)
    headline = next((r for r in rows if r["case_id"] == "live_headline_12mib_resume"), None)

    fig, axes = plt.subplots(1, 2, figsize=(10.5, 4.2))
    if rr and tams:
        labels = ["Static RR", "TAMS"]
        times = [rr["duration_s"], tams["duration_s"]]
        bars = axes[0].bar(labels, times, color=["#ef4444", "#0284c7"])
        axes[0].bar_label(bars, fmt="%.2fs", padding=3)
        axes[0].set_title("Asymmetric 429 Mock: Transfer Time (s)")
        axes[0].set_ylabel("Seconds (lower is faster)")
        axes[0].grid(True, axis="y", linestyle="--", alpha=0.4)

    if headline:
        labels = ["Uploaded", "Downloaded", "SHA-Verified"]
        vals_mib = [
            headline["bytes_uploaded"] / (1024 * 1024),
            headline["bytes_downloaded"] / (1024 * 1024),
            headline["bytes_verified"] / (1024 * 1024),
        ]
        bars = axes[1].bar(labels, vals_mib, color=["#38bdf8", "#a78bfa", "#22c55e"])
        axes[1].bar_label(bars, fmt="%.1f MiB", padding=3)
        axes[1].set_title("Live Headline (Discord+R2, Resumed)")
        axes[1].set_ylabel("MiB")
        axes[1].set_ylim(0, max(vals_mib) * 1.25)
        axes[1].grid(True, axis="y", linestyle="--", alpha=0.4)

    fig.tight_layout()
    fig.savefig(out_png, dpi=200)
    plt.close(fig)


async def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []

    # 1. Mock suite (Discord + Telegram 6-route model)
    rows.append(await _run_mock_case("mock_tiny_0b", "empty.bin", b"", 256 * 1024))
    rows.append(await _run_mock_case("mock_tiny_1b", "one_byte.bin", b"\x42", 256 * 1024))
    rows.append(await _run_mock_case("mock_boundary_1mib", "boundary.bin", bytes((i * 17) % 256 for i in range(1024 * 1024)), 256 * 1024))
    rows.append(await _run_mock_case("mock_varied_jpg", "sample.jpg", b"\xff\xd8\xff\xe0" + bytes((i * 31) % 256 for i in range(600_000)), 200_000))
    rows.append(await _run_mock_case("mock_varied_zip", "archive.zip", b"PK\x03\x04" + bytes((i * 47) % 256 for i in range(650_000)), 200_000))
    rows.append(await _run_mock_case("mock_rr_429", "throttle.bin", bytes((i * 7) % 256 for i in range(1024 * 1024)), 128 * 1024, policy="rr", throttle_discord=True))
    rows.append(await _run_mock_case("mock_tams_429", "throttle.bin", bytes((i * 7) % 256 for i in range(1024 * 1024)), 128 * 1024, policy="tams", throttle_discord=True))
    rows.append(await _run_mock_case("mock_resume_6route", "resume.bin", bytes((i * 19) % 256 for i in range(2 * 1024 * 1024)), 256 * 1024, interrupt_after=3))

    # 2. Live suite (Discord tams-test-1..3 + Cloudflare R2 tams-r2-1)
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    wh_map = {f"tams-test-{i}": url.strip() for i, url in enumerate(cfg["webhooks"], start=1)}
    r2_cfg = cfg["cloudflare-r2"]

    async with DiscordWebhookAdapter(wh_map) as discord, CloudflareR2Adapter(
        endpoint_url=r2_cfg["endpoint_url"],
        bucket=r2_cfg["bucket"],
        access_key_id=r2_cfg["access_key_id"],
        secret_access_key=r2_cfg["secret_access_key"],
        region=r2_cfg.get("region", "auto"),
    ) as r2:
        routes = [RouteDescriptor(DestinationRef("discord", alias), discord) for alias in sorted(wh_map.keys())] + [
            RouteDescriptor(DestinationRef("r2", "tams-r2-1"), r2)
        ]
        adapters = {"discord": discord, "r2": r2}

        rows.append(await _run_live_case(
            "live_small_txt", routes, adapters, "notes.txt",
            (b"TAMS Phase 8 live verification line.\n" * 1700)[:64 * 1024], 32 * 1024,
            notes="varied format (.txt) live",
        ))
        rows.append(await _run_live_case(
            "live_boundary_1mib", routes, adapters, "boundary_1mib.bin",
            bytes((i * 23) % 256 for i in range(1024 * 1024)), 256 * 1024,
            notes="exact 4x256 KiB boundary live",
        ))
        rows.append(await _run_live_case(
            "live_headline_12mib_resume", routes, adapters, "headline_demo_12mib.zip",
            b"PK\x03\x04" + bytes((i * 29) % 256 for i in range(12 * 1024 * 1024 - 4)), 512 * 1024,
            interrupt_after=10,
            notes="HEADLINE: 12 MiB dual-provider (Discord+R2) interrupted at 10/24 chunks & resumed",
        ))

    # Write CSV & JSON
    csv_path = OUT_DIR / "matrix_results.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)

    json_path = OUT_DIR / "matrix_results.json"
    json_path.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")

    png_path = OUT_DIR / "phase8_summary.png"
    _generate_chart(rows, png_path)

    for r in rows:
        print(
            f"[{r['mode'].upper()}] {r['case_id']}: policy={r['policy']} "
            f"up={r['bytes_uploaded']}B dl={r['bytes_downloaded']}B ver={r['bytes_verified']}B "
            f"time={r['duration_s']}s mbps={r['upload_mbps']} 429s={r['http_429s']} "
            f"reroutes={r['reroutes']} resumed={r['resumed']} sha_ok={r['sha_verified']} "
            f"provs={r['providers']}"
        )
    print(f"[SAVED] {csv_path}, {json_path}, {png_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
