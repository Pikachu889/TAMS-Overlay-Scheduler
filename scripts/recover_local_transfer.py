"""Read-only local recovery utility for TAMS transfers with intact local chunks.

Verifies every local chunk's size and SHA-256 against the authoritative local
manifest, streams reassembly into an atomic output file, checks the whole-file
size and SHA-256, and verifies ZIP integrity when the filename ends with .zip.

Never modifies manifest.json, never deletes source chunks, and never touches
remote providers.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR / "src") not in sys.path:
    sys.path.insert(0, str(ROOT_DIR / "src"))

from tams.local_store import IntegrityError, chunk_filename, load_manifest
from tams.security import sanitize_filename

STREAM_BLOCK_BYTES = 256 * 1024


def recover_local_transfer(
    manifest_path: str | Path,
    *,
    chunks_dir: str | Path | None = None,
    output_path: str | Path | None = None,
    verify_only: bool = False,
    overwrite: bool = False,
) -> dict[str, Any]:
    mf_path = Path(manifest_path)
    if not mf_path.is_file():
        raise FileNotFoundError(f"Manifest not found: {mf_path}")

    manifest = load_manifest(mf_path)
    src_chunks_dir = Path(chunks_dir) if chunks_dir else (mf_path.parent / "chunks")
    if not src_chunks_dir.is_dir():
        raise FileNotFoundError(f"Chunks directory not found: {src_chunks_dir}")

    safe_name = sanitize_filename(manifest.original_filename)
    dest_path = Path(output_path) if output_path else (mf_path.parent / f"recovered_{safe_name}")
    if not verify_only and dest_path.exists() and not overwrite:
        raise FileExistsError(
            f"Output file already exists: {dest_path}. Pass --overwrite to replace."
        )

    ordered = sorted(manifest.chunks, key=lambda c: c.chunk_id)
    whole_hasher = hashlib.sha256()
    total_bytes = 0
    chunk_results: list[dict[str, Any]] = []

    # Pass 1: verify every local chunk before writing anything
    for rec in ordered:
        cpath = src_chunks_dir / chunk_filename(rec.chunk_id)
        if not cpath.is_file():
            raise FileNotFoundError(f"Missing local chunk {rec.chunk_id}: {cpath}")
        h = hashlib.sha256()
        sz = 0
        with cpath.open("rb") as fh:
            while True:
                buf = fh.read(STREAM_BLOCK_BYTES)
                if not buf:
                    break
                h.update(buf)
                whole_hasher.update(buf)
                sz += len(buf)
        digest = h.hexdigest()
        if sz != rec.size_bytes:
            raise IntegrityError(
                f"Chunk {rec.chunk_id} size mismatch: expected {rec.size_bytes}, got {sz}."
            )
        if rec.sha256 is not None and digest != rec.sha256:
            raise IntegrityError(
                f"Chunk {rec.chunk_id} SHA-256 mismatch: expected {rec.sha256}, got {digest}."
            )
        total_bytes += sz
        chunk_results.append({"chunk_id": rec.chunk_id, "size_bytes": sz, "sha256": digest, "ok": True})

    whole_digest = whole_hasher.hexdigest()
    if total_bytes != manifest.size_bytes:
        raise IntegrityError(
            f"Combined size mismatch: expected {manifest.size_bytes}, got {total_bytes}."
        )
    if manifest.whole_file_sha256 is not None and whole_digest != manifest.whole_file_sha256:
        raise IntegrityError(
            f"Whole-file SHA-256 mismatch: expected {manifest.whole_file_sha256}, got {whole_digest}."
        )

    result: dict[str, Any] = {
        "ok": True,
        "transfer_id": manifest.transfer_id,
        "original_filename": manifest.original_filename,
        "chunks_verified": len(chunk_results),
        "size_bytes": total_bytes,
        "whole_file_sha256": whole_digest,
        "output_path": None,
        "zip_check": "skipped",
    }
    if verify_only:
        return result

    # Pass 2: stream reassembly to atomic temp file and move into destination
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".recover_", suffix=".tmp", dir=dest_path.parent)
    tmp_path = Path(tmp_name)
    out_hasher = hashlib.sha256()
    out_bytes = 0
    try:
        with os.fdopen(fd, "wb") as out_fh:
            for rec in ordered:
                cpath = src_chunks_dir / chunk_filename(rec.chunk_id)
                with cpath.open("rb") as in_fh:
                    while True:
                        buf = in_fh.read(STREAM_BLOCK_BYTES)
                        if not buf:
                            break
                        out_fh.write(buf)
                        out_hasher.update(buf)
                        out_bytes += len(buf)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        if out_bytes != manifest.size_bytes or out_hasher.hexdigest() != whole_digest:
            raise IntegrityError("Recovered output failed final streaming integrity check.")
        os.replace(tmp_path, dest_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    result["output_path"] = str(dest_path)
    if dest_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(dest_path, "r") as zf:
            bad_member = zf.testzip()
        if bad_member is not None:
            raise IntegrityError(f"ZIP CRC integrity failure on member: {bad_member}")
        result["zip_check"] = "ok"
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify local TAMS chunks and reconstruct the original file without altering manifest/chunks."
    )
    parser.add_argument("--manifest", required=True, help="Path to local manifest.json")
    parser.add_argument("--chunks-dir", default=None, help="Override chunks directory (default: <manifest_dir>/chunks)")
    parser.add_argument("--output", default=None, help="Override output file path")
    parser.add_argument("--verify-only", action="store_true", help="Only verify hashes; do not write output")
    parser.add_argument("--overwrite", action="store_true", help="Allow overwriting existing output file")
    args = parser.parse_args(argv)

    res = recover_local_transfer(
        args.manifest,
        chunks_dir=args.chunks_dir,
        output_path=args.output,
        verify_only=args.verify_only,
        overwrite=args.overwrite,
    )
    print(f"[RECOVERED] transfer_id={res['transfer_id']} chunks={res['chunks_verified']} size_bytes={res['size_bytes']}")
    print(f"[RECOVERED] sha256={res['whole_file_sha256']} zip_check={res['zip_check']}")
    if res["output_path"]:
        print(f"[RECOVERED] output_path={res['output_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
