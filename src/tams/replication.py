"""Failure-domain-aware replication policy and manifest diversity inspection.

Explicit guarantee for ``replication_policy="provider_diverse"``:
    A file uploaded under provider-diverse replication (``R >= 2``) remains
    reconstructable with any one participating storage provider unavailable,
    provided a valid copy of every chunk remains accessible.

Separates **storage/provider failure domains** (distinct ``provider`` values)
from **access-path failure domains** (e.g., direct vs. shared relay):
  - Two aliases on the same provider (``discord:tams-test-1`` + ``discord:tams-test-2``)
    count as **1** storage domain and do NOT satisfy provider diversity.
  - Two distinct providers reached through one shared relay satisfy storage
    diversity (**2** storage domains) while still sharing **1** relay access-path
    failure domain — surfaced explicitly as ``shared_relay_risk = True``.
"""

from __future__ import annotations

from typing import Any, Literal

from tams.manifest import TransferManifest

ReplicationPolicy = Literal["default", "provider_diverse"]

VALID_REPLICATION_POLICIES: frozenset[str] = frozenset({"default", "provider_diverse"})

PROVIDER_DIVERSE_GUARANTEE = (
    "Every chunk is placed on at least R (minimum 2) distinct storage providers "
    "so the file remains reconstructable if any single participating storage "
    "provider becomes unavailable (access-path/shared-relay outages tracked separately)."
)


def normalize_replication_policy(raw: str | None) -> ReplicationPolicy:
    val = str(raw or "default").strip().lower()
    if val in ("provider_diverse", "provider-diverse", "diverse"):
        return "provider_diverse"
    return "default"


def evaluate_placement_coverage(
    eligible_destinations: list[dict[str, Any]],
    *,
    replication_factor: int = 1,
    replication_policy: str = "default",
    relay_url: str = "",
) -> dict[str, Any]:
    """Evaluate storage and access-path failure-domain coverage before upload."""
    policy = normalize_replication_policy(replication_policy)
    eff_rf = max(2, int(replication_factor or 1)) if policy == "provider_diverse" else max(1, int(replication_factor or 1))

    storage_domains: set[str] = set()
    access_domains: set[str] = set()
    relayed_count = 0
    direct_count = 0

    for item in eligible_destinations or []:
        prov = str(item.get("provider") or "").strip().lower()
        if not prov:
            continue
        storage_domains.add(prov)
        via_relay = bool(item.get("via_relay"))
        if via_relay:
            relayed_count += 1
            access_key = f"relay:{(relay_url or 'default').rstrip('/')}"
        else:
            direct_count += 1
            access_key = f"direct:{prov}"
        access_domains.add(access_key)

    n_storage = len(storage_domains)
    n_access = len(access_domains)
    required_providers = eff_rf if policy == "provider_diverse" else 1
    satisfiable = n_storage >= required_providers if eligible_destinations else False

    blocking_error: str | None = None
    if policy == "provider_diverse" and not satisfiable:
        blocking_error = (
            f"Provider-diverse replication (R={eff_rf}) requires at least {eff_rf} "
            f"distinct eligible storage providers, but only {n_storage} "
            f"({', '.join(sorted(storage_domains)) or 'none'}) available. "
            "Multiple aliases on one provider do not satisfy provider diversity."
        )

    shared_relay_risk = bool(policy == "provider_diverse" and relayed_count > 0 and n_access < 2)
    warning: str | None = None
    if shared_relay_risk:
        warning = (
            "Storage diversity is satisfied across distinct providers, but all selected "
            "routes share one relay access path — a relay outage blocks access to every replica."
        )
    elif policy == "provider_diverse" and satisfiable:
        warning = None

    return {
        "policy": policy,
        "required_replication_factor": eff_rf,
        "required_distinct_providers": required_providers,
        "storage_domains": sorted(storage_domains),
        "storage_domain_count": n_storage,
        "access_domains": sorted(access_domains),
        "access_domain_count": n_access,
        "relayed_destination_count": relayed_count,
        "direct_destination_count": direct_count,
        "shared_relay_risk": shared_relay_risk,
        "satisfiable": satisfiable,
        "guarantee": PROVIDER_DIVERSE_GUARANTEE if policy == "provider_diverse" else "Single-copy default placement (no provider-outage redundancy).",
        "blocking_error": blocking_error,
        "warning": warning,
    }


def analyze_manifest_diversity(
    manifest: TransferManifest,
    *,
    route_access_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Report actual confirmed failure-domain diversity from a saved manifest.

    Safe and read-only on legacy/single-copy manifests — counts ONLY confirmed
    ``remote_refs`` recorded on each chunk.
    """
    access_map = route_access_map or {}
    chunks = list(manifest.chunks or [])
    if not chunks:
        return {
            "chunk_count": 0,
            "min_confirmed_replicas": 0,
            "min_distinct_providers": 0,
            "providers_present": [],
            "min_distinct_access_domains": 0,
            "survives_any_single_provider_outage": False,
            "shared_relay_single_point_of_failure": False,
            "summary": "Empty file (0 chunks).",
        }

    providers_all: set[str] = set()
    access_all: set[str] = set()
    min_replicas: int | None = None
    min_providers: int | None = None
    min_access: int | None = None

    for ch in chunks:
        refs = list(ch.remote_refs or [])
        ch_provs = {str(r.provider).strip().lower() for r in refs if r.provider}
        ch_access: set[str] = set()
        for r in refs:
            rk = f"{r.provider}:{r.destination_alias}"
            ch_access.add(access_map.get(rk, f"direct:{str(r.provider).strip().lower()}"))
        providers_all.update(ch_provs)
        access_all.update(ch_access)

        r_cnt = len(refs)
        p_cnt = len(ch_provs)
        a_cnt = len(ch_access)
        min_replicas = r_cnt if min_replicas is None else min(min_replicas, r_cnt)
        min_providers = p_cnt if min_providers is None else min(min_providers, p_cnt)
        min_access = a_cnt if min_access is None else min(min_access, a_cnt)

    mr = min_replicas or 0
    mp = min_providers or 0
    ma = min_access or 0
    survives_single = mp >= 2
    shared_relay_spof = bool(survives_single and ma < 2 and any(a.startswith("relay:") for a in access_all))

    if survives_single and shared_relay_spof:
        summary = (
            f"Confirmed {mp} distinct storage providers ({', '.join(sorted(providers_all))}) — "
            "survives any single provider outage, but shares one relay access path."
        )
    elif survives_single:
        summary = (
            f"Confirmed {mp} distinct storage providers ({', '.join(sorted(providers_all))}) "
            f"across {ma} access domain(s) — survives any single provider outage."
        )
    elif mr >= 2:
        summary = (
            f"Confirmed {mr} replica(s) per chunk but only {mp} distinct provider "
            f"({', '.join(sorted(providers_all)) or 'none'}) — does NOT survive a provider outage."
        )
    elif mr == 1:
        summary = f"Single confirmed copy per chunk ({', '.join(sorted(providers_all)) or 'none'})."
    else:
        summary = "No confirmed remote replicas recorded."

    return {
        "chunk_count": len(chunks),
        "min_confirmed_replicas": mr,
        "min_distinct_providers": mp,
        "providers_present": sorted(providers_all),
        "min_distinct_access_domains": ma,
        "access_domains_present": sorted(access_all),
        "survives_any_single_provider_outage": survives_single,
        "shared_relay_single_point_of_failure": shared_relay_spof,
        "summary": summary,
    }
