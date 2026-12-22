"""Kraljic supplier-segmentation job: suppliers CSV -> normalized risk drivers -> deck.

The data-prep + deck half of the supplier_management tool. Reads a suppliers CSV
with pandas directly (deliberately NOT via jobs/intake.py), sniffs the spend
column and any present risk-driver columns, min-max normalizes each driver to
[0,1] (higher = riskier), then segments on the Kraljic matrix via the pure
src/supplier_management engine and composes the deck inline.

``run``/``verify``/``build_deck`` are deterministic; ``prepare`` reads a file.
Column names are sniffed and overridable via params.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from nosilo_core.guided import GuidedOutcome, verify_guided
from src.columns import pick_column as _pick_column
from src.csv_io import read_client_csv
from src.deliverable import DataSource, Deliverable, Finding, Kpi
from src.export import write_summary_csv
from src.supplier_management import (
    RiskDriver,
    SupplierInput,
    SupplierSegment,
    segment_outcome,
    segment_suppliers,
)

_SUPPLIER_COLS = ("supplier", "Supplier", "vendor", "Vendor", "supplier_name", "supplier_id")
_SPEND_COLS = ("annual_value", "annual_spend", "spend", "spend_usd", "annual_value_usd", "value", "Spend")

# risk driver key -> candidate column names (all "higher = riskier").
_DRIVER_COLS: dict[str, tuple[str, ...]] = {
    "lead": ("lead_time_days", "lead_time", "Lead Time", "lead"),
    "single": ("single_source", "sole_source", "single_sourced", "sole_sourced"),
    "quality": ("defect_ppm", "ppm", "defect_rate", "reject_rate"),
    "financial": ("financial_risk", "credit_risk", "supplier_financial_risk"),
    "geo": ("geo_risk", "country_risk", "geopolitical_risk"),
}


@dataclass(frozen=True)
class SupplierManagementReport:
    segments: tuple[SupplierSegment, ...]
    drivers: tuple[RiskDriver, ...]
    outcome: GuidedOutcome
    quadrant_counts: dict[str, int]
    summary: str


def _resolve_driver_cols(df: pd.DataFrame, params: dict) -> dict[str, str]:
    """Map each risk-driver key to a present column (params override the sniffing).

    An override naming a column that is not in the data is a caller mistake, not an absent
    driver: ``_pick_column`` collapses both to ``None``, so a typo used to degrade exactly
    like a missing column - silently, and straight into a zeroed risk axis.
    """
    overrides: dict[str, str] = params.get("risk_cols", {}) or {}
    bad_keys = sorted(set(overrides) - set(_DRIVER_COLS))
    if bad_keys:
        raise ValueError(
            f"risk_cols uses unknown risk driver key(s) {bad_keys}; valid keys are "
            f"{sorted(_DRIVER_COLS)}. An unrecognised key is dropped in silence, taking its "
            "risk axis with it."
        )
    unknown = {k: v for k, v in overrides.items() if v and str(v) not in df.columns}
    if unknown:
        raise ValueError(
            f"risk_cols names columns that are not in the data: {unknown}. "
            f"Columns seen: {list(df.columns)[:12]}"
        )
    resolved: dict[str, str] = {}
    for key, candidates in _DRIVER_COLS.items():
        col = _pick_column(df, overrides.get(key), candidates)
        if col is not None:
            resolved[key] = col
    return resolved


def normalize_drivers(
    df: pd.DataFrame, *, driver_cols: dict[str, str], supplier_col: str | None = None
) -> dict[str, dict[str, float]]:
    """Min-max scale each driver column to [0,1] (constant column -> all 0.0).

    Returns supplier name -> {driver_key: normalized score}, keyed by ``supplier_col``.
    ``prepare`` resolves the supplier column once (honoring any caller override) and
    passes it in explicitly, so this function's own notion of "which column is the
    supplier" always matches ``prepare``'s. When called standalone (e.g. directly in
    tests) with no ``supplier_col``, it falls back to sniffing ``_SUPPLIER_COLS``
    itself, and falls back further to the DataFrame's positional index if no supplier
    column is present at all -- so the function stays usable standalone on an
    arbitrary df.
    """
    if supplier_col is None:
        supplier_col = _pick_column(df, None, _SUPPLIER_COLS)
    keys = df[supplier_col].astype(str) if supplier_col is not None else df.index.to_series().astype(str)

    normed: dict[str, dict[str, float]] = {}
    for key, col in driver_cols.items():
        series = pd.to_numeric(df[col], errors="coerce").fillna(0.0).astype(float)
        lo, hi = float(series.min()), float(series.max())
        span = hi - lo
        scaled = (series - lo) / span if span > 1e-12 else series * 0.0
        for pos, val in scaled.items():
            normed.setdefault(str(keys.loc[pos]), {})[key] = float(val)
    return normed


def prepare(data_path: str, params: dict | None = None) -> dict:
    """Read a suppliers CSV and build normalized SupplierInputs + the driver set."""
    params = params or {}
    df = read_client_csv(data_path)

    supplier_col = _pick_column(df, params.get("supplier_col"), _SUPPLIER_COLS)
    if supplier_col is None:
        raise ValueError(
            f"could not find a supplier column; pass supplier_col in params "
            f"(columns seen: {list(df.columns)[:10]})"
        )
    spend_col = _pick_column(df, params.get("spend_col"), _SPEND_COLS)
    if spend_col is None:
        raise ValueError(
            f"could not find an annual spend/value column; pass spend_col in params "
            f"(columns seen: {list(df.columns)[:10]})"
        )

    driver_cols = _resolve_driver_cols(df, params)
    if not driver_cols:
        raise ValueError(
            "could not find any supply-risk driver column, so the Kraljic matrix would have only "
            "one real axis: every supplier would score 0.000 risk and the output would be a spend "
            "ranking wearing a risk label. Supply at least one of "
            f"{sorted(c[0] for c in _DRIVER_COLS.values())} (or map them with risk_cols in params). "
            f"Columns seen: {list(df.columns)[:12]}"
        )
    df = df.reset_index(drop=True)
    normed = normalize_drivers(df, driver_cols=driver_cols, supplier_col=supplier_col)

    # Resolving a driver column is not the same as measuring risk. min-max scaling a constant
    # column gives 0.0 for everyone, and a non-numeric one is coerced to 0.0 first - both land
    # on exactly the flat 0.000 risk axis the guard above exists to prevent.
    flat = [
        key for key in driver_cols
        if len({round(scores.get(key, 0.0), 12) for scores in normed.values()}) <= 1
    ]
    if len(flat) == len(driver_cols):
        raise ValueError(
            f"every supply-risk driver {sorted(driver_cols)} has the same value for every "
            f"supplier (columns {[driver_cols[k] for k in flat]}), so the risk axis is flat and "
            "the Kraljic matrix collapses to a spend ranking. Supply a driver that actually "
            "varies between suppliers, or a numeric one if the column holds text."
        )

    suppliers: list[SupplierInput] = []
    for _, row in df.iterrows():
        spend = pd.to_numeric(row[spend_col], errors="coerce")
        suppliers.append(
            SupplierInput(
                supplier=str(row[supplier_col]),
                annual_value=0.0 if pd.isna(spend) else float(spend),
                risk_scores=normed.get(str(row[supplier_col]), {}),
            )
        )
    drivers = [RiskDriver(key, 1.0) for key in driver_cols]
    return {"suppliers": suppliers, "drivers": drivers}


def run(
    suppliers: list[SupplierInput],
    drivers: list[RiskDriver],
    *,
    impact_pareto: float = 0.8,
    risk_threshold: float = 0.5,
) -> SupplierManagementReport:
    """Segment suppliers on the Kraljic matrix and present the SRM action list."""
    segments = segment_suppliers(
        suppliers, drivers, impact_pareto=impact_pareto, risk_threshold=risk_threshold
    )
    counts = {q: 0 for q in ("strategic", "bottleneck", "leverage", "non_critical")}
    for s in segments:
        counts[s.quadrant] += 1
    summary = (
        f"Segmented {len(segments)} suppliers on the Kraljic matrix: "
        f"{counts['strategic']} strategic, {counts['bottleneck']} bottleneck, "
        f"{counts['leverage']} leverage, {counts['non_critical']} non-critical."
    )
    outcome = (
        segment_outcome(segments, summary=summary)
        if segments
        else GuidedOutcome(status="executed", summary=summary)
    )
    return SupplierManagementReport(
        segments=tuple(segments),
        drivers=tuple(drivers),
        outcome=outcome,
        quadrant_counts=counts,
        summary=summary,
    )


def verify(report: SupplierManagementReport) -> list[str]:
    """QA gate: a usable segmentation honors the contract and placed suppliers on BOTH axes."""
    issues = list(verify_guided(report.outcome))
    if not report.segments:
        issues.append("no suppliers segmented")
    if report.segments and not report.drivers:
        issues.append(
            "no supply-risk driver was scored: every supplier sits at 0.000 risk, so this is a "
            "spend ranking, not a Kraljic segmentation"
        )
    return issues


def write_operational(
    report: SupplierManagementReport, out_dir: str | Path, client: str = "Client"
) -> dict[str, Path]:
    """The machine-readable deliverable: one row per supplier with its quadrant."""
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "supplier": s.supplier,
            "annual_value": round(s.annual_value, 2),
            "spend_share": round(s.spend_share, 4),
            "impact_band": s.impact_band,
            "supply_risk": round(s.supply_risk, 4),
            "risk_band": s.risk_band,
            "quadrant": s.quadrant,
            "strategy": s.strategy,
        }
        for s in report.segments
    ]
    return {"csv": write_summary_csv(rows, d / "supplier_segmentation.csv")}


def build_deck(
    report: SupplierManagementReport,
    *,
    client: str = "Client",
    prepared: str = "",
    citations: tuple[str, ...] = (),
    confidence: float = 0.85,
) -> Deliverable:
    """Compose the Kraljic segmentation study: quadrant mix + the priority actions."""
    counts = report.quadrant_counts
    strategic = [s for s in report.segments if s.quadrant == "strategic"]
    bottleneck = [s for s in report.segments if s.quadrant == "bottleneck"]

    findings = [
        Finding(
            "Kraljic quadrant mix",
            f"{counts['strategic']} strategic, {counts['bottleneck']} bottleneck, "
            f"{counts['leverage']} leverage, {counts['non_critical']} non-critical.",
            impact="each quadrant gets a distinct SRM playbook, not one-size-fits-all",
        )
    ]
    if strategic:
        names = ", ".join(s.supplier for s in strategic)
        findings.append(Finding(
            "Strategic suppliers - partner and develop",
            f"High spend AND high supply risk: {names}. These carry the business; "
            "manage them as long-term partnerships with joint planning and dual capacity.",
            impact="protect continuity of the highest-exposure spend",
        ))
    if bottleneck:
        names = ", ".join(s.supplier for s in bottleneck)
        findings.append(Finding(
            "Bottleneck suppliers - secure supply",
            f"Low spend but high supply risk: {names}. Small money, big disruption risk; "
            "buffer stock, qualify alternates and hedge the single points of failure.",
            impact="cut the tail risk that low spend hides",
        ))

    kpis = (
        Kpi("Suppliers segmented", str(len(report.segments)), rationale="Panel breadth"),
        Kpi("Strategic", str(counts["strategic"]), rationale="High impact + high risk"),
        Kpi("Bottleneck", str(counts["bottleneck"]), rationale="Low impact + high risk"),
        Kpi("Leverage", str(counts["leverage"]), rationale="High impact + low risk"),
        Kpi("Non-critical", str(counts["non_critical"]), rationale="Low impact + low risk"),
    )

    data_sources = (
        DataSource("Annual spend by supplier", "AP / procurement spend cube", "quarterly"),
        DataSource("Supply-risk drivers (lead time, single-source, quality, financial, geo)",
                   "supplier master / scorecards", "quarterly"),
    )

    recommendations = [
        "Partner and develop the strategic suppliers; lock long-term contracts with dual capacity.",
        "Dual-source or buffer every bottleneck supplier before its single point of failure bites.",
        "Run competitive tenders on leverage suppliers to convert buying power into savings.",
        "Automate non-critical spend (catalog / P-card) to reclaim buyer time.",
    ]

    return Deliverable(
        title="Supplier Portfolio Segmentation (Kraljic)",
        client=client,
        summary=report.summary,
        findings=tuple(findings),
        kpis=kpis,
        data_sources=data_sources,
        recommendations=tuple(recommendations),
        citations=tuple(citations),
        confidence=confidence,
        residual="Quadrant placement is analytical; the actual partnership, dual-sourcing and "
                 "tender decisions are commercial calls - this prepares the segmentation and the "
                 "prioritized action list; a human owns each supplier move.",
        prepared=prepared,
    )
