"""Secret-free catalog backup export, validation, and restore for TAMS Phase 56.

Exports and restores catalog metadata only (never raw file contents, local
downloaded copies, temporary cache files, or provider credentials). Uses only
the Python standard library plus existing ``tams`` modules.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from tams import APP_NAME, __version__
from tams.local_store import load_manifest
from tams.manifest import TransferManifest, utc_now_iso
from tams.security import redact_secrets, resolve_safe_child
from tams.settings import validate_settings

CATALOG_BACKUP_SCHEMA_VERSION = "1.0"
SUPPORTED_BACKUP_MAJOR = 1
MAX_BACKUP_TRANSFERS = 5000

BACKUP_SCOPE_EXPLANATION: dict[str, Any] = {
    "summary": (
        "Catalog backups store metadata and secret-free remote references so you can "
        "restore your library structure and re-download files on demand. Raw file bytes "
        "and provider credentials are never included."
    ),
    "included": [
        "Catalog file records (filenames, sizes, whole-file SHA-256 hashes, tags, favorites, and folder assignments)",
        "Collections and nested folder structure",
        "Per-transfer chunk manifests and secret-free remote references needed for on-demand download",
        "Optional UI preferences (theme, density, default scheduler, chunk size, locale, keyboard shortcuts)",
    ],
    "excluded": [
        "Raw file contents and bytes (files are retrieved on demand from remote providers using the restored manifests)",
        "Local downloaded or reconstructed files on disk",
        "Provider credentials and config.json (API keys, webhook URLs, S3 credentials)",
        "Temporary chunk and staging cache files",
    ],
}

_FORBIDDEN_KEY_MARKERS: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "webhook",
    "api_key",
    "access_key",
    "authorization",
    "private_key",
    "session_key",
)


def _assert_no_secrets_recursive(value: Any, path: str = "root") -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            kl = str(k).lower()
            for marker in _FORBIDDEN_KEY_MARKERS:
                if marker in kl:
                    raise ValueError(
                        f"Forbidden credential-like key {k!r} detected at {path}."
                    )
            _assert_no_secrets_recursive(v, f"{path}.{k}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_no_secrets_recursive(item, f"{path}[{idx}]")
    elif isinstance(value, str):
        if redact_secrets(value) != value:
            raise ValueError(
                f"Potential secret or credential URL pattern detected at {path}."
            )


def _validate_transfer_id(raw_tid: Any) -> str:
    if not isinstance(raw_tid, str):
        raise ValueError("transfer_id must be a string.")
    tid = raw_tid.strip()
    if not tid:
        raise ValueError("transfer_id must be non-empty.")
    if len(tid) > 128:
        raise ValueError("transfer_id exceeds maximum length (128).")
    if any(ch in tid for ch in ("\x00", "\r", "\n", "/", "\\")):
        raise ValueError(f"Invalid path characters in transfer_id {tid!r}.")
    if ".." in tid or tid in (".", ".."):
        raise ValueError(f"Path traversal rejected in transfer_id {tid!r}.")
    return tid


def _validate_collection_name_local(raw_name: Any) -> str:
    if not isinstance(raw_name, str):
        raise ValueError("Collection name must be a string.")
    clean = raw_name.strip()
    if not clean:
        raise ValueError("Collection name cannot be empty.")
    if len(clean) > 64:
        raise ValueError("Collection name must be 64 characters or fewer.")
    if any(ch in clean for ch in ("\x00", "\r", "\n", "/", "\\")):
        raise ValueError("Collection name cannot contain slashes or control characters.")
    return clean


def _parse_schema_version(raw_ver: Any) -> tuple[int, int]:
    if not isinstance(raw_ver, str) or not raw_ver.strip():
        raise ValueError("Missing or invalid schema_version.")
    parts = raw_ver.strip().split(".")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"Invalid schema_version format {raw_ver!r}; expected '<major>.<minor>'.")
    return int(parts[0]), int(parts[1])


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _has_parent_cycle(collections: list[dict[str, Any]]) -> bool:
    parent_map = {str(c["collection_id"]): c.get("parent_id") for c in collections}
    for cid in parent_map:
        seen: set[str] = set()
        cur: str | None = cid
        while cur is not None:
            if cur in seen:
                return True
            seen.add(cur)
            nxt = parent_map.get(cur)
            cur = str(nxt) if nxt else None
    return False


def _topo_sort_collections(collections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id = {str(c["collection_id"]): c for c in collections}
    ordered: list[dict[str, Any]] = []
    emitted: set[str] = set()

    def visit(cid: str) -> None:
        if cid in emitted or cid not in by_id:
            return
        item = by_id[cid]
        pid = item.get("parent_id")
        if pid and str(pid) in by_id:
            visit(str(pid))
        emitted.add(cid)
        ordered.append(item)

    for cid in by_id:
        visit(cid)
    return ordered


def export_catalog_backup(
    *,
    history: Any,
    settings_store: Any,
    work_dir: Path,
    include_trash: bool = False,
    include_settings: bool = True,
) -> dict[str, Any]:
    """Build a portable, secret-free JSON catalog backup dict."""
    raw_cols = history.list_collections()
    collections: list[dict[str, Any]] = [
        {
            "collection_id": str(c["collection_id"]),
            "name": str(c["name"]),
            "parent_id": str(c["parent_id"]) if c.get("parent_id") else None,
            "created_at": str(c.get("created_at") or utc_now_iso()),
            "updated_at": str(c.get("updated_at") or utc_now_iso()),
        }
        for c in raw_cols
    ]

    raw_rows = history.query(include_deleted=include_trash, limit=MAX_BACKUP_TRANSFERS)
    transfers: list[dict[str, Any]] = []
    manifests_embedded = 0
    trashed_count = 0

    work_root = work_dir.resolve()
    for row in raw_rows:
        tid = str(row["transfer_id"])
        mf_dict: dict[str, Any] | None = None
        candidates: list[Path] = []
        raw_mf_path = row.get("manifest_path")
        if raw_mf_path:
            candidates.append(Path(str(raw_mf_path)))
        candidates.append(work_root / tid / "manifest.json")

        for cand in candidates:
            try:
                if cand.is_file():
                    mf_obj = load_manifest(cand)
                    mf_dict = mf_obj.to_dict()
                    manifests_embedded += 1
                    break
            except Exception:
                continue

        del_at = row.get("deleted_at") or None
        if del_at:
            trashed_count += 1

        transfers.append(
            {
                "transfer_id": tid,
                "filename": str(row.get("filename") or ""),
                "size_bytes": int(row.get("size_bytes") or 0),
                "chunk_size_bytes": int(row.get("chunk_size_bytes") or 0),
                "chunk_count": int(row.get("chunk_count") or 0),
                "policy": str(row.get("policy") or "tams"),
                "mode": str(row.get("mode") or "mock"),
                "state": str(row.get("state") or "unknown"),
                "bytes_uploaded": int(row.get("bytes_uploaded") or 0),
                "whole_file_sha256": row.get("whole_file_sha256") or None,
                "category": str(row.get("category") or ""),
                "is_favorite": bool(row.get("is_favorite")),
                "collection_id": str(row["collection_id"]) if row.get("collection_id") else None,
                "created_at": str(row.get("created_at") or utc_now_iso()),
                "updated_at": str(row.get("updated_at") or utc_now_iso()),
                "last_retrieved_at": row.get("last_retrieved_at") or None,
                "deleted_at": del_at,
                "error": redact_secrets(str(row["error"])) if row.get("error") else None,
                "manifest": mf_dict,
            }
        )

    settings_payload: dict[str, Any] | None = None
    if include_settings and settings_store is not None:
        loaded = settings_store.load()
        settings_payload = validate_settings(loaded)

    bundle: dict[str, Any] = {
        "schema_version": CATALOG_BACKUP_SCHEMA_VERSION,
        "app_name": APP_NAME,
        "app_version": __version__,
        "exported_at": utc_now_iso(),
        "scope": BACKUP_SCOPE_EXPLANATION,
        "counts": {
            "collections": len(collections),
            "transfers": len(transfers),
            "manifests_embedded": manifests_embedded,
            "trashed_transfers": trashed_count,
        },
        "collections": collections,
        "transfers": transfers,
        "settings": settings_payload,
    }
    _assert_no_secrets_recursive(bundle)
    return bundle


def validate_catalog_backup(raw: Any) -> dict[str, Any]:
    """Validate backup structure, compatibility version, manifests, and zero secrets."""
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(raw, dict):
        return {
            "ok": False,
            "compatible": False,
            "errors": ["Backup file must be a JSON object."],
            "warnings": [],
            "scope": BACKUP_SCOPE_EXPLANATION,
        }

    try:
        _assert_no_secrets_recursive(raw)
    except ValueError as exc:
        return {
            "ok": False,
            "compatible": False,
            "errors": [str(exc)],
            "warnings": [],
            "scope": BACKUP_SCOPE_EXPLANATION,
        }

    schema_ver = raw.get("schema_version")
    major = 0
    try:
        major, _minor = _parse_schema_version(schema_ver)
        if major != SUPPORTED_BACKUP_MAJOR:
            errors.append(
                f"Incompatible backup schema_version {schema_ver!r}; "
                f"this version supports major version {SUPPORTED_BACKUP_MAJOR}.x."
            )
    except ValueError as exc:
        errors.append(str(exc))

    cols_raw = raw.get("collections", [])
    col_ids: set[str] = set()
    valid_cols: list[dict[str, Any]] = []
    if not isinstance(cols_raw, list):
        errors.append("'collections' must be a list.")
    else:
        for idx, c in enumerate(cols_raw):
            if not isinstance(c, dict):
                errors.append(f"collections[{idx}] must be an object.")
                continue
            cid = str(c.get("collection_id") or "").strip()
            if not cid or any(ch in cid for ch in ("\x00", "/", "\\")):
                errors.append(f"collections[{idx}] has invalid collection_id.")
                continue
            if cid in col_ids:
                errors.append(f"Duplicate collection_id {cid!r}.")
                continue
            try:
                _validate_collection_name_local(c.get("name"))
            except ValueError as exc:
                errors.append(f"collections[{idx}]: {exc}")
                continue
            col_ids.add(cid)
            valid_cols.append(c)
        if valid_cols and _has_parent_cycle(valid_cols):
            errors.append("Collections contain a cyclic parent reference.")

    txs_raw = raw.get("transfers", [])
    seen_tids: set[str] = set()
    manifests_present = 0
    missing_manifest_count = 0
    missing_remote_ref_transfers = 0
    trashed_count = 0
    orphaned_col_count = 0
    if not isinstance(txs_raw, list):
        errors.append("'transfers' must be a list.")
    else:
        for idx, t in enumerate(txs_raw):
            if not isinstance(t, dict):
                errors.append(f"transfers[{idx}] must be an object.")
                continue
            try:
                tid = _validate_transfer_id(t.get("transfer_id"))
            except ValueError as exc:
                errors.append(f"transfers[{idx}]: {exc}")
                continue
            if tid in seen_tids:
                errors.append(f"Duplicate transfer_id {tid!r}.")
                continue
            seen_tids.add(tid)

            fname = str(t.get("filename") or "").strip()
            if not fname:
                errors.append(f"transfers[{idx}] ({tid}) has empty filename.")
                continue
            size_val = t.get("size_bytes", 0)
            if isinstance(size_val, bool) or not isinstance(size_val, int) or size_val < 0:
                errors.append(f"transfers[{idx}] ({tid}) has invalid size_bytes.")
                continue

            if t.get("deleted_at"):
                trashed_count += 1
            cid_ref = t.get("collection_id")
            if cid_ref and str(cid_ref) not in col_ids:
                orphaned_col_count += 1

            mf_raw = t.get("manifest")
            if mf_raw is None:
                missing_manifest_count += 1
            elif not isinstance(mf_raw, dict):
                errors.append(f"transfers[{idx}] ({tid}) has non-object manifest.")
            else:
                try:
                    mf = TransferManifest.from_dict(mf_raw)
                    if mf.transfer_id != tid:
                        errors.append(
                            f"transfers[{idx}] ({tid}) manifest transfer_id mismatch ({mf.transfer_id!r})."
                        )
                    else:
                        manifests_present += 1
                        if any(not ch.remote_refs for ch in mf.chunks):
                            missing_remote_ref_transfers += 1
                except Exception as exc:
                    errors.append(
                        f"transfers[{idx}] ({tid}) invalid manifest: {redact_secrets(str(exc))}"
                    )

    has_settings = False
    settings_raw = raw.get("settings")
    if settings_raw is not None:
        if not isinstance(settings_raw, dict):
            errors.append("'settings' must be an object or null.")
        else:
            try:
                validate_settings(settings_raw)
                has_settings = True
            except ValueError as exc:
                errors.append(f"Invalid settings in backup: {redact_secrets(str(exc))}")

    if missing_manifest_count:
        warnings.append(
            f"{missing_manifest_count} transfer(s) have no embedded manifest and will be restored as incomplete."
        )
    if missing_remote_ref_transfers:
        warnings.append(
            f"{missing_remote_ref_transfers} transfer(s) have chunks without remote references and cannot be fully downloaded until repaired."
        )
    if orphaned_col_count:
        warnings.append(
            f"{orphaned_col_count} transfer(s) reference a missing collection and will be restored as Unfiled."
        )
    if raw.get("app_version") and str(raw.get("app_version")) != __version__:
        warnings.append(
            f"Backup was created with v{raw.get('app_version')}; current app is v{__version__}."
        )

    compatible = len(errors) == 0
    return {
        "ok": compatible,
        "compatible": compatible,
        "schema_version": str(schema_ver or ""),
        "app_name": str(raw.get("app_name") or ""),
        "app_version": str(raw.get("app_version") or ""),
        "exported_at": str(raw.get("exported_at") or ""),
        "scope": BACKUP_SCOPE_EXPLANATION,
        "summary": {
            "collections": len(valid_cols),
            "transfers": len(seen_tids),
            "manifests_present": manifests_present,
            "missing_manifests": missing_manifest_count,
            "missing_remote_ref_transfers": missing_remote_ref_transfers,
            "trashed_transfers": trashed_count,
            "has_settings": has_settings,
        },
        "warnings": warnings,
        "errors": errors,
    }


def restore_catalog_backup(
    raw: Any,
    *,
    history: Any,
    settings_store: Any,
    work_dir: Path,
    restore_settings: bool = False,
    conflict_policy: str = "skip",
) -> dict[str, Any]:
    """Validate and restore catalog metadata, collections, manifests, and optional settings."""
    policy = str(conflict_policy or "skip").strip().lower()
    if policy not in ("skip", "overwrite"):
        return {
            "ok": False,
            "error": f"Invalid conflict_policy {conflict_policy!r}; expected 'skip' or 'overwrite'.",
            "errors": [f"Invalid conflict_policy {conflict_policy!r}."],
            "warnings": [],
        }

    report = validate_catalog_backup(raw)
    if not report.get("compatible"):
        return {
            "ok": False,
            "error": report["errors"][0] if report["errors"] else "Backup is incompatible.",
            "errors": report["errors"],
            "warnings": report["warnings"],
            "scope": BACKUP_SCOPE_EXPLANATION,
        }

    overwrite = policy == "overwrite"
    collections_raw: list[dict[str, Any]] = list(raw.get("collections") or [])
    collections_restored = 0
    collections_skipped = 0
    for col in _topo_sort_collections(collections_raw):
        changed = history.restore_collection_record(
            collection_id=str(col["collection_id"]).strip(),
            name=str(col["name"]).strip(),
            parent_id=str(col["parent_id"]).strip() if col.get("parent_id") else None,
            created_at=str(col.get("created_at") or utc_now_iso()),
            updated_at=str(col.get("updated_at") or utc_now_iso()),
            overwrite=overwrite,
        )
        if changed:
            collections_restored += 1
        else:
            collections_skipped += 1

    known_cols = {str(c["collection_id"]) for c in history.list_collections()}
    work_root = work_dir.resolve()
    work_root.mkdir(parents=True, exist_ok=True)

    transfers_restored = 0
    transfers_skipped = 0
    manifests_written = 0
    missing_remote_refs: list[str] = []
    warnings = list(report.get("warnings") or [])

    for t in raw.get("transfers") or []:
        tid = _validate_transfer_id(t["transfer_id"])
        existing = history.get_by_id(tid)
        if existing is not None and not overwrite:
            transfers_skipped += 1
            continue

        mf_raw = t.get("manifest")
        mf_path_str: str | None = None
        mf_obj: TransferManifest | None = None
        chunk_missing_refs: list[int] = []

        if isinstance(mf_raw, dict):
            mf_obj = TransferManifest.from_dict(mf_raw)
            tx_dir = resolve_safe_child(work_root, tid)
            mf_path = tx_dir / "manifest.json"
            _write_json_atomic(mf_path, mf_obj.to_dict())
            mf_path_str = str(mf_path)
            manifests_written += 1
            chunk_missing_refs = [c.chunk_id for c in mf_obj.chunks if not c.remote_refs]

        orig_state = str(t.get("state") or "unknown").lower()
        restored_err: str | None = t.get("error") or None
        if mf_obj is None:
            honest_state = "interrupted"
            restored_err = restored_err or "Restored without embedded manifest; remote download unavailable."
            missing_remote_refs.append(tid)
        elif chunk_missing_refs:
            honest_state = "interrupted"
            restored_err = f"Missing remote references for {len(chunk_missing_refs)} chunk(s)."
            missing_remote_refs.append(tid)
        elif orig_state in ("failed", "interrupted", "paused", "cancelled"):
            honest_state = orig_state
        else:
            # Never mark restored metadata as locally verified without a verified file on disk.
            honest_state = "uploaded"

        bytes_up = (
            sum(c.size_bytes for c in mf_obj.chunks if c.remote_refs)
            if mf_obj is not None
            else int(t.get("bytes_uploaded") or 0)
        )
        col_id = str(t["collection_id"]).strip() if t.get("collection_id") else None
        if col_id and col_id not in known_cols:
            col_id = None

        rec = {
            "transfer_id": tid,
            "filename": str(t["filename"]),
            "size_bytes": int(mf_obj.size_bytes if mf_obj is not None else t.get("size_bytes") or 0),
            "chunk_size_bytes": int(
                mf_obj.chunk_size_bytes if mf_obj is not None else max(1, int(t.get("chunk_size_bytes") or 262_144))
            ),
            "chunk_count": int(mf_obj.chunk_count if mf_obj is not None else t.get("chunk_count") or 0),
            "policy": str(t.get("policy") or "tams"),
            "mode": str(t.get("mode") or "mock"),
            "state": honest_state,
            "bytes_uploaded": bytes_up,
            "bytes_downloaded": 0,
            "bytes_verified": 0,
            "whole_file_sha256": (mf_obj.whole_file_sha256 if mf_obj is not None else t.get("whole_file_sha256")) or None,
            "output_path": None,
            "manifest_path": mf_path_str,
            "error": redact_secrets(str(restored_err)) if restored_err else None,
            "category": str(t.get("category") or "").strip()[:64],
            "availability_state": "unknown",
            "last_retrieved_at": t.get("last_retrieved_at") or None,
            "is_favorite": 1 if t.get("is_favorite") else 0,
            "collection_id": col_id,
            "deleted_at": t.get("deleted_at") or None,
            "created_at": str(t.get("created_at") or utc_now_iso()),
            "updated_at": str(t.get("updated_at") or utc_now_iso()),
        }
        changed = history.restore_transfer_record(rec, overwrite=overwrite)
        if changed:
            transfers_restored += 1
        else:
            transfers_skipped += 1

    settings_restored = False
    if restore_settings and isinstance(raw.get("settings"), dict) and settings_store is not None:
        settings_store.save(raw["settings"])
        settings_restored = True

    return {
        "ok": True,
        "conflict_policy": policy,
        "collections_restored": collections_restored,
        "collections_skipped": collections_skipped,
        "transfers_restored": transfers_restored,
        "transfers_skipped": transfers_skipped,
        "manifests_written": manifests_written,
        "missing_remote_refs": missing_remote_refs,
        "settings_restored": settings_restored,
        "warnings": warnings,
        "scope": BACKUP_SCOPE_EXPLANATION,
    }
