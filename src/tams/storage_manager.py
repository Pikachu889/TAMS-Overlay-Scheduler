"""Safe local storage accounting and two-step cleanup manager (Phase 24).

Strictly scoped to ``work_dir`` (``tams_ui_runs/``). Guarantees:
  - ``manifest.json`` and remote references are NEVER deleted.
  - Active/in-progress transfer directories are NEVER touched.
  - Deletion requires explicit ``confirmed=True``.
  - Every candidate path is resolved and verified inside ``work_dir``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

CLEANUP_CATEGORIES: frozenset[str] = frozenset(
    {"chunks", "downloaded", "staged", "reconstructed"}
)
PROTECTED_FILENAMES: frozenset[str] = frozenset({"manifest.json"})


def _is_inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _collect_items(
    work_dir: Path,
    active_transfer_ids: set[str],
) -> list[dict[str, Any]]:
    """Return metadata for every managed file inside ``work_dir``."""
    if not work_dir.is_dir():
        return []
    root = work_dir.resolve()
    items: list[dict[str, Any]] = []

    for child in sorted(root.iterdir()):
        if not child.is_dir() or not _is_inside(child, root):
            continue

        if child.name == "staged":
            for f in sorted(child.rglob("*")):
                if f.is_file() and not f.is_symlink() and _is_inside(f, root):
                    items.append(
                        {
                            "category": "staged",
                            "transfer_id": None,
                            "rel_path": f.relative_to(root).as_posix(),
                            "abs_path": f,
                            "size_bytes": f.stat().st_size,
                            "protected": False,
                        }
                    )
            continue

        tx_id = child.name
        is_active = tx_id in active_transfer_ids

        for sub_name in ("chunks", "downloaded"):
            sub_dir = child / sub_name
            if not sub_dir.is_dir():
                continue
            for f in sorted(sub_dir.rglob("*")):
                if f.is_file() and not f.is_symlink() and _is_inside(f, root):
                    items.append(
                        {
                            "category": sub_name,
                            "transfer_id": tx_id,
                            "rel_path": f.relative_to(root).as_posix(),
                            "abs_path": f,
                            "size_bytes": f.stat().st_size,
                            "protected": is_active or (f.name in PROTECTED_FILENAMES),
                        }
                    )

        for f in sorted(child.iterdir()):
            if not f.is_file() or f.is_symlink() or not _is_inside(f, root):
                continue
            if f.name in PROTECTED_FILENAMES:
                continue
            if f.name.startswith("verified_"):
                items.append(
                    {
                        "category": "reconstructed",
                        "transfer_id": tx_id,
                        "rel_path": f.relative_to(root).as_posix(),
                        "abs_path": f,
                        "size_bytes": f.stat().st_size,
                        "protected": is_active,
                    }
                )

    return items


def scan_storage(
    work_dir: Path,
    *,
    active_transfer_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Read-only disk usage summary grouped by category."""
    active = set(active_transfer_ids or ())
    items = _collect_items(work_dir, active)
    categories: dict[str, dict[str, int]] = {
        c: {"file_count": 0, "bytes": 0, "reclaimable_bytes": 0}
        for c in sorted(CLEANUP_CATEGORIES)
    }
    total_bytes = 0
    reclaimable_bytes = 0

    for it in items:
        cat = categories[it["category"]]
        sz = int(it["size_bytes"])
        cat["file_count"] += 1
        cat["bytes"] += sz
        total_bytes += sz
        if not it["protected"]:
            cat["reclaimable_bytes"] += sz
            reclaimable_bytes += sz

    return {
        "work_dir": str(work_dir),
        "total_bytes": total_bytes,
        "reclaimable_bytes": reclaimable_bytes,
        "categories": categories,
        "protected_note": "manifest.json files, remote references, and active transfers are never deleted.",
    }


def preview_cleanup(
    work_dir: Path,
    *,
    categories: list[str],
    active_transfer_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Return exact list of eligible files and bytes to be freed (read-only)."""
    wanted = {c.strip().lower() for c in categories if c.strip().lower() in CLEANUP_CATEGORIES}
    active = set(active_transfer_ids or ())
    items = _collect_items(work_dir, active)
    eligible = [
        {"category": it["category"], "transfer_id": it["transfer_id"], "rel_path": it["rel_path"], "size_bytes": it["size_bytes"]}
        for it in items
        if it["category"] in wanted and not it["protected"]
    ]
    return {
        "categories": sorted(wanted),
        "file_count": len(eligible),
        "bytes_to_free": sum(x["size_bytes"] for x in eligible),
        "files": eligible,
        "protected_note": "manifest.json and active transfers are excluded.",
    }


def execute_cleanup(
    work_dir: Path,
    *,
    categories: list[str],
    active_transfer_ids: set[str] | None = None,
    confirmed: bool = False,
) -> dict[str, Any]:
    """Delete only previewed eligible files after explicit confirmation."""
    if not confirmed:
        raise ValueError("Explicit user confirmation (confirm=true) is required before deletion.")
    wanted = {c.strip().lower() for c in categories if c.strip().lower() in CLEANUP_CATEGORIES}
    active = set(active_transfer_ids or ())
    root = work_dir.resolve()
    items = _collect_items(work_dir, active)

    deleted_files: list[str] = []
    bytes_freed = 0
    for it in items:
        if it["category"] not in wanted or it["protected"]:
            continue
        p: Path = it["abs_path"]
        if not _is_inside(p, root) or p.name in PROTECTED_FILENAMES:
            continue
        if p.is_file():
            sz = it["size_bytes"]
            p.unlink(missing_ok=True)
            deleted_files.append(it["rel_path"])
            bytes_freed += sz

    return {
        "ok": True,
        "deleted_count": len(deleted_files),
        "bytes_freed": bytes_freed,
        "deleted_files": deleted_files,
    }
