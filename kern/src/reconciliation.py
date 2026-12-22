"""Inventory reconciliation, record accuracy (IRA) and cycle-count plan (capability M6).

System-vs-physical comparison with a tolerance band, the IRA metric, the dollar
impact of variances, and an ABC-tiered cycle-count schedule (A items counted more
often). Pure arithmetic, auditable for the QA gate. Reference: Piasecki, *Inventory
Accuracy*; APICS/ASCM CPIM ECM v8.
"""

from __future__ import annotations

from dataclasses import dataclass

# Default ABC-tiered counts per year (control-group / Piasecki style).
_DEFAULT_COUNTS = {"A": 12, "B": 4, "C": 1}


@dataclass(frozen=True)
class CountResult:
    product_id: str
    system_qty: float
    physical_qty: float
    variance: float          # physical - system
    variance_pct: float      # variance / system (0.0 when 0==0; inf when system==0 and physical!=0)
    unit_cost: float
    within_tolerance: bool
    counted_at: str | None = None
    location_id: str | None = None
    nosilo_id: str | None = None


def reconcile(records: list[dict], *, tolerance_pct: float = 0.0, tolerance_units: float = 0.0):
    """Compare system vs physical counts. ``within_tolerance`` per the wider of the
    absolute and percentage bands."""
    out: list[CountResult] = []
    for r in records:
        system = float(r["system_qty"])
        physical = float(r["physical_qty"])
        unit_cost = float(r.get("unit_cost", 0.0))
        variance = physical - system
        if system != 0:
            variance_pct = variance / system
        elif physical == 0:
            variance_pct = 0.0
        else:
            variance_pct = float("inf")
        band = max(tolerance_units, abs(system) * tolerance_pct)
        within = abs(variance) <= band
        out.append(CountResult(
            str(r["product_id"]),
            system,
            physical,
            variance,
            variance_pct,
            unit_cost,
            within,
            counted_at=r.get("counted_at"),
            location_id=r.get("location_id"),
            nosilo_id=r.get("nosilo_id"),
        ))
    return out


def inventory_record_accuracy(results: list[CountResult]) -> float | None:
    """IRA = fraction of counted records within tolerance, or ``None`` when empty."""
    if not results:
        return None
    return sum(1 for r in results if r.within_tolerance) / len(results)


def book_bias_pct(results: list[CountResult]) -> float | None:
    """Volume-weighted ``sum(physical - system) / sum(system)`` across positive book lines.

    Negative values indicate phantom inventory (system overstates physical stock).
    Returns ``None`` when no counted row had positive book quantity.
    """
    sys_sum = sum(r.system_qty for r in results if r.system_qty > 0)
    if sys_sum <= 0:
        return None
    var_sum = sum(r.variance for r in results if r.system_qty > 0)
    return var_sum / sys_sum


def total_variance_value(results: list[CountResult]) -> float:
    """Absolute dollar impact of all variances (sum |variance| * unit_cost)."""
    return sum(abs(r.variance) * r.unit_cost for r in results)


def cycle_count_plan(items: list[dict], *, counts_per_year: dict | None = None) -> list[dict]:
    """Assign a count frequency per SKU from its ABC class."""
    table = counts_per_year or _DEFAULT_COUNTS
    plan = []
    for it in items:
        abc = str(it.get("abc", "C")).upper()
        plan.append({
            "product_id": str(it["product_id"]),
            "abc": abc,
            "counts_per_year": table.get(abc, table.get("C", 1)),
        })
    return plan


_ABC_UPGRADE = {"C": "B", "B": "A", "A": "A"}


def cycle_count_plan_risk_adjusted(
    items: list[dict],
    *,
    counts_per_year: dict | None = None,
    ira_floor: float = 0.95,
    shrinkage_trigger: float = 0.01,
) -> list[dict]:
    """Assign cycle-count frequency upgraded by one tier when IRA or shrinkage fails."""
    table = counts_per_year or _DEFAULT_COUNTS
    plan = []
    for it in items:
        base_abc = str(it.get("abc", "C")).upper()
        ira = it.get("ira")
        shrink = it.get("shrinkage_rate")
        reasons: list[str] = []
        if ira is not None and ira < ira_floor:
            reasons.append("low_ira")
        if shrink is not None and shrink >= shrinkage_trigger:
            reasons.append("high_shrinkage")
        effective_abc = _ABC_UPGRADE.get(base_abc, base_abc) if reasons else base_abc
        plan.append({
            "product_id": str(it["product_id"]),
            "base_abc": base_abc,
            "effective_abc": effective_abc,
            "counts_per_year": table.get(effective_abc, table.get("C", 1)),
            "reason": ",".join(reasons) if reasons else "abc_tier",
        })
    return plan
