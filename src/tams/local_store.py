"""Streaming local chunking, SHA-256 integrity, atomic manifests, and reassembly.

Implements Phase 2 of TAMS using the Phase 1 ``TransferManifest`` contract.
Files are always processed in fixed-size streaming buffers so multi-GB files
never need to fit in memory.
"""

from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import os
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Callable

from tams.manifest import (
    ChunkRecord,
    ChunkState,
    TransferManifest,
    TransferState,
    utc_now_iso,
)

DEFAULT_STREAM_BUFFER_BYTES = 1024 * 1024  # 1 MiB
_COMPLETED_CHUNK_STATES: frozenset[ChunkState] = frozenset(
    {ChunkState.UPLOADED, ChunkState.DOWNLOADED, ChunkState.VERIFIED}
)


class TransferCancelledError(RuntimeError):
    """Raised when a streaming split or reassembly operation is cancelled."""


class IntegrityError(ValueError):
    """Raised when chunk or whole-file integrity verification fails."""


def chunk_filename(chunk_id: int) -> str:
    """Return the canonical local filename for a chunk index."""
    if chunk_id < 0:
        raise ValueError(f"chunk_id must be non-negative, got {chunk_id}")
    return f"chunk_{chunk_id:08d}.bin"


def compute_file_sha256(
    path: Path,
    *,
    buffer_size: int = DEFAULT_STREAM_BUFFER_BYTES,
) -> tuple[int, str]:
    """Stream ``path`` and return ``(size_bytes, sha256_hex)``."""
    if buffer_size <= 0:
        raise ValueError(f"buffer_size must be positive, got {buffer_size}")
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            block = handle.read(buffer_size)
            if not block:
                break
            hasher.update(block)
            total += len(block)
    return total, hasher.hexdigest()


def save_manifest_atomic(manifest: TransferManifest, manifest_path: Path) -> None:
    """Validate and atomically persist ``manifest`` as formatted JSON."""
    manifest.validate()
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(manifest.to_dict(), indent=2, sort_keys=False) + "\n"
    data = payload.encode("utf-8")

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{manifest_path.name}.",
        suffix=".tmp",
        dir=manifest_path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, manifest_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def load_manifest(manifest_path: Path) -> TransferManifest:
    """Load and validate a ``TransferManifest`` from disk.

    Malformed or corrupt JSON raises ``IntegrityError`` without modifying the
    file on disk.
    """
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise IntegrityError(f"Unable to read manifest {manifest_path.name}: {exc}") from exc
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise IntegrityError(
            f"Malformed JSON in manifest {manifest_path.name}: {exc.msg} "
            f"(line {exc.lineno}, col {exc.colno})"
        ) from exc
    return TransferManifest.from_dict(raw)


def _initial_chunks(size_bytes: int, chunk_size_bytes: int) -> list[ChunkRecord]:
    if size_bytes == 0:
        return []
    count = math.ceil(size_bytes / chunk_size_bytes)
    records: list[ChunkRecord] = []
    for chunk_id in range(count):
        offset = chunk_id * chunk_size_bytes
        length = min(chunk_size_bytes, size_bytes - offset)
        records.append(
            ChunkRecord(
                chunk_id=chunk_id,
                offset=offset,
                size_bytes=length,
                state=ChunkState.PENDING,
            )
        )
    return records


def _build_or_load_manifest(
    source_path: Path,
    manifest_path: Path,
    chunk_size_bytes: int,
    *,
    transfer_id: str | None,
    mime_hint: str | None,
    resume: bool,
) -> TransferManifest:
    size_bytes = source_path.stat().st_size
    if resume and manifest_path.is_file():
        manifest = load_manifest(manifest_path)
        if manifest.size_bytes != size_bytes:
            raise IntegrityError(
                f"Source size ({size_bytes}) does not match manifest "
                f"size_bytes ({manifest.size_bytes}) on resume."
            )
        if manifest.chunk_size_bytes != chunk_size_bytes:
            raise IntegrityError(
                f"Requested chunk_size_bytes ({chunk_size_bytes}) does not match "
                f"manifest ({manifest.chunk_size_bytes}) on resume."
            )
        return manifest

    guessed_mime, _ = mimetypes.guess_type(source_path.name)
    chunk_count = 0 if size_bytes == 0 else math.ceil(size_bytes / chunk_size_bytes)
    manifest = TransferManifest(
        transfer_id=transfer_id or f"tx-{uuid.uuid4().hex[:12]}",
        original_filename=source_path.name,
        size_bytes=size_bytes,
        chunk_size_bytes=chunk_size_bytes,
        chunk_count=chunk_count,
        chunks=_initial_chunks(size_bytes, chunk_size_bytes),
        mime_hint=mime_hint or guessed_mime or "application/octet-stream",
        state=TransferState.CREATED,
    )
    save_manifest_atomic(manifest, manifest_path)
    return manifest


def split_file_streaming(
    source_path: str | Path,
    chunks_dir: str | Path,
    manifest_path: str | Path,
    chunk_size_bytes: int,
    *,
    transfer_id: str | None = None,
    mime_hint: str | None = None,
    buffer_size: int = DEFAULT_STREAM_BUFFER_BYTES,
    resume: bool = False,
    cancel_event: threading.Event | None = None,
    max_chunks: int | None = None,
    on_chunk_done: Callable[[ChunkRecord], None] | None = None,
) -> TransferManifest:
    """Split ``source_path`` into indexed chunks with atomic manifest updates.

    Never loads the entire file or full chunk into RAM. When ``resume=True``,
    completed chunks whose files already exist with the expected byte length
    are skipped without re-reading or re-writing them.
    """
    src = Path(source_path)
    out_dir = Path(chunks_dir)
    mf_path = Path(manifest_path)

    if not src.is_file():
        raise FileNotFoundError(f"Source file not found: {src}")
    if chunk_size_bytes <= 0:
        raise ValueError(f"chunk_size_bytes must be positive, got {chunk_size_bytes}")
    if buffer_size <= 0:
        raise ValueError(f"buffer_size must be positive, got {buffer_size}")
    if max_chunks is not None and max_chunks < 0:
        raise ValueError(f"max_chunks must be non-negative, got {max_chunks}")

    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = _build_or_load_manifest(
        src,
        mf_path,
        chunk_size_bytes,
        transfer_id=transfer_id,
        mime_hint=mime_hint,
        resume=resume,
    )

    if manifest.size_bytes == 0:
        manifest.whole_file_sha256 = hashlib.sha256(b"").hexdigest()
        manifest.state = TransferState.UPLOADED
        manifest.updated_at = utc_now_iso()
        save_manifest_atomic(manifest, mf_path)
        return manifest

    manifest.state = TransferState.UPLOADING
    manifest.updated_at = utc_now_iso()
    save_manifest_atomic(manifest, mf_path)

    processed_this_call = 0
    with src.open("rb") as src_file:
        for rec in sorted(manifest.chunks, key=lambda c: c.chunk_id):
            chunk_path = out_dir / chunk_filename(rec.chunk_id)

            # Skip already-completed chunks on resume if the stored chunk exists.
            if (
                resume
                and rec.state in _COMPLETED_CHUNK_STATES
                and rec.sha256 is not None
                and chunk_path.is_file()
                and chunk_path.stat().st_size == rec.size_bytes
            ):
                continue

            if cancel_event is not None and cancel_event.is_set():
                manifest.state = TransferState.PAUSED
                manifest.updated_at = utc_now_iso()
                save_manifest_atomic(manifest, mf_path)
                raise TransferCancelledError(
                    f"Split cancelled before chunk {rec.chunk_id}."
                )

            if max_chunks is not None and processed_this_call >= max_chunks:
                manifest.state = TransferState.INTERRUPTED
                manifest.updated_at = utc_now_iso()
                save_manifest_atomic(manifest, mf_path)
                return manifest

            rec.state = ChunkState.IN_FLIGHT
            rec.attempts += 1
            rec.updated_at = utc_now_iso()
            save_manifest_atomic(manifest, mf_path)

            src_file.seek(rec.offset)
            remaining = rec.size_bytes
            chunk_hasher = hashlib.sha256()

            fd, tmp_name = tempfile.mkstemp(
                prefix=f".chunk_{rec.chunk_id:08d}.",
                suffix=".tmp",
                dir=out_dir,
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as tmp_file:
                    while remaining > 0:
                        if cancel_event is not None and cancel_event.is_set():
                            raise TransferCancelledError(
                                f"Split cancelled mid-chunk {rec.chunk_id}."
                            )
                        to_read = min(buffer_size, remaining)
                        block = src_file.read(to_read)
                        if not block:
                            raise IntegrityError(
                                f"Unexpected EOF while reading chunk {rec.chunk_id} "
                                f"(missing {remaining} bytes)."
                            )
                        tmp_file.write(block)
                        chunk_hasher.update(block)
                        remaining -= len(block)
                    tmp_file.flush()
                    os.fsync(tmp_file.fileno())
                os.replace(tmp_path, chunk_path)
            except TransferCancelledError:
                tmp_path.unlink(missing_ok=True)
                rec.state = ChunkState.PENDING
                rec.updated_at = utc_now_iso()
                manifest.state = TransferState.PAUSED
                manifest.updated_at = utc_now_iso()
                save_manifest_atomic(manifest, mf_path)
                raise
            except Exception:
                tmp_path.unlink(missing_ok=True)
                rec.state = ChunkState.FAILED
                rec.updated_at = utc_now_iso()
                manifest.state = TransferState.FAILED
                manifest.updated_at = utc_now_iso()
                save_manifest_atomic(manifest, mf_path)
                raise

            rec.sha256 = chunk_hasher.hexdigest()
            rec.state = ChunkState.UPLOADED
            rec.updated_at = utc_now_iso()
            manifest.updated_at = utc_now_iso()
            save_manifest_atomic(manifest, mf_path)

            processed_this_call += 1
            if on_chunk_done is not None:
                on_chunk_done(rec)

    # All chunks completed — compute whole-file SHA-256 streaming from source.
    if manifest.whole_file_sha256 is None:
        total_bytes, whole_sha256 = compute_file_sha256(src, buffer_size=buffer_size)
        if total_bytes != manifest.size_bytes:
            raise IntegrityError(
                f"Source size changed during split ({total_bytes} != {manifest.size_bytes})."
            )
        manifest.whole_file_sha256 = whole_sha256

    manifest.state = TransferState.UPLOADED
    manifest.updated_at = utc_now_iso()
    save_manifest_atomic(manifest, mf_path)
    return manifest


def reassemble_file_streaming(
    manifest_path: str | Path,
    chunks_dir: str | Path,
    output_path: str | Path,
    *,
    overwrite: bool = False,
    buffer_size: int = DEFAULT_STREAM_BUFFER_BYTES,
    cancel_event: threading.Event | None = None,
) -> TransferManifest:
    """Reassemble chunks by index and atomically place the verified file.

    Verifies every chunk's existence, byte size, and SHA-256 digest, plus the
    whole-file byte count and SHA-256 digest before moving into ``output_path``.
    Corrupt, missing, or mismatched input never produces a ``VERIFIED`` state
    or overwrites the destination path.
    """
    mf_path = Path(manifest_path)
    in_dir = Path(chunks_dir)
    dest = Path(output_path)

    if buffer_size <= 0:
        raise ValueError(f"buffer_size must be positive, got {buffer_size}")
    if dest.exists() and not overwrite:
        raise FileExistsError(
            f"Destination already exists and overwrite=False: {dest}"
        )

    manifest = load_manifest(mf_path)
    manifest.validate()

    if manifest.whole_file_sha256 is None:
        raise IntegrityError("Manifest is missing whole_file_sha256; cannot verify.")

    expected_count = manifest.chunk_count
    if len(manifest.chunks) != expected_count:
        raise IntegrityError(
            f"Manifest chunk list length ({len(manifest.chunks)}) != "
            f"chunk_count ({expected_count})."
        )

    # Check chunk files exist before beginning assembly.
    sorted_chunks = sorted(manifest.chunks, key=lambda c: c.chunk_id)
    expected_ids = list(range(expected_count))
    actual_ids = [c.chunk_id for c in sorted_chunks]
    if actual_ids != expected_ids:
        raise IntegrityError(
            f"Manifest chunk IDs are not contiguous 0..{expected_count - 1}."
        )

    for rec in sorted_chunks:
        cpath = in_dir / chunk_filename(rec.chunk_id)
        if not cpath.is_file():
            raise IntegrityError(
                f"Missing chunk file for chunk_id={rec.chunk_id}: {cpath.name}"
            )
        if rec.sha256 is None:
            raise IntegrityError(f"Chunk {rec.chunk_id} is missing SHA-256 digest.")

    dest.parent.mkdir(parents=True, exist_ok=True)
    manifest.state = TransferState.VERIFYING
    manifest.updated_at = utc_now_iso()
    save_manifest_atomic(manifest, mf_path)

    whole_hasher = hashlib.sha256()
    total_written = 0

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dest.name}.",
        suffix=".assembling",
        dir=dest.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out_file:
            for rec in sorted_chunks:
                if cancel_event is not None and cancel_event.is_set():
                    raise TransferCancelledError(
                        f"Reassembly cancelled before chunk {rec.chunk_id}."
                    )

                cpath = in_dir / chunk_filename(rec.chunk_id)
                chunk_hasher = hashlib.sha256()
                chunk_bytes = 0

                with cpath.open("rb") as chunk_file:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise TransferCancelledError(
                                f"Reassembly cancelled mid-chunk {rec.chunk_id}."
                            )
                        block = chunk_file.read(buffer_size)
                        if not block:
                            break
                        out_file.write(block)
                        chunk_hasher.update(block)
                        whole_hasher.update(block)
                        chunk_bytes += len(block)

                if chunk_bytes != rec.size_bytes:
                    raise IntegrityError(
                        f"Chunk {rec.chunk_id} size mismatch: "
                        f"got {chunk_bytes}, expected {rec.size_bytes}."
                    )
                if chunk_hasher.hexdigest() != rec.sha256:
                    raise IntegrityError(
                        f"Chunk {rec.chunk_id} SHA-256 mismatch."
                    )

                total_written += chunk_bytes

            out_file.flush()
            os.fsync(out_file.fileno())

        if total_written != manifest.size_bytes:
            raise IntegrityError(
                f"Reassembled size mismatch: got {total_written}, "
                f"expected {manifest.size_bytes}."
            )
        if whole_hasher.hexdigest() != manifest.whole_file_sha256:
            raise IntegrityError("Whole-file SHA-256 mismatch after reassembly.")

        os.replace(tmp_path, dest)
    except TransferCancelledError:
        tmp_path.unlink(missing_ok=True)
        manifest.state = TransferState.PAUSED
        manifest.updated_at = utc_now_iso()
        save_manifest_atomic(manifest, mf_path)
        raise
    except Exception:
        tmp_path.unlink(missing_ok=True)
        manifest.state = TransferState.FAILED
        manifest.updated_at = utc_now_iso()
        save_manifest_atomic(manifest, mf_path)
        raise

    now = utc_now_iso()
    for rec in manifest.chunks:
        rec.state = ChunkState.VERIFIED
        rec.updated_at = now
    manifest.state = TransferState.VERIFIED
    manifest.updated_at = now
    save_manifest_atomic(manifest, mf_path)
    return manifest


def verify_reassembled_file(
    manifest: TransferManifest,
    file_path: str | Path,
    *,
    buffer_size: int = DEFAULT_STREAM_BUFFER_BYTES,
) -> bool:
    """Return True only when ``file_path`` matches manifest size and SHA-256."""
    path = Path(file_path)
    if not path.is_file() or manifest.whole_file_sha256 is None:
        return False
    size_bytes, digest = compute_file_sha256(path, buffer_size=buffer_size)
    return size_bytes == manifest.size_bytes and digest == manifest.whole_file_sha256
