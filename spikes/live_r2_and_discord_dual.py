"""Live Cloudflare R2 spike + dual-provider Discord + R2 multipath round-trip.

Zero secrets, URLs, signatures, or bucket keys printed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.adapters import CloudflareR2Adapter, DiscordWebhookAdapter
from tams.contracts import DestinationRef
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


async def main() -> int:
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    r2_cfg = cfg["cloudflare-r2"]
    wh_map = {f"tams-test-{i}": url.strip() for i, url in enumerate(cfg["webhooks"], start=1)}

    async with CloudflareR2Adapter(
        endpoint_url=r2_cfg["endpoint_url"],
        bucket=r2_cfg["bucket"],
        access_key_id=r2_cfg["access_key_id"],
        secret_access_key=r2_cfg["secret_access_key"],
        region=r2_cfg.get("region", "auto"),
    ) as r2, DiscordWebhookAdapter(wh_map) as discord:
        # 1. Standalone R2 CRUD check (1 MiB)
        r2_dest = DestinationRef("r2", "tams-r2-1")
        probe = bytes((i * 17) % 256 for i in range(1024 * 1024))
        probe_sha = hashlib.sha256(probe).hexdigest()

        up = await r2.upload(r2_dest, 0, probe, filename="tams_r2_spike_1mib.bin")
        print(f"[R2:upload:1MiB] ok={up.ok} status={up.status_code} latency_ms={up.latency_ms:.1f} err={up.error.message if up.error else None}")
        if not up.ok or up.value is None:
            return 1

        try:
            lk = await r2.lookup(r2_dest, up.value.remote_id)
            print(f"[R2:lookup] ok={lk.ok} status={lk.status_code} size={lk.value.size_bytes if lk.value else None} latency_ms={lk.latency_ms:.1f}")

            ls = await r2.list_objects(r2_dest, limit=10)
            print(f"[R2:list] ok={ls.ok} status={ls.status_code} count={len(ls.value) if ls.value else None} latency_ms={ls.latency_ms:.1f}")

            dl = await r2.download(up.value)
            dl_sha = hashlib.sha256(dl.value).hexdigest() if (dl.ok and dl.value is not None) else None
            print(f"[R2:download:1MiB] ok={dl.ok} status={dl.status_code} latency_ms={dl.latency_ms:.1f} sha_match={dl_sha == probe_sha}")
            assert dl.ok and dl_sha == probe_sha
        finally:
            de = await r2.delete(up.value)
            print(f"[R2:delete] ok={de.ok} status={de.status_code} latency_ms={de.latency_ms:.1f}")

        # 2. Live dual-provider multipath transfer (Discord 3 channels + R2 = 4 routes)
        routes = [
            RouteDescriptor(DestinationRef("discord", alias), discord)
            for alias in sorted(wh_map.keys())
        ] + [RouteDescriptor(r2_dest, r2)]

        payload = bytes((i * 43) % 256 for i in range(4 * 1024 * 1024))  # 4 MiB = 8 x 512 KiB
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "dual_provider.bin"
            cdir = base / "chunks"
            dldir = base / "dl_chunks"
            mf = base / "manifest.json"
            out = base / "restored.bin"
            src.write_bytes(payload)

            split_file_streaming(src, cdir, mf, 512 * 1024)
            try:
                _, up_sum = await schedule_upload_multipath(routes, mf, cdir, policy="tams", num_workers=4)
                print(
                    f"[DUAL:UPLOAD] chunks={up_sum.completed_chunks}/{up_sum.total_chunks} "
                    f"bytes_uploaded={up_sum.bytes_uploaded} time={up_sum.elapsed_seconds:.2f}s "
                    f"goodput={up_sum.goodput_mbps:.2f} Mbps providers={up_sum.per_provider_chunks} "
                    f"dests={up_sum.per_destination_chunks}"
                )

                _, dl_sum = await schedule_download_multipath(routes, mf, dldir, num_workers=4)
                print(
                    f"[DUAL:DOWNLOAD] chunks={dl_sum.completed_chunks}/{dl_sum.total_chunks} "
                    f"bytes_downloaded={dl_sum.bytes_downloaded} bytes_verified={dl_sum.bytes_verified} "
                    f"time={dl_sum.elapsed_seconds:.2f}s providers={dl_sum.per_provider_chunks}"
                )

                done = reassemble_file_streaming(mf, dldir, out)
                ok = verify_reassembled_file(done, out)
                print(f"[DUAL:VERIFIED] state={done.state} sha_verified={ok} size={out.stat().st_size}")
                assert done.state == TransferState.VERIFIED and ok
            finally:
                final_mf = load_manifest(mf)
                cleaned = {"discord": 0, "r2": 0}
                for rec in final_mf.chunks:
                    for ref in rec.remote_refs:
                        res = await (r2 if ref.provider == "r2" else discord).delete(ref)
                        if res.ok:
                            cleaned[ref.provider] += 1
                print(f"[DUAL:CLEANUP] deleted={cleaned}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
