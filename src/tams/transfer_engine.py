"""Durable, crash-safe chunk transfer state updater for Phase 4.

Persists manifest updates atomically per chunk so an interrupted/killed transfer
resumes without re-uploading completed chunks or falsely marking anything done.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from tams.adapters.retry import RetryPolicy, execute_with_retry
from tams.contracts import DestinationRef, ProviderErrorCode, StorageProviderAdapter
from tams.local_store import (
    IntegrityError,
    chunk_filename,
    load_manifest,
    save_manifest_atomic,
)
from tams.manifest import ChunkState, TransferManifest, TransferState, utc_now_iso
from tams.security import redact_secrets

_REMOTE_UPLOADED_STATES: frozenset[ChunkState] = frozenset(
    {ChunkState.UPLOADED, ChunkState.DOWNLOADED, ChunkState.VERIFIED}
)


async def upload_chunks_durable(
    adapter: StorageProviderAdapter,
    destination: DestinationRef,
    manifest_path: str | Path,
    chunks_dir: str | Path,
    *,
    retry_policy: RetryPolicy | None = None,
    max_chunks: int | None = None,
) -> TransferManifest:
    """Upload pending chunks durably, skipping chunks already uploaded remotely."""
    mf_path = Path(manifest_path)
    src_dir = Path(chunks_dir)
    manifest = load_manifest(mf_path)
    policy = retry_policy or RetryPolicy()

    manifest.state = TransferState.UPLOADING
    manifest.updated_at = utc_now_iso()
    save_manifest_atomic(manifest, mf_path)

    sent_this_call = 0
    for rec in sorted(manifest.chunks, key=lambda c: c.chunk_id):
        # Idempotent resume guard: skip chunks already recorded with a remote ref.
        if rec.state in _REMOTE_UPLOADED_STATES and rec.remote_refs:
            continue

        if max_chunks is not None and sent_this_call >= max_chunks:
            manifest.state = TransferState.INTERRUPTED
            manifest.updated_at = utc_now_iso()
            save_manifest_atomic(manifest, mf_path)
            return manifest

        cpath = src_dir / chunk_filename(rec.chunk_id)
        if not cpath.is_file():
            rec.state = ChunkState.FAILED
            rec.updated_at = utc_now_iso()
            manifest.state = TransferState.FAILED
            manifest.updated_at = utc_now_iso()
            save_manifest_atomic(manifest, mf_path)
            raise FileNotFoundError(f"Missing local chunk file: {cpath}")

        data = cpath.read_bytes()
        if rec.sha256 is not None and hashlib.sha256(data).hexdigest() != rec.sha256:
            rec.state = ChunkState.FAILED
            rec.updated_at = utc_now_iso()
            manifest.state = TransferState.FAILED
            manifest.updated_at = utc_now_iso()
            save_manifest_atomic(manifest, mf_path)
            raise IntegrityError(f"Local chunk {rec.chunk_id} SHA-256 mismatch before upload.")

        rec.state = ChunkState.IN_FLIGHT
        rec.updated_at = utc_now_iso()
        save_manifest_atomic(manifest, mf_path)

        result, attempts = await execute_with_retry(
            lambda d=data, cid=rec.chunk_id, tid=manifest.transfer_id: adapter.upload(
                destination, cid, d, filename=chunk_filename(cid), transfer_id=tid
            ),
            policy=policy,
        )
        rec.attempts += attempts
        rec.updated_at = utc_now_iso()

        if not result.ok or result.value is None:
            rec.state = ChunkState.FAILED
            manifest.state = TransferState.FAILED
            manifest.updated_at = utc_now_iso()
            save_manifest_atomic(manifest, mf_path)
            msg = result.error.message if result.error else "Unknown upload error"
            raise RuntimeError(f"Chunk {rec.chunk_id} upload failed: {msg}")

        rec.remote_refs.append(result.value)
        rec.state = ChunkState.UPLOADED
        manifest.updated_at = utc_now_iso()
        save_manifest_atomic(manifest, mf_path)
        sent_this_call += 1

    manifest.state = TransferState.UPLOADED
    manifest.updated_at = utc_now_iso()
    save_manifest_atomic(manifest, mf_path)
    return manifest


async def download_chunks_durable(
    adapter: StorageProviderAdapter,
    manifest_path: str | Path,
    out_chunks_dir: str | Path,
    *,
    retry_policy: RetryPolicy | None = None,
) -> TransferManifest:
    """Download recorded chunks atomically with SHA-256 verification per chunk."""
    mf_path = Path(manifest_path)
    out_dir = Path(out_chunks_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(mf_path)
    policy = retry_policy or RetryPolicy()

    manifest.state = TransferState.DOWNLOADING
    manifest.updated_at = utc_now_iso()
    save_manifest_atomic(manifest, mf_path)

    for rec in sorted(manifest.chunks, key=lambda c: c.chunk_id):
        dest_chunk = out_dir / chunk_filename(rec.chunk_id)
        if (
            rec.state in (ChunkState.DOWNLOADED, ChunkState.VERIFIED)
            and dest_chunk.is_file()
            and dest_chunk.stat().st_size == rec.size_bytes
        ):
            continue

        if not rec.remote_refs:
            rec.state = ChunkState.FAILED
            manifest.state = TransferState.FAILED
            manifest.updated_at = utc_now_iso()
            save_manifest_atomic(manifest, mf_path)
            raise IntegrityError(f"Chunk {rec.chunk_id} has no remote_refs to download.")

        remote_ref = rec.remote_refs[-1]
        result, attempts = await execute_with_retry(
            lambda ref=remote_ref: adapter.download(ref),
            policy=policy,
        )
        rec.attempts += attempts
        rec.updated_at = utc_now_iso()

        if not result.ok or result.value is None:
            rec.state = ChunkState.FAILED
            manifest.state = TransferState.FAILED
            manifest.updated_at = utc_now_iso()
            save_manifest_atomic(manifest, mf_path)
            err = result.error
            if err is None:
                category = "missing_object" if result.status_code == 404 else "provider_error"
                msg = "Unknown download error"
            elif err.code == ProviderErrorCode.NOT_FOUND or result.status_code == 404:
                category = "missing_object"
                msg = err.message
            elif err.code == ProviderErrorCode.CHECKSUM_MISMATCH:
                category = "checksum_mismatch"
                msg = err.message
            elif err.code in (
                ProviderErrorCode.TIMEOUT,
                ProviderErrorCode.NETWORK_ERROR,
                ProviderErrorCode.SERVER_ERROR,
                ProviderErrorCode.RATE_LIMITED,
            ):
                category = "transport_failure"
                msg = err.message
            elif err.code == ProviderErrorCode.AUTH_ERROR:
                category = "auth_error"
                msg = err.message
            else:
                category = "provider_error"
                msg = err.message
            prov = f"{remote_ref.provider}:{remote_ref.destination_alias}"
            raise RuntimeError(
                redact_secrets(
                    f"Chunk {rec.chunk_id} retrieval failed [provider={prov}, category={category}, detail={msg}]."
                )
            )

        data = result.value
        if rec.sha256 is not None and hashlib.sha256(data).hexdigest() != rec.sha256:
            rec.state = ChunkState.FAILED
            manifest.state = TransferState.FAILED
            manifest.updated_at = utc_now_iso()
            save_manifest_atomic(manifest, mf_path)
            prov = f"{remote_ref.provider}:{remote_ref.destination_alias}"
            raise IntegrityError(
                f"Chunk {rec.chunk_id} retrieval failed "
                f"[provider={prov}, category=checksum_mismatch, detail=downloaded chunk SHA-256 mismatch]."
            )

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".chunk_{rec.chunk_id:08d}.",
            suffix=".tmp",
            dir=out_dir,
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, dest_chunk)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        rec.state = ChunkState.DOWNLOADED
        manifest.updated_at = utc_now_iso()
        save_manifest_atomic(manifest, mf_path)

    return manifest
