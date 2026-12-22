"""Level 0 offline job for building, verifying, and writing a SKU technical dossier.

Mirrors ``jobs/integrated_plan.py``: accepts multiple optional CSV exports plus
optional ``SqliteEntityStore`` and ``StateStore`` handles, folds unambiguous
historical SKU aliases to the canonical code so recoded histories stay stitched,
and refuses silent zeros on missing files.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from jobs import intake
from jobs.inventory_optimization import SkuRecommendation
from jobs.inventory_optimization import run as run_inventory
from nosilo_core.access import DROP, Capability, Principal
from nosilo_core.entities import SqliteEntityStore, utc_now
from src.classification import SkuClassification, classify_portfolio
from src.columns import pick_column
from src.csv_io import read_client_csv
from src.entities import SKU
from src.sku_dossier import (
    HEALTH_STATUSES,
    ORTHOGONAL_AXES,
    SkuDossier,
    build_sku_dossier,
    dossier_to_dict,
    render_dossier_markdown,
)
from src.sku_signals import (
    MeasuredSignal,
    compute_confirmed_theft,
    compute_ira_and_book_bias,
    compute_quality_signals,
    compute_unexplained_shrinkage,
)
from src.sources import DataFrameDemandSource
from src.state.store import StateStore

_SKU_COLS = ("product_id", "sku", "SKU", "item", "item_id", "product", "Product")
_DATE_COLS = ("order_date", "date", "ordered_at", "po_date", "created_at", "Date")
_ON_HAND_COLS = ("on_hand", "stock", "qty_on_hand", "inventory", "stock_actual")
_ON_ORDER_COLS = ("on_order", "in_transit", "incoming", "open_po_qty")
_ROP_COLS = ("reorder_point", "rop", "punto_reorden")
_DAILY_DEMAND_COLS = ("daily_demand", "avg_daily_demand", "demanda_diaria")
_IDLE_COLS = ("days_since_last_sale", "idle_days")
_SAFE_FILE = re.compile(r"[^A-Za-z0-9._-]+")


def _periods_per_year(period: str) -> float:
    upper = period.strip().upper()
    if upper.startswith("D"):
        return 365.0
    if upper.startswith("M"):
        return 12.0
    if upper.startswith("Q"):
        return 4.0
    return 52.0


def _resolve_canonical_identity(
    sku_token: str,
    *,
    entity_store: SqliteEntityStore | None,
    as_of: str,
) -> tuple[str | None, str, set[str]]:
    if entity_store is None:
        return None, sku_token, {sku_token}

    nosilo_id: str | None = None
    if entity_store.as_of(sku_token, valid_at=as_of, known_at=as_of) is not None:
        nosilo_id = sku_token
    else:
        for key_name in ("sku_code", "gtin"):
            found = entity_store.find_by_natural_key(SKU.name, key_name, sku_token)
            if found is not None:
                nosilo_id = found
                break
        if nosilo_id is None:
            nosilo_id = entity_store.historical_aliases(SKU.name, "sku_code").get(sku_token)

    if nosilo_id is None:
        return None, sku_token, {sku_token}

    ver = entity_store.as_of(nosilo_id, valid_at=as_of, known_at=as_of)
    canonical_code = (
        str(ver.attributes.get("sku_code") or sku_token) if ver is not None else sku_token
    )
    aliases = {
        code
        for code, nid in entity_store.historical_aliases(SKU.name, "sku_code").items()
        if nid == nosilo_id
    }
    aliases.add(canonical_code)
    aliases.add(sku_token)
    return nosilo_id, canonical_code, aliases


def _fold_sku_column(
    df: pd.DataFrame, aliases: set[str], canonical_code: str, col_hint: str | None = None
) -> pd.DataFrame:
    if df.empty:
        return df
    sku_col = pick_column(df, col_hint, _SKU_COLS)
    if sku_col is None:
        return df
    out = df.copy()
    mask = out[sku_col].astype(str).str.strip().isin(aliases)
    if mask.any():
        out.loc[mask, sku_col] = canonical_code
    return out


def _filter_sku_rows(df: pd.DataFrame | None, canonical_code: str, aliases: set[str]) -> pd.DataFrame | None:
    if df is None or df.empty:
        return df
    sku_col = pick_column(df, None, _SKU_COLS)
    if sku_col is None:
        return df.iloc[0:0]
    vals = df[sku_col].astype(str).str.strip()
    matched = df[vals.isin(aliases | {canonical_code})].copy()
    if not matched.empty:
        matched["product_id"] = canonical_code
    return matched


@dataclass(frozen=True)
class DossierInputs:
    """Prepared inputs for ``jobs.sku_dossier_job.run``."""

    sku_token: str
    nosilo_id: str | None
    canonical_code: str
    aliases: frozenset[str]
    as_of: str
    period: str
    periods_per_year: float
    entity_store: SqliteEntityStore | None
    state_store: StateStore | None
    location_id: str | None
    supplier_id: str | None
    window_days: int
    demand_df: pd.DataFrame | None
    stock_snapshot: Mapping[str, float | None] | None
    counts_df: pd.DataFrame | None
    adjustments_df: pd.DataFrame | None
    inspections_df: pd.DataFrame | None
    loss_incidents_df: pd.DataFrame | None
    order_dates: tuple[str, ...] | None
    financial_inputs: Mapping[str, float] | None
    params: Mapping[str, Any]


def _extract_stock_snapshot(
    stock_df: pd.DataFrame | None,
    canonical_code: str,
    aliases: set[str],
    location_id: str | None,
) -> dict[str, float | None] | None:
    if stock_df is None or stock_df.empty:
        return None
    sub = _filter_sku_rows(stock_df, canonical_code, aliases)
    if sub is None or sub.empty:
        return None
    if location_id is not None and "location_id" in sub.columns:
        loc_sub = sub[sub["location_id"].astype(str) == str(location_id)]
        if loc_sub.empty:
            return None
        sub = loc_sub
    row = sub.iloc[-1]

    def _num(col_names: tuple[str, ...]) -> float | None:
        col = pick_column(sub, None, col_names)
        if col is None or pd.isna(row[col]):
            return None
        return float(row[col])

    snap: dict[str, float | None] = {}
    oh = _num(_ON_HAND_COLS)
    if oh is not None:
        snap["on_hand"] = oh
    oo = _num(_ON_ORDER_COLS)
    if oo is not None:
        snap["on_order"] = oo
    rop = _num(_ROP_COLS)
    if rop is not None:
        snap["reorder_point"] = rop
    dd = _num(_DAILY_DEMAND_COLS)
    if dd is not None:
        snap["daily_demand"] = dd
    idle = _num(_IDLE_COLS)
    if idle is not None:
        snap["days_since_last_sale"] = idle
    return snap or None


def _extract_order_dates(
    orders_df: pd.DataFrame | None, canonical_code: str, aliases: set[str]
) -> tuple[str, ...] | None:
    if orders_df is None:
        return None
    sub = _filter_sku_rows(orders_df, canonical_code, aliases)
    if sub is None or sub.empty:
        return ()
    date_col = pick_column(sub, None, _DATE_COLS)
    if date_col is None:
        raise ValueError(f"orders CSV has no recognizable date column (columns: {list(sub.columns)})")
    return tuple(str(v) for v in sub[date_col].dropna().tolist())


def prepare(
    sku: str,
    *,
    demand_path: str | Path | None = None,
    stock_path: str | Path | None = None,
    counts_path: str | Path | None = None,
    adjustments_path: str | Path | None = None,
    inspections_path: str | Path | None = None,
    loss_incidents_path: str | Path | None = None,
    orders_path: str | Path | None = None,
    entity_store: SqliteEntityStore | None = None,
    state_store: StateStore | None = None,
    location_id: str | None = None,
    as_of: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> DossierInputs:
    """Load optional Level 0 offline CSVs and resolve canonical SKU identity/aliases."""
    if not sku or not sku.strip():
        raise ValueError("sku must be a non-empty string")
    cfg = dict(params or {})
    effective_as_of = as_of or str(cfg.get("as_of") or utc_now())
    period = str(cfg.get("period", "W"))
    periods_per_year = float(cfg.get("periods_per_year") or _periods_per_year(period))
    window_days = int(cfg.get("window_days", 90))
    supplier_id = cfg.get("supplier_id")

    if (
        entity_store is None
        and state_store is None
        and all(
            p is None
            for p in (
                demand_path,
                stock_path,
                counts_path,
                adjustments_path,
                inspections_path,
                loss_incidents_path,
                orders_path,
            )
        )
    ):
        raise ValueError("at least one data source (entity_store, state_store, or a CSV) is required")

    nosilo_id, canonical_code, aliases = _resolve_canonical_identity(
        sku.strip(), entity_store=entity_store, as_of=effective_as_of
    )

    demand_df: pd.DataFrame | None = None
    if demand_path is not None:
        raw_demand = intake.load_table(demand_path, aliases=cfg.get("column_aliases"))
        mapping = intake.detect_columns(
            raw_demand,
            intake._overrides_for(
                cfg.get("column_overrides"), intake.CANONICAL_REQUIRED, intake.CANONICAL_OPTIONAL
            ),
            aliases=cfg.get("column_aliases"),
        )
        raw_demand = _fold_sku_column(
            raw_demand, aliases, canonical_code, col_hint=mapping.mapping.get("product_id")
        )
        default_cost = float(cfg.get("default_unit_cost", 1.0))
        default_lt = float(cfg.get("lead_time_days", 14.0))
        demand_df, _ = intake.normalize_tracked(
            raw_demand,
            mapping,
            period=period,
            default_lead_days=default_lt,
            default_unit_cost=default_cost,
        )

    stock_df = read_client_csv(stock_path) if stock_path is not None else None
    stock_snapshot = _extract_stock_snapshot(stock_df, canonical_code, aliases, location_id)

    counts_df = _filter_sku_rows(
        read_client_csv(counts_path) if counts_path is not None else None,
        canonical_code,
        aliases,
    )
    adjustments_df = _filter_sku_rows(
        read_client_csv(adjustments_path) if adjustments_path is not None else None,
        canonical_code,
        aliases,
    )
    inspections_df = _filter_sku_rows(
        read_client_csv(inspections_path) if inspections_path is not None else None,
        canonical_code,
        aliases,
    )
    loss_incidents_df = _filter_sku_rows(
        read_client_csv(loss_incidents_path) if loss_incidents_path is not None else None,
        canonical_code,
        aliases,
    )
    orders_df = read_client_csv(orders_path) if orders_path is not None else None
    order_dates = _extract_order_dates(orders_df, canonical_code, aliases)

    return DossierInputs(
        sku_token=sku.strip(),
        nosilo_id=nosilo_id,
        canonical_code=canonical_code,
        aliases=frozenset(aliases),
        as_of=effective_as_of,
        period=period,
        periods_per_year=periods_per_year,
        entity_store=entity_store,
        state_store=state_store,
        location_id=location_id,
        supplier_id=supplier_id,
        window_days=window_days,
        demand_df=demand_df,
        stock_snapshot=stock_snapshot,
        counts_df=counts_df,
        adjustments_df=adjustments_df,
        inspections_df=inspections_df,
        loss_incidents_df=loss_incidents_df,
        order_dates=order_dates,
        financial_inputs=cfg.get("financial_inputs"),
        params=cfg,
    )


def run(
    inputs: DossierInputs,
    *,
    principal: Principal | None = None,
    capability: Capability | None = None,
    purpose: str = "sku_dossier",
) -> SkuDossier:
    """Compute policy, ABC-XYZ classification, signals, and governed ``SkuDossier``."""
    demand_history: list[float] | None = None
    period_labels: list[str] | None = None
    recommendation: SkuRecommendation | None = None
    classification: SkuClassification | None = None

    code = inputs.canonical_code
    if inputs.demand_df is not None and not inputs.demand_df.empty:
        src = DataFrameDemandSource(
            inputs.demand_df,
            periods_per_year=inputs.periods_per_year,
            period_freq=inputs.period,
        )
        products = src.list_products()
        if code in products:
            arr = src.demand_series(code)
            demand_history = [float(v) for v in arr]
            sku_dates = inputs.demand_df[inputs.demand_df["product_id"] == code]["date"].sort_values()
            if not sku_dates.empty:
                start_d = sku_dates.min()
                end_d = inputs.demand_df["date"].max()
                grid_len = len(demand_history)
                period_labels = [
                    str((start_d + i * (end_d - start_d) / max(grid_len - 1, 1)).date())
                    if grid_len > 1
                    else str(start_d.date())
                    for i in range(grid_len)
                ]

            on_hand_map: dict[str, float] | None = None
            on_order_map: dict[str, float] | None = None
            if inputs.stock_snapshot and inputs.stock_snapshot.get("on_hand") is not None:
                on_hand_map = {code: float(inputs.stock_snapshot["on_hand"])}  # type: ignore[arg-type]
                if inputs.stock_snapshot.get("on_order") is not None:
                    on_order_map = {code: float(inputs.stock_snapshot["on_order"])}  # type: ignore[arg-type]

            end_dates_map = None
            if inputs.entity_store is not None and inputs.nosilo_id is not None:
                ver = inputs.entity_store.as_of(
                    inputs.nosilo_id, valid_at=inputs.as_of, known_at=inputs.as_of
                )
                if ver is not None and ver.attributes.get("end_of_life_date"):
                    end_dates_map = {code: ver.attributes["end_of_life_date"]}

            inv_report = run_inventory(
                inputs.demand_df,
                periods_per_year=inputs.periods_per_year,
                period_freq=inputs.period,
                on_hand_by_sku=on_hand_map,
                on_order_by_sku=on_order_map,
                end_dates=end_dates_map,
            )
            recommendation = next(
                (r for r in inv_report.recommendations if r.product_id == code), None
            )

            class_items = [
                {
                    "product_id": p,
                    "unit_cost": src.metadata(p).mean_unit_cost,
                    "demand": src.demand_series(p).tolist(),
                }
                for p in products
            ]
            classes = classify_portfolio(class_items)
            classification = next((c for c in classes if c.product_id == code), None)

    signals_arg: dict[str, MeasuredSignal] | None = None
    has_csv_events = any(
        df is not None
        for df in (
            inputs.counts_df,
            inputs.adjustments_df,
            inputs.inspections_df,
            inputs.loss_incidents_df,
        )
    )
    if has_csv_events:
        throughput = (
            {code: float(sum(demand_history))} if demand_history is not None else {}
        )
        ira_sig, bias_sig = compute_ira_and_book_bias(
            inputs.counts_df,
            [code],
            as_of=inputs.as_of,
            window_days=inputs.window_days,
            key_col="product_id",
            location_id=inputs.location_id,
        )[code]
        shrink_sig = compute_unexplained_shrinkage(
            inputs.counts_df,
            inputs.adjustments_df,
            throughput,
            [code],
            as_of=inputs.as_of,
            window_days=inputs.window_days,
            key_col="product_id",
            location_id=inputs.location_id,
        )[code]
        theft_sig = compute_confirmed_theft(
            inputs.loss_incidents_df,
            inputs.adjustments_df,
            throughput,
            [code],
            as_of=inputs.as_of,
            window_days=inputs.window_days,
            key_col="product_id",
            location_id=inputs.location_id,
        )[code]
        def_sig, lot_sig = compute_quality_signals(
            inputs.inspections_df,
            [code],
            as_of=inputs.as_of,
            window_days=inputs.window_days,
            key_col="product_id",
            supplier_id=inputs.supplier_id,
            location_id=inputs.location_id,
        )[code]
        signals_arg = {
            "ira_rate": ira_sig,
            "book_bias_pct": bias_sig,
            "unexplained_shrinkage_rate": shrink_sig,
            "confirmed_theft_rate": theft_sig,
            "observed_defect_rate": def_sig,
            "lot_rejection_rate": lot_sig,
        }

    return build_sku_dossier(
        inputs.sku_token,
        as_of=inputs.as_of,
        entity_store=inputs.entity_store,
        state_store=inputs.state_store,
        location_nosilo_id=inputs.location_id,
        principal=principal,
        capability=capability,
        purpose=purpose,
        demand_history=demand_history,
        period_labels=period_labels,
        periods_per_year=inputs.periods_per_year,
        recommendation=recommendation,
        classification=classification,
        stock_snapshot=inputs.stock_snapshot,
        order_dates=inputs.order_dates,
        financial_inputs=inputs.financial_inputs,
        signals=signals_arg,
        supplier_id=inputs.supplier_id,
        window_days=inputs.window_days,
    )


def verify(dossier: SkuDossier) -> list[str]:
    """QA gate: verify axes, zero dropped-field leaks, epistemic honesty, and strict JSON."""
    issues: list[str] = []
    axes = tuple(ax.axis for ax in dossier.health_axes)
    if axes != ORTHOGONAL_AXES:
        issues.append(f"health_axes must match {ORTHOGONAL_AXES}, got {axes}")
    for ax in dossier.health_axes:
        if ax.status not in HEALTH_STATUSES:
            issues.append(f"axis {ax.axis!r} has invalid status {ax.status!r}")

    dropped = {k for k, transform in dossier.withheld.items() if transform == DROP}
    for field_name in sorted(dropped):
        if field_name in dossier.master:
            issues.append(f"dropped field {field_name!r} leaked into dossier.master")
        if field_name in dossier.site_context:
            issues.append(f"dropped field {field_name!r} leaked into dossier.site_context")
        if field_name in dossier.signals:
            issues.append(f"dropped field {field_name!r} leaked into dossier.signals")
        for ax in dossier.health_axes:
            if field_name in ax.evidence:
                issues.append(f"dropped field {field_name!r} leaked into {ax.axis}.evidence")

    for sig_name, sig in dossier.signals.items():
        if sig.epistemic_class == "not_measured" and sig.value is not None:
            issues.append(f"not_measured signal {sig_name!r} carries value {sig.value!r}")

    opy = dossier.replenishment.get("orders_per_year")
    interval = dossier.replenishment.get("replenishment_interval_days")
    if opy is not None and interval is not None:
        if abs(float(opy) * float(interval) - 365.0) >= 1e-4:
            issues.append(
                f"cadence invariant violated: orders_per_year={opy} * interval={interval} != 365.0"
            )

    try:
        json.dumps(dossier_to_dict(dossier), allow_nan=False)
    except (TypeError, ValueError) as exc:
        issues.append(f"dossier_to_dict is not strict JSON-serializable: {exc}")

    return issues


def write_deliverable(dossier: SkuDossier, out_dir: str | Path) -> dict[str, Path]:
    """Write ``sku_dossier_<sku>.json`` and ``sku_dossier_<sku>.md`` under ``out_dir``."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    safe_code = _SAFE_FILE.sub("_", dossier.sku_code).strip("_") or "sku"

    json_path = out / f"sku_dossier_{safe_code}.json"
    md_path = out / f"sku_dossier_{safe_code}.md"

    json_path.write_text(
        json.dumps(dossier_to_dict(dossier), indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    md_path.write_text(render_dossier_markdown(dossier), encoding="utf-8")
    return {"json": json_path, "markdown": md_path}
