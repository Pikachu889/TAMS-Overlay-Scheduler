"""Crash-safe session recovery validation and cleanup for TAMS (Phase 68).

Inspects interrupted transfers persisted in SQLite alongside their local
manifests and managed staging folders to determine whether a session can be:
  - ``"uncertain_completion"``: all chunks already confirmed; reconcile without re-uploading
  - ``"resumable"``: manifest and required inputs valid; resume remaining chunks only
  - ``"retryable"``: saved state corrupt/stale, but source file intact; clean retry under same ID
  - ``"unrecoverable"``: missing source file / insufficient state; explain clearly and offer Discard

Zero external dependencies (stdlib + ``tams.local_store`` / ``tams.manifest`` / ``tams.security``).
Never exposes raw local filesystem paths or credentials in user-facing messages.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from tams.local_store import (
    chunk_filename,
    load_manifest,
    save_manifest_atomic,
    verify_reassembled_file,
)
from tams.manifest import ChunkState, TransferManifest, TransferState
from tams.security import redact_secrets

IN_PROGRESS_STATES: tuple[str, ...] = (
    "created",
    "splitting",
    "uploading",
    "downloading",
    "verifying",
)
RECOVERABLE_STATES: tuple[str, ...] = IN_PROGRESS_STATES + ("paused", "interrupted")

_CONFIRMED_CHUNK_STATES: frozenset[ChunkState] = frozenset(
    {ChunkState.UPLOADED, ChunkState.DOWNLOADED, ChunkState.VERIFIED}
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(262_144), b""):
            h.update(block)
    return h.hexdigest()


def find_incomplete_temp_files(tx_dir: Path) -> list[Path]:
    """Return leftover ``.tmp`` atomic-write artifacts inside managed transfer dirs."""
    found: list[Path] = []
    if not tx_dir.is_dir():
        return found
    for sub in (tx_dir, tx_dir / "chunks", tx_dir / "downloaded"):
        if not sub.is_dir():
            continue
        try:
            for item in sub.iterdir():
                if item.is_file() and (item.name.endswith(".tmp") or item.name.endswith(".part")):
                    found.append(item)
        except OSError:
            continue
    return sorted(found)


def cleanup_incomplete_writes(tx_dir: Path) -> int:
    """Safely remove leftover ``.tmp`` / ``.part`` files without touching manifests or source files."""
    removed = 0
    for tmp_path in find_incomplete_temp_files(tx_dir):
        try:
            tmp_path.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
    return removed


def normalize_manifest_for_resume(manifest_path: Path) -> dict[str, Any]:
    """Validate and repair uncertain chunk states & duplicate remote refs atomically."""
    mf = load_manifest(manifest_path)
    reset_chunks = 0
    promoted_chunks = 0
    deduped_refs = 0

    for chunk in mf.chunks:
        # Deduplicate remote references while preserving order
        seen_keys: set[tuple[str, str, str]] = set()
        unique_refs = []
        for ref in chunk.remote_refs:
            key = (
                str(ref.provider or "").lower(),
                str(ref.destination_alias or ""),
                str(ref.remote_id or ""),
            )
            if key in seen_keys:
                deduped_refs += 1
                continue
            seen_keys.add(key)
            unique_refs.append(ref)
        chunk.remote_refs = unique_refs

        # Repair inconsistent state vs. confirmed remote_refs
        if chunk.state in _CONFIRMED_CHUNK_STATES and not chunk.remote_refs:
            chunk.state = ChunkState.PENDING
            reset_chunks += 1
        elif chunk.state in (ChunkState.PENDING, ChunkState.IN_FLIGHT, ChunkState.FAILED) and chunk.remote_refs:
            chunk.state = ChunkState.UPLOADED
            promoted_chunks += 1

    repaired = bool(reset_chunks or promoted_chunks or deduped_refs)
    if repaired:
        save_manifest_atomic(mf, manifest_path)

    confirmed = sum(1 for c in mf.chunks if c.remote_refs)
    return {
        "repaired": repaired,
        "reset_chunks": reset_chunks,
        "promoted_chunks": promoted_chunks,
        "deduplicated_refs": deduped_refs,
        "confirmed_uploaded": confirmed,
        "total_chunks": len(mf.chunks),
    }


def _decode_destinations(raw_json: Any, manifest: TransferManifest | None) -> list[str]:
    dests: list[str] = []
    if isinstance(raw_json, str) and raw_json.strip():
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                dests = [str(x).strip() for x in parsed if str(x).strip()]
        except json.JSONDecodeError:
            dests = []
    if not dests and manifest is not None:
        seen: set[str] = set()
        for c in manifest.chunks:
            for ref in c.remote_refs:
                rk = f"{ref.provider}:{ref.destination_alias}"
                if rk not in seen:
                    seen.add(rk)
                    dests.append(rk)
    return dests


def _count_verified_downloaded_chunks(manifest: TransferManifest, dl_dir: Path) -> tuple[int, int]:
    """Return ``(valid_local_chunks, corrupt_local_chunks)`` inside ``dl_dir``."""
    if not dl_dir.is_dir():
        return 0, 0
    valid = 0
    corrupt = 0
    for c in manifest.chunks:
        cpath = dl_dir / chunk_filename(c.chunk_id)
        if not cpath.is_file():
            continue
        try:
            st = cpath.stat()
            if st.st_size != c.size_bytes:
                corrupt += 1
                continue
            if c.sha256 and _sha256_file(cpath) != c.sha256:
                corrupt += 1
                continue
            valid += 1
        except OSError:
            corrupt += 1
    return valid, corrupt


def validate_recovery_state(
    record: dict[str, Any],
    work_dir: Path,
    *,
    available_destinations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Diagnose an unfinished transfer record and recommend Resume, Retry, or Discard."""
    tid = str(record.get("transfer_id") or "").strip()
    filename = Path(str(record.get("filename") or "unnamed")).name
    state = str(record.get("state") or "interrupted").strip().lower()
    op_kind = str(record.get("operation_kind") or "upload").strip().lower()
    is_download_stage = op_kind == "download" or state in ("downloading", "verifying")
    tx_dir = work_dir / tid
    mf_raw = record.get("manifest_path")
    mf_path = Path(str(mf_raw)) if mf_raw else (tx_dir / "manifest.json")
    tmp_files = find_incomplete_temp_files(tx_dir)

    manifest: TransferManifest | None = None
    manifest_valid = False
    manifest_error = ""
    if mf_path.is_file():
        try:
            manifest = load_manifest(mf_path)
            manifest_valid = True
        except Exception as exc:
            manifest_error = redact_secrets(f"{type(exc).__name__}: {exc}")
    else:
        manifest_error = "Saved manifest file is missing."

    source_raw = str(record.get("source_path") or "").strip()
    source_exists = False
    source_size_matches = False
    expected_size = int(record.get("size_bytes") or (manifest.size_bytes if manifest else 0))
    if source_raw and "\x00" not in source_raw:
        try:
            sp = Path(source_raw)
            if sp.is_file():
                source_exists = True
                source_size_matches = sp.stat().st_size == expected_size
        except OSError:
            source_exists = False

    destinations = _decode_destinations(record.get("destinations_json"), manifest)
    avail_map = {
        str(d.get("id")): bool(d.get("configured"))
        for d in (available_destinations or [])
        if d.get("id")
    }
    dests_configured = bool(destinations) and (
        not avail_map or any(avail_map.get(d, False) for d in destinations)
    )

    total_chunks = int(record.get("chunk_count") or 0)
    confirmed_chunks = 0
    uncertain_chunks = 0
    valid_dl_chunks = 0
    corrupt_dl_chunks = 0
    output_already_verified = False

    if manifest_valid and manifest is not None:
        total_chunks = int(manifest.chunk_count)
        for c in manifest.chunks:
            has_ref = bool(c.remote_refs)
            if has_ref:
                confirmed_chunks += 1
            if (c.state in _CONFIRMED_CHUNK_STATES and not has_ref) or (
                c.state in (ChunkState.PENDING, ChunkState.IN_FLIGHT, ChunkState.FAILED) and has_ref
            ):
                uncertain_chunks += 1
        if is_download_stage:
            valid_dl_chunks, corrupt_dl_chunks = _count_verified_downloaded_chunks(
                manifest, tx_dir / "downloaded"
            )
            out_raw = record.get("output_path")
            out_path = Path(str(out_raw)) if out_raw else (tx_dir / f"verified_{filename}")
            if out_path.is_file() and manifest.whole_file_sha256:
                try:
                    output_already_verified = verify_reassembled_file(manifest, out_path)
                except Exception:
                    output_already_verified = False

    remaining_chunks = max(0, total_chunks - (valid_dl_chunks if is_download_stage else confirmed_chunks))
    tmp_note = (
        f" {len(tmp_files)} incomplete temporary file(s) will be cleaned automatically."
        if tmp_files
        else ""
    )

    # Classification logic
    if is_download_stage:
        if output_already_verified:
            status = "uncertain_completion"
            label = "Ready to Reconcile"
            tone = "ok"
            can_resume, can_retry, can_discard = True, True, True
            recommended = "resume"
            explanation = (
                "Verified output file is already intact on disk, but completion was not recorded. "
                "Resume will verify and finalize without re-downloading chunks."
            )
        elif manifest_valid and total_chunks >= 0 and confirmed_chunks == total_chunks and dests_configured:
            status = "resumable"
            label = "Resumable Download"
            tone = "warn"
            can_resume, can_retry, can_discard = True, True, True
            recommended = "resume"
            extra = (
                f" {corrupt_dl_chunks} corrupt local chunk(s) will be re-downloaded."
                if corrupt_dl_chunks
                else ""
            )
            explanation = (
                f"Retrieval stopped with {valid_dl_chunks}/{total_chunks} valid local chunk(s). "
                f"Resume will download only missing or damaged chunks and verify SHA-256.{extra}{tmp_note}"
            )
        elif not manifest_valid:
            status = "unrecoverable"
            label = "Unrecoverable"
            tone = "err"
            can_resume, can_retry, can_discard = False, False, True
            recommended = "discard"
            explanation = f"Cannot resume retrieval because the saved manifest is missing or corrupt ({manifest_error})."
        else:
            status = "unrecoverable"
            label = "Unrecoverable"
            tone = "err"
            can_resume, can_retry, can_discard = False, False, True
            recommended = "discard"
            explanation = (
                f"Only {confirmed_chunks}/{total_chunks} remote chunk references exist or providers are unavailable."
            )
    else:
        verify_rt = bool(record.get("verify_round_trip"))
        if (
            manifest_valid
            and manifest is not None
            and not verify_rt
            and total_chunks > 0
            and confirmed_chunks == total_chunks
            and uncertain_chunks == 0
        ):
            status = "uncertain_completion"
            label = "Ready to Reconcile"
            tone = "ok"
            can_resume, can_retry, can_discard = True, bool(source_exists and dests_configured), True
            recommended = "resume"
            explanation = (
                f"All {confirmed_chunks}/{total_chunks} chunk(s) are confirmed in the saved manifest, "
                f"but completion was not finalized before restart. Resume will reconcile with 0 re-uploads.{tmp_note}"
            )
        elif (
            manifest_valid
            and source_exists
            and source_size_matches
            and dests_configured
        ):
            status = "resumable"
            label = "Resumable Upload"
            tone = "warn"
            can_resume, can_retry, can_discard = True, True, True
            recommended = "resume"
            unc_note = (
                f" {uncertain_chunks} uncertain chunk state(s) will be repaired from manifest references."
                if uncertain_chunks
                else ""
            )
            explanation = (
                f"{confirmed_chunks}/{total_chunks} chunk(s) already confirmed; "
                f"{remaining_chunks} remaining. Resume skips confirmed chunks.{unc_note}{tmp_note}"
            )
        elif source_exists and dests_configured:
            status = "retryable"
            label = "Retry Needed"
            tone = "warn"
            can_resume, can_retry, can_discard = False, True, True
            recommended = "retry"
            if not manifest_valid:
                explanation = (
                    f"Saved manifest could not be validated ({manifest_error}), "
                    "but the original source file is still available. Use Retry to restart cleanly."
                )
            else:
                explanation = (
                    "The original source file size changed since the interrupted upload. "
                    "Resume is blocked for integrity safety — use Retry to upload cleanly."
                )
        else:
            status = "unrecoverable"
            label = "Unrecoverable"
            tone = "err"
            can_resume, can_retry, can_discard = False, False, True
            recommended = "discard"
            if not source_exists:
                explanation = (
                    f"Original source file is no longer accessible and only "
                    f"{confirmed_chunks}/{total_chunks} chunk(s) were confirmed before interruption. "
                    "Discard this incomplete session or restore the source file."
                )
            else:
                explanation = (
                    "No configured destination is available to continue this transfer. "
                    "Check destination setup or discard this session."
                )

    return {
        "transfer_id": tid,
        "filename": filename,
        "state": state,
        "operation_kind": "download" if is_download_stage else "upload",
        "size_bytes": expected_size,
        "chunk_size_bytes": int(record.get("chunk_size_bytes") or (manifest.chunk_size_bytes if manifest else 0)),
        "total_chunks": total_chunks,
        "confirmed_chunks": valid_dl_chunks if is_download_stage else confirmed_chunks,
        "remaining_chunks": remaining_chunks,
        "uncertain_chunks": uncertain_chunks,
        "corrupt_local_chunks": corrupt_dl_chunks,
        "incomplete_tmp_files": len(tmp_files),
        "manifest_valid": manifest_valid,
        "manifest_error": manifest_error,
        "source_exists": source_exists,
        "source_size_matches": source_size_matches,
        "destinations": destinations,
        "recovery_status": status,
        "recovery_label": label,
        "recovery_tone": tone,
        "can_resume": can_resume,
        "can_retry": can_retry,
        "can_discard": can_discard,
        "recommended_action": recommended,
        "explanation": redact_secrets(explanation),
        "last_error": redact_secrets(str(record.get("error") or "")),
        "updated_at": record.get("updated_at"),
    }
