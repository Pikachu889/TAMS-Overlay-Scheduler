"""Phase 4 small live round-trip check for DiscordWebhookAdapter + transfer_engine.

Uploads a 64 KiB file (2 x 32 KiB chunks) to tams-test-1, simulates a resume
after 1 chunk, downloads via fresh webhook lookup, reassembles, verifies
SHA-256, and deletes the remote test messages. Zero secrets printed.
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
from tams.transfer_engine import download_chunks_durable, upload_chunks_durable


async def main() -> int:
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    webhooks = cfg["webhooks"]
    dest = DestinationRef(provider="discord", alias="tams-test-1")
    payload = bytes((i * 31) % 256 for i in range(64 * 1024))

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        src = base / "live_check.bin"
        chunks_dir = base / "chunks"
        dl_dir = base / "dl_chunks"
        mf = base / "manifest.json"
        out = base / "restored.bin"
        src.write_bytes(payload)

        split_file_streaming(src, chunks_dir, mf, 32 * 1024)

        async with DiscordWebhookAdapter({"tams-test-1": webhooks[0]}) as adapter:
            try:
                m_part = await upload_chunks_durable(adapter, dest, mf, chunks_dir, max_chunks=1)
                print(f"[PARTIAL] state={m_part.state} pending={m_part.pending_chunk_ids()} chunk0_attempts={m_part.chunks[0].attempts}")

                m_up = await upload_chunks_durable(adapter, dest, mf, chunks_dir)
                print(f"[UPLOADED] state={m_up.state} chunk_attempts={[c.attempts for c in m_up.chunks]}")

                await download_chunks_durable(adapter, mf, dl_dir)
                m_done = reassemble_file_streaming(mf, dl_dir, out)
                verified = verify_reassembled_file(m_done, out)
                print(f"[VERIFIED] state={m_done.state} sha_verified={verified} size={out.stat().st_size}")
                assert m_done.state == TransferState.VERIFIED and verified
            finally:
                mf_final = load_manifest(mf)
                for rec in mf_final.chunks:
                    for ref in rec.remote_refs:
                        del_res = await adapter.delete(ref)
                        print(f"[CLEANUP] chunk={rec.chunk_id} deleted={del_res.ok} status={del_res.status_code}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
