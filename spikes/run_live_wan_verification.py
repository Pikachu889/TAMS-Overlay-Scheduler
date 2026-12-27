"""Bounded authorized live WAN verification for TAMS relay (Items 5, 7, 8).

Strict safety limits:
  - Synthetic bytes only (64 KiB payload).
  - Automatic cleanup via /v1/chunks/delete after verification.
  - Zero credentials, webhook URLs, S3 keys, or local paths in exported JSON.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tams.adapters.relay_adapter import RelayProviderAdapter
from tams.contracts import DestinationRef
from tams.idempotency import compute_upload_operation_id
from tams.security import redact_secrets
from tams.tracing import AttemptTraceRecord, TraceStore, assert_trace_export_clean, new_attempt_id, new_trace_id

DEFAULT_RELAY_URL = "https://tams-relay.tams-relay-app.workers.dev"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


async def run_live_wan(relay_url: str, output_path: Path) -> dict[str, Any]:
    results: dict[str, Any] = {
        "schema_version": "1.0",
        "mode": "authorized_live_wan",
        "executed_at": _utc_now(),
        "relay_host": relay_url.replace("https://", "").replace("http://", "").split("/", 1)[0],
        "budget_bytes_cap": 2 * 1024 * 1024,
        "bytes_uploaded_total": 0,
        "health": None,
        "destinations": [],
        "route_checks": [],
        "r2_idempotency_check": None,
        "cleanup": [],
    }
    trace_store = TraceStore(max_entries=100)

    async with httpx.AsyncClient(timeout=20.0) as client:
        try:
            hr = await client.get(f"{relay_url}/v1/health")
            results["health"] = {"status_code": hr.status_code, "body": hr.json()}
        except Exception as exc:
            results["health"] = {"ok": False, "error": redact_secrets(f"{type(exc).__name__}: {exc}")}
            results["status"] = "BLOCKED_UNREACHABLE"
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
            return results

        try:
            dr = await client.get(f"{relay_url}/v1/destinations")
            djson = dr.json()
            dests = djson.get("destinations") or []
            results["destinations"] = [
                {"provider": d.get("provider"), "alias": d.get("alias"), "configured": d.get("configured")}
                for d in dests
            ]
        except Exception as exc:
            results["destinations_error"] = redact_secrets(f"{type(exc).__name__}: {exc}")
            dests = []

    # Test one destination per distinct provider (small 64 KiB synthetic chunk each)
    seen_providers: set[str] = set()
    chosen: list[dict[str, Any]] = []
    for d in dests:
        p = str(d.get("provider") or "").lower()
        if p and p not in seen_providers and d.get("configured", True):
            seen_providers.add(p)
            chosen.append(d)

    tx_id = f"tx-live-{uuid.uuid4().hex[:8]}"
    payload = (f"TAMS_LIVE_WAN_SYNTH_{tx_id}_".encode("utf-8") * 2500)[: 64 * 1024]
    sha = hashlib.sha256(payload).hexdigest()

    for d in chosen:
        prov = str(d["provider"]).lower()
        alias = str(d["alias"])
        dest = DestinationRef(prov, alias)
        tid = new_trace_id()
        att1 = new_attempt_id()
        op_id = compute_upload_operation_id(
            transfer_id=tx_id, chunk_id=0, replica_index=0,
            destination_key=f"{prov}:{alias}", sha256=sha, size_bytes=len(payload),
        )
        entry: dict[str, Any] = {
            "provider": prov,
            "alias": alias,
            "size_bytes": len(payload),
            "upload_ok": False,
            "download_ok": False,
            "sha256_verified": False,
            "relay_timing_available": False,
            "client_duration_ms": None,
            "relay_duration_ms": None,
            "upstream_duration_ms": None,
        }
        async with RelayProviderAdapter(prov, relay_url, timeout_s=45.0) as ra:
            up = await ra.upload(
                dest, 0, payload,
                filename=f"live_check_{prov}.bin",
                transfer_id=tx_id,
                operation_id=op_id,
                trace_id=tid,
                attempt_id=att1,
                content_sha256=sha,
            )
            if up.ok:
                results["bytes_uploaded_total"] += len(payload)
            entry["upload_ok"] = up.ok
            entry["upload_status"] = up.status_code
            entry["client_duration_ms"] = round(up.latency_ms, 2)
            entry["relay_duration_ms"] = round(up.relay_duration_ms, 2) if up.relay_duration_ms is not None else None
            entry["upstream_duration_ms"] = round(up.upstream_duration_ms, 2) if up.upstream_duration_ms is not None else None
            entry["relay_timing_available"] = up.relay_duration_ms is not None or up.upstream_duration_ms is not None
            if not up.ok and up.error:
                entry["upload_error"] = redact_secrets(up.error.message)

            trace_store.record(
                AttemptTraceRecord(
                    trace_id=tid, attempt_id=att1, operation_id=op_id,
                    transfer_id=tx_id, chunk_id=0, operation="upload",
                    provider=prov, destination_alias=alias, transport_path="relay",
                    attempt_number=1, outcome=("replayed" if up.replayed else ("ok" if up.ok else "error")),
                    bytes_transferred=(len(payload) if up.ok else 0),
                    status_code=up.status_code,
                    client_duration_ms=up.latency_ms,
                    relay_duration_ms=up.relay_duration_ms,
                    upstream_duration_ms=up.upstream_duration_ms,
                    queue_wait_ms=0.0,
                )
            )

            if up.ok and up.value is not None:
                att_dl = new_attempt_id()
                dl = await ra.download(up.value, trace_id=tid, attempt_id=att_dl)
                entry["download_ok"] = dl.ok
                entry["download_status"] = dl.status_code
                entry["download_client_ms"] = round(dl.latency_ms, 2)
                if dl.ok and dl.value is not None:
                    entry["sha256_verified"] = hashlib.sha256(dl.value).hexdigest() == sha
                elif dl.error:
                    entry["download_error"] = redact_secrets(dl.error.message)

                # Test idempotent replay on R2 (durable across Worker isolate restarts via HEAD metadata)
                if prov == "r2":
                    att2 = new_attempt_id()
                    rep = await ra.upload(
                        dest, 0, payload,
                        filename=f"live_check_{prov}.bin",
                        transfer_id=tx_id,
                        operation_id=op_id,
                        trace_id=tid,
                        attempt_id=att2,
                        content_sha256=sha,
                    )
                    bad = b"CONFLICT_TEST_BYTES_" * 100
                    conf = await ra.upload(
                        dest, 0, bad,
                        filename=f"live_check_{prov}.bin",
                        transfer_id=tx_id,
                        operation_id=op_id,
                        trace_id=tid,
                        attempt_id=new_attempt_id(),
                        content_sha256=hashlib.sha256(bad).hexdigest(),
                    )
                    results["r2_idempotency_check"] = {
                        "replay_ok": rep.ok,
                        "replayed": rep.replayed,
                        "same_remote_id": bool(rep.ok and rep.value and rep.value.remote_id == up.value.remote_id),
                        "conflict_status": conf.status_code,
                        "conflict_rejected_409": conf.status_code == 409,
                    }

                # Clean up synthetic test chunk immediately
                rm = await ra.delete(up.value)
                results["cleanup"].append({"provider": prov, "alias": alias, "deleted": rm.ok, "status": rm.status_code})

        results["route_checks"].append(entry)

    exp = trace_store.export_bounded(limit=50)
    assert_trace_export_clean(exp)
    results["trace_sample"] = exp["traces"]
    results["status"] = "COMPLETED"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return results


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_RELAY_URL
    out = ROOT / "networking-eval-output" / "live_wan_verification.json"
    res = asyncio.run(run_live_wan(url, out))
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
