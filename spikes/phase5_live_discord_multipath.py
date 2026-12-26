"""Phase 5 live multi-destination Discord TAMS run (zero-secret output).

Uploads a 1.5 MiB file (6 x 256 KiB chunks) striped across all 3 authorized
Discord destinations (tams-test-1..3), retrieves concurrently, reassembles and
SHA-256 verifies byte-for-byte, separates uploaded/downloaded/verified bytes,
and cleans up all remote messages.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.adapters import DiscordWebhookAdapter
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
    wh_map = {f"tams-test-{i}": url.strip() for i, url in enumerate(cfg["webhooks"], start=1)}
    payload = bytes((i * 53) % 256 for i in range(1536 * 1024))  # 1.5 MiB

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        src = base / "phase5_demo.bin"
        cdir = base / "chunks"
        dldir = base / "dl_chunks"
        mf = base / "manifest.json"
        out = base / "restored.bin"
        src.write_bytes(payload)

        split_file_streaming(src, cdir, mf, 256 * 1024)  # 6 chunks

        async with DiscordWebhookAdapter(wh_map) as adapter:
            routes = [
                RouteDescriptor(DestinationRef("discord", alias), adapter)
                for alias in sorted(wh_map.keys())
            ]
            try:
                _, up_sum = await schedule_upload_multipath(
                    routes, mf, cdir, policy="tams", num_workers=3
                )
                print(
                    f"[UPLOAD] policy={up_sum.policy} chunks={up_sum.completed_chunks}/{up_sum.total_chunks} "
                    f"bytes_uploaded={up_sum.bytes_uploaded} attempts={up_sum.total_attempts} "
                    f"429s={up_sum.rate_limited_attempts} rerouted={up_sum.rerouted_chunks} "
                    f"time={up_sum.elapsed_seconds:.2f}s goodput={up_sum.goodput_mbps:.2f} Mbps "
                    f"dests={up_sum.per_destination_chunks}"
                )

                _, dl_sum = await schedule_download_multipath(routes, mf, dldir, num_workers=3)
                print(
                    f"[DOWNLOAD] chunks={dl_sum.completed_chunks}/{dl_sum.total_chunks} "
                    f"bytes_downloaded={dl_sum.bytes_downloaded} bytes_verified={dl_sum.bytes_verified} "
                    f"time={dl_sum.elapsed_seconds:.2f}s dests={dl_sum.per_destination_chunks}"
                )

                done = reassemble_file_streaming(mf, dldir, out)
                ok = verify_reassembled_file(done, out)
                print(f"[REASSEMBLE] state={done.state} sha_verified={ok} size={out.stat().st_size}")
                assert done.state == TransferState.VERIFIED and ok
            finally:
                final_mf = load_manifest(mf)
                cleaned = 0
                for rec in final_mf.chunks:
                    for ref in rec.remote_refs:
                        res = await adapter.delete(ref)
                        if res.ok:
                            cleaned += 1
                print(f"[CLEANUP] deleted_remote_chunks={cleaned}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
