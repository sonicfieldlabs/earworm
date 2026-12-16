"""Read-only descriptions of managed reservations. Execution still claims the lease."""

from math import ceil


def reservation(snapshot, owner, model, mib=None, *, heavy=False, resident=False):
    """Project one deployment against an admission_status snapshot, without claiming it.

    A peak only raises the reservation for the matching owner and pool key. A
    loaded model may reuse its own reservation. An idle neighbour may need to
    unload. Busy describes contention at observation time, never a permanent ban.
    """
    pool = snapshot["residency"]
    budget = pool["budget_mib"]
    threshold = pool["heavy_threshold_mib"]
    limit = pool["heavy_limit"]
    peak = next((p["peak_mib"] for p in pool["observed_workers"]
                 if (p["owner"], p["model"]) == (owner, model)), None)
    required = None if mib is None else max(ceil(mib), peak or 0)
    rows = pool["models"]
    reuse = resident and any(
        (r["owner"], r["model"]) == (owner, model) and not r["unloading"]
        for r in rows
    )

    def fits(occupants):
        return (required + sum(r["reserved_mib"] for r in occupants) <= budget
                and (required > threshold) + sum(r["reserved_mib"] > threshold
                                                  for r in occupants) <= limit)

    busy = bool(heavy and snapshot["busy"])
    if required is None:
        effect = "unmanaged"
    elif reuse:
        effect = "reuse"
    elif required > budget:
        effect = "over_budget"
    elif fits(rows):
        effect = "fits"
    elif fits([r for r in rows if r["active"]]):
        effect = "eviction_required"
    else:
        effect = "wait"
        busy = True
    return dict(
        budget_mib=budget, reservation_mib=required, observed_peak_mib=peak,
        observed_peak_method="worker_report" if peak is not None else None,
        heavy_threshold_mib=threshold, heavy_limit=limit,
        residency=effect, busy=busy, heavy_lease=heavy,
    )


def capability(*, identity, resources, usage, controls, evidence, installed,
               configured, admitted, loaded, simulated=False, refusal=None):
    """One additive description across owner catalogs. Unknown facts stay null."""
    if refusal is None and resources["residency"] == "over_budget":
        refusal = ("over_budget", "This deployment exceeds the managed memory budget.")
    if refusal is None and resources["busy"]:
        refusal = ("busy", "Managed resources are in use. Retry when they are free.")
    code, detail = refusal or (None, None)
    return dict(
        identity=identity,
        state=dict(catalogued=True, installed=installed, configured=configured,
                   admitted=admitted, loaded=loaded, simulated=simulated,
                   available=refusal is None, reason_code=code, reason=detail),
        resources=resources, usage=usage, controls=controls, evidence=evidence,
    )
