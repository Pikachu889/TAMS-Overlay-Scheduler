"""Large-file streaming round-trip verification for TAMS Phase 2.

Keeps peak disk usage bounded (important when free disk space is < 10 GB) by
deleting the generated source file *after* recording its size/SHA-256 and
splitting it into chunks on the multi-GB tier before reassembling and verifying.
"""

from __future__ import annotations

import hashlib
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.local_store import (
    compute_file_sha256,
    reassemble_file_streaming,
    split_file_streaming,
)
from tams.manifest import TransferState

CHUNK_SIZE_15_MIB = 15 * 1024 * 1024


def _generate_streaming_file(path: Path, size_bytes: int, block_bytes: int = 4 * 1024 * 1024) -> str:
    """Stream deterministic pseudo-random blocks to disk and return SHA-256."""
    hasher = hashlib.sha256()
    remaining = size_bytes
    idx = 0
    # Fast deterministic pattern (unique per block)
    seed_block = bytearray(block_bytes)
    for i in range(0, block_bytes, 4096):
        seed_block[i : i + 8] = (i & 0xFFFFFFFFFFFFFFFF).to_bytes(8, "little")

    with path.open("wb") as handle:
        while remaining > 0:
            to_write = min(block_bytes, remaining)
            seed_block[0:8] = idx.to_bytes(8, "little")
            view = memoryview(seed_block)[:to_write]
            handle.write(view)
            hasher.update(view)
            remaining -= to_write
            idx += 1
    return hasher.hexdigest()


def run_large_roundtrip(label: str, size_mib: int, chunk_size: int, *, drop_source_before_reassemble: bool) -> None:
    size_bytes = size_mib * 1024 * 1024
    free_gb = shutil.disk_usage(ROOT).free / (1024**3)
    print(f"[START] {label}: size={size_mib} MiB, chunk={chunk_size // (1024 * 1024)} MiB, free_disk={free_gb:.2f} GiB")

    with tempfile.TemporaryDirectory(prefix=f"tams_{label}_") as tmp:
        base = Path(tmp)
        src = base / f"{label}.bin"
        chunks_dir = base / "chunks"
        manifest_path = base / "manifest.json"
        out = base / f"{label}_reassembled.bin"

        t0 = time.perf_counter()
        orig_sha = _generate_streaming_file(src, size_bytes)
        t_gen = time.perf_counter() - t0

        t1 = time.perf_counter()
        manifest = split_file_streaming(src, chunks_dir, manifest_path, chunk_size)
        t_split = time.perf_counter() - t1

        assert manifest.state == TransferState.UPLOADED
        assert manifest.size_bytes == size_bytes
        assert manifest.whole_file_sha256 == orig_sha

        if drop_source_before_reassemble:
            src.unlink()

        t2 = time.perf_counter()
        done = reassemble_file_streaming(manifest_path, chunks_dir, out)
        t_join = time.perf_counter() - t2

        assert done.state == TransferState.VERIFIED
        out_size, out_sha = compute_file_sha256(out)
        assert out_size == size_bytes
        assert out_sha == orig_sha

        print(
            f"[PASS] {label}: chunks={done.chunk_count}, size={out_size} B, "
            f"sha256={out_sha[:16]}..., gen={t_gen:.2f}s, split={t_split:.2f}s, "
            f"reassemble={t_join:.2f}s"
        )


def main() -> None:
    run_large_roundtrip("256MiB", 256, CHUNK_SIZE_15_MIB, drop_source_before_reassemble=False)
    run_large_roundtrip("2048MiB", 2048, CHUNK_SIZE_15_MIB, drop_source_before_reassemble=True)


if __name__ == "__main__":
    main()
