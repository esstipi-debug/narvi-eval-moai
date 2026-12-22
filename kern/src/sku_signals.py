"""Epistemic operational signals derived from append-only event logs.

Quality, shrinkage, record accuracy, and theft are NEVER mutable boolean/float
properties stored on a SKU object. They are pure, window-scoped functions over
append-only operational facts (``cycle_counts``, ``inventory_adjustments``,
``quality_inspections``, ``loss_incidents``) that explicitly distinguish:

- ``observed_direct``: directly attested events (dock inspections, confirmed theft)
- ``inferred_from_variance``: net unexplained discrepancy from physical counts
- ``declared_master``: owner-governed static master-data attributes
- ``not_measured``: absent log or zero denominator (value MUST be ``None``)
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal

import pandas as pd

from src.reconciliation import book_bias_pct, inventory_record_accuracy, reconcile
from src.state.store import StateStore
from src.state.system_state import history as state_history

EPISTEMIC_CLASSES: frozenset[str] = frozenset({
    "observed_direct",
    "inferred_from_variance",
    "declared_master",
    "not_measured",
})

#: Documented inventory reductions that explain a count discrepancy before
#: attributing the remainder to unexplained shrinkage.
EXPLAINED_OUT_REASONS: frozenset[str] = frozenset({
    "DAMAGE",
    "EXPIRY",
    "ADMIN_ERROR",
    "CONFIRMED_THEFT",
})

THEFT_CAUSES: frozenset[str] = frozenset({"CONFIRMED_THEFT", "THEFT"})


@dataclass(frozen=True)
class MeasuredSignal:
    """One window-scoped operational signal with explicit denominator and lineage."""

    name: str
    value: float | None
    epistemic_class: str
    window_days: int
    as_of: str
    numerator: float | None
    denominator: float | None
    sample_size: int
    source_cycles: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.epistemic_class not in EPISTEMIC_CLASSES:
            raise ValueError(
                f"epistemic_class must be one of {sorted(EPISTEMIC_CLASSES)}, "
                f"got {self.epistemic_class!r}"
            )
        if self.window_days <= 0:
            raise ValueError(f"window_days must be > 0, got {self.window_days!r}")
        if self.sample_size < 0:
            raise ValueError(f"sample_size must be >= 0, got {self.sample_size!r}")
        if self.epistemic_class == "not_measured":
            if self.value is not None:
                raise ValueError(
                    f"signal {self.name!r} with epistemic_class='not_measured' must have value=None, "
                    f"got {self.value!r}"
                )
        else:
            if self.value is None or not math.isfinite(self.value):
                raise ValueError(
                    f"measured signal {self.name!r} ({self.epistemic_class}) requires a finite float value, "
                    f"got {self.value!r}"
                )


def not_measured_signal(
    name: str,
    *,
    window_days: int,
    as_of: str,
    numerator: float | None = None,
    denominator: float | None = None,
    sample_size: int = 0,
    source_cycles: tuple[str, ...] = (),
) -> MeasuredSignal:
    """Construct an explicit ``not_measured`` signal (never a silent zero)."""
    return MeasuredSignal(
        name=name,
        value=None,
        epistemic_class="not_measured",
        window_days=window_days,
        as_of=as_of,
        numerator=numerator,
        denominator=denominator,
        sample_size=sample_size,
        source_cycles=tuple(source_cycles),
    )


def _in_window(
    df: pd.DataFrame | None,
    ts_col: str,
    as_of: str,
    window_days: int,
    *,
    location_id: str | None = None,
) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    as_of_ts = pd.to_datetime(as_of, utc=True)
    start_ts = as_of_ts - pd.Timedelta(days=window_days)
    ts = pd.to_datetime(df[ts_col], utc=True)
    mask = (ts > start_ts) & (ts <= as_of_ts)
    if location_id is not None:
        if "location_id" not in df.columns:
            return df.iloc[0:0]
        mask = mask & (df["location_id"].astype(str) == str(location_id))
    return df.loc[mask]


def _group_by_key(df: pd.DataFrame, key_col: str) -> dict[str, pd.DataFrame]:
    if df.empty or key_col not in df.columns:
        return {}
    valid = df[df[key_col].notna()].copy()
    if valid.empty:
        return {}
    valid["_group_key"] = valid[key_col].astype(str)
    valid = valid[valid["_group_key"] != ""]
    return {str(k): grp for k, grp in valid.groupby("_group_key", sort=False)}


def compute_ira_and_book_bias(
    cycle_counts_df: pd.DataFrame | None,
    keys: Iterable[str],
    *,
    as_of: str,
    window_days: int = 90,
    key_col: str = "nosilo_id",
    tolerance_pct: float = 0.0,
    tolerance_units: float = 0.0,
    location_id: str | None = None,
    source_cycles: tuple[str, ...] = (),
) -> dict[str, tuple[MeasuredSignal, MeasuredSignal]]:
    """Compute ``(ira_rate, book_bias_pct)`` per key over ``cycle_counts_df``."""
    windowed = _in_window(
        cycle_counts_df, "counted_at", as_of, window_days, location_id=location_id
    )
    groups = _group_by_key(windowed, key_col)
    cycles = tuple(source_cycles)
    out: dict[str, tuple[MeasuredSignal, MeasuredSignal]] = {}

    for raw_key in keys:
        k = str(raw_key)
        grp = groups.get(k)
        if grp is None or grp.empty:
            out[k] = (
                not_measured_signal("ira_rate", window_days=window_days, as_of=as_of, source_cycles=cycles),
                not_measured_signal("book_bias_pct", window_days=window_days, as_of=as_of, source_cycles=cycles),
            )
            continue

        records = [
            {
                "product_id": str(row.get("product_id", k)),
                "system_qty": float(row["system_qty"]),
                "physical_qty": float(row["physical_qty"]),
                "unit_cost": float(row["unit_cost"]) if pd.notna(row.get("unit_cost")) else 0.0,
                "counted_at": str(row.get("counted_at", "")),
                "location_id": row.get("location_id"),
                "nosilo_id": row.get("nosilo_id"),
            }
            for row in grp.to_dict("records")
        ]
        results = reconcile(records, tolerance_pct=tolerance_pct, tolerance_units=tolerance_units)
        n_counts = len(results)
        n_within = sum(1 for r in results if r.within_tolerance)
        ira_val = inventory_record_accuracy(results)
        ira_sig = (
            MeasuredSignal(
                name="ira_rate",
                value=ira_val,
                epistemic_class="inferred_from_variance",
                window_days=window_days,
                as_of=as_of,
                numerator=float(n_within),
                denominator=float(n_counts),
                sample_size=n_counts,
                source_cycles=cycles,
            )
            if ira_val is not None
            else not_measured_signal("ira_rate", window_days=window_days, as_of=as_of, source_cycles=cycles)
        )

        bias_val = book_bias_pct(results)
        if bias_val is None:
            bias_sig = not_measured_signal(
                "book_bias_pct",
                window_days=window_days,
                as_of=as_of,
                denominator=0.0,
                sample_size=n_counts,
                source_cycles=cycles,
            )
        else:
            sys_sum = float(sum(r.system_qty for r in results if r.system_qty > 0))
            var_sum = float(sum(r.variance for r in results if r.system_qty > 0))
            bias_sig = MeasuredSignal(
                name="book_bias_pct",
                value=bias_val,
                epistemic_class="inferred_from_variance",
                window_days=window_days,
                as_of=as_of,
                numerator=var_sum,
                denominator=sys_sum,
                sample_size=n_counts,
                source_cycles=cycles,
            )
        out[k] = (ira_sig, bias_sig)

    return out


def compute_unexplained_shrinkage(
    cycle_counts_df: pd.DataFrame | None,
    adjustments_df: pd.DataFrame | None,
    throughput_by_key: Mapping[str, float],
    keys: Iterable[str],
    *,
    as_of: str,
    window_days: int = 90,
    key_col: str = "nosilo_id",
    location_id: str | None = None,
    source_cycles: tuple[str, ...] = (),
) -> dict[str, MeasuredSignal]:
    """Compute unexplained shrinkage rate per key (never labeled as theft)."""
    counts_win = _in_window(
        cycle_counts_df, "counted_at", as_of, window_days, location_id=location_id
    )
    adj_win = _in_window(
        adjustments_df, "posted_at", as_of, window_days, location_id=location_id
    )
    count_groups = _group_by_key(counts_win, key_col)
    adj_groups = _group_by_key(adj_win, key_col)
    cycles = tuple(source_cycles)
    out: dict[str, MeasuredSignal] = {}

    for raw_key in keys:
        k = str(raw_key)
        counts = count_groups.get(k)
        throughput = throughput_by_key.get(k)
        if (
            counts is None
            or counts.empty
            or throughput is None
            or not math.isfinite(throughput)
            or throughput <= 0
        ):
            out[k] = not_measured_signal(
                "unexplained_shrinkage_rate",
                window_days=window_days,
                as_of=as_of,
                source_cycles=cycles,
            )
            continue

        raw_shortage = float((counts["system_qty"] - counts["physical_qty"]).sum())
        adjs = adj_groups.get(k)
        explained_out = 0.0
        if adjs is not None and not adjs.empty:
            explained_mask = (adjs["qty_delta"] < 0) & (
                adjs["reason_code"].astype(str).isin(EXPLAINED_OUT_REASONS)
            )
            explained_out = float((-adjs.loc[explained_mask, "qty_delta"]).sum())

        unexplained_units = max(0.0, raw_shortage - explained_out)
        denom = float(throughput)
        out[k] = MeasuredSignal(
            name="unexplained_shrinkage_rate",
            value=unexplained_units / denom,
            epistemic_class="inferred_from_variance",
            window_days=window_days,
            as_of=as_of,
            numerator=unexplained_units,
            denominator=denom,
            sample_size=len(counts),
            source_cycles=cycles,
        )

    return out


def compute_confirmed_theft(
    loss_incidents_df: pd.DataFrame | None,
    adjustments_df: pd.DataFrame | None,
    throughput_by_key: Mapping[str, float],
    keys: Iterable[str],
    *,
    as_of: str,
    window_days: int = 90,
    key_col: str = "nosilo_id",
    location_id: str | None = None,
    source_cycles: tuple[str, ...] = (),
) -> dict[str, MeasuredSignal]:
    """Compute confirmed theft rate per key.

    Missing security log (``loss_incidents_df is None``) yields ``not_measured``
    unless a key explicitly carries a ``CONFIRMED_THEFT`` adjustment.
    """
    has_loss_log = loss_incidents_df is not None
    loss_win = _in_window(
        loss_incidents_df, "incident_at", as_of, window_days, location_id=location_id
    )
    if not loss_win.empty and "confirmed_cause" in loss_win.columns:
        loss_win = loss_win[
            loss_win["confirmed_cause"].astype(str).str.upper().isin(THEFT_CAUSES)
        ]

    adj_win = _in_window(
        adjustments_df, "posted_at", as_of, window_days, location_id=location_id
    )
    if not adj_win.empty and "reason_code" in adj_win.columns:
        adj_win = adj_win[
            (adj_win["reason_code"].astype(str) == "CONFIRMED_THEFT")
            & (adj_win["qty_delta"] < 0)
        ]

    loss_groups = _group_by_key(loss_win, key_col)
    adj_groups = _group_by_key(adj_win, key_col)
    cycles = tuple(source_cycles)
    out: dict[str, MeasuredSignal] = {}

    for raw_key in keys:
        k = str(raw_key)
        throughput = throughput_by_key.get(k)
        losses = loss_groups.get(k)
        theft_adjs = adj_groups.get(k)
        has_explicit_theft_adj = theft_adjs is not None and not theft_adjs.empty

        if (
            (not has_loss_log and not has_explicit_theft_adj)
            or throughput is None
            or not math.isfinite(throughput)
            or throughput <= 0
        ):
            out[k] = not_measured_signal(
                "confirmed_theft_rate",
                window_days=window_days,
                as_of=as_of,
                source_cycles=cycles,
            )
            continue

        loss_units = float(losses["qty_lost"].sum()) if losses is not None and not losses.empty else 0.0
        adj_units = float((-theft_adjs["qty_delta"]).sum()) if has_explicit_theft_adj else 0.0
        total_theft = loss_units + adj_units
        samples = (len(losses) if losses is not None else 0) + (
            len(theft_adjs) if theft_adjs is not None else 0
        )
        denom = float(throughput)
        out[k] = MeasuredSignal(
            name="confirmed_theft_rate",
            value=total_theft / denom,
            epistemic_class="observed_direct",
            window_days=window_days,
            as_of=as_of,
            numerator=total_theft,
            denominator=denom,
            sample_size=samples,
            source_cycles=cycles,
        )

    return out


def compute_quality_signals(
    inspections_df: pd.DataFrame | None,
    keys: Iterable[str],
    *,
    as_of: str,
    window_days: int = 90,
    key_col: str = "nosilo_id",
    supplier_id: str | None = None,
    location_id: str | None = None,
    source_cycles: tuple[str, ...] = (),
) -> dict[str, tuple[MeasuredSignal, MeasuredSignal]]:
    """Compute ``(observed_defect_rate, lot_rejection_rate)`` per key."""
    windowed = _in_window(
        inspections_df, "inspected_at", as_of, window_days, location_id=location_id
    )
    if supplier_id is not None and not windowed.empty:
        if "supplier_id" not in windowed.columns:
            windowed = windowed.iloc[0:0]
        else:
            windowed = windowed[windowed["supplier_id"].astype(str) == str(supplier_id)]

    groups = _group_by_key(windowed, key_col)
    cycles = tuple(source_cycles)
    out: dict[str, tuple[MeasuredSignal, MeasuredSignal]] = {}

    for raw_key in keys:
        k = str(raw_key)
        grp = groups.get(k)
        if grp is None or grp.empty:
            out[k] = (
                not_measured_signal("observed_defect_rate", window_days=window_days, as_of=as_of, source_cycles=cycles),
                not_measured_signal("lot_rejection_rate", window_days=window_days, as_of=as_of, source_cycles=cycles),
            )
            continue

        total_inspected = float(grp["inspected_qty"].sum())
        total_rejected = float(grp["rejected_qty"].sum())
        n_lots = len(grp)
        n_rejected_lots = int((grp["rejected_qty"] > 0).sum())

        if total_inspected <= 0 or not math.isfinite(total_inspected):
            defect_sig = not_measured_signal(
                "observed_defect_rate", window_days=window_days, as_of=as_of, source_cycles=cycles
            )
        else:
            defect_sig = MeasuredSignal(
                name="observed_defect_rate",
                value=total_rejected / total_inspected,
                epistemic_class="observed_direct",
                window_days=window_days,
                as_of=as_of,
                numerator=total_rejected,
                denominator=total_inspected,
                sample_size=n_lots,
                source_cycles=cycles,
            )

        lot_sig = MeasuredSignal(
            name="lot_rejection_rate",
            value=n_rejected_lots / float(n_lots),
            epistemic_class="observed_direct",
            window_days=window_days,
            as_of=as_of,
            numerator=float(n_rejected_lots),
            denominator=float(n_lots),
            sample_size=n_lots,
            source_cycles=cycles,
        )
        out[k] = (defect_sig, lot_sig)

    return out


def compute_observed_replenishment_cadence(
    order_dates: Iterable[str] | None,
    *,
    as_of: str,
    window_days: int = 365,
    source_cycles: tuple[str, ...] = (),
) -> tuple[MeasuredSignal, MeasuredSignal]:
    """Compute observed replenishment interval (days) and orders/year from PO timestamps."""
    cycles = tuple(source_cycles)
    if order_dates is None:
        return (
            not_measured_signal(
                "observed_replenishment_interval_days",
                window_days=window_days,
                as_of=as_of,
                source_cycles=cycles,
            ),
            not_measured_signal(
                "observed_orders_per_year",
                window_days=window_days,
                as_of=as_of,
                source_cycles=cycles,
            ),
        )

    as_of_ts = pd.to_datetime(as_of, utc=True)
    start_ts = as_of_ts - pd.Timedelta(days=window_days)
    parsed: list[pd.Timestamp] = []
    for raw in order_dates:
        if raw is None or (isinstance(raw, float) and math.isnan(raw)):
            continue
        ts = pd.to_datetime(str(raw), utc=True)
        if start_ts < ts <= as_of_ts:
            parsed.append(ts)

    distinct_sorted = sorted(set(parsed))
    diffs = [
        (distinct_sorted[i] - distinct_sorted[i - 1]).total_seconds() / 86400.0
        for i in range(1, len(distinct_sorted))
        if (distinct_sorted[i] - distinct_sorted[i - 1]).total_seconds() > 0.0
    ]
    if not diffs:
        return (
            not_measured_signal(
                "observed_replenishment_interval_days",
                window_days=window_days,
                as_of=as_of,
                sample_size=len(distinct_sorted),
                source_cycles=cycles,
            ),
            not_measured_signal(
                "observed_orders_per_year",
                window_days=window_days,
                as_of=as_of,
                sample_size=len(distinct_sorted),
                source_cycles=cycles,
            ),
        )

    total_days = float(sum(diffs))
    mean_gap_days = total_days / float(len(diffs))
    orders_per_year = 365.0 / mean_gap_days
    return (
        MeasuredSignal(
            name="observed_replenishment_interval_days",
            value=mean_gap_days,
            epistemic_class="observed_direct",
            window_days=window_days,
            as_of=as_of,
            numerator=total_days,
            denominator=float(len(diffs)),
            sample_size=len(distinct_sorted),
            source_cycles=cycles,
        ),
        MeasuredSignal(
            name="observed_orders_per_year",
            value=orders_per_year,
            epistemic_class="observed_direct",
            window_days=window_days,
            as_of=as_of,
            numerator=365.0,
            denominator=mean_gap_days,
            sample_size=len(distinct_sorted),
            source_cycles=cycles,
        ),
    )


def _domain_history_frame(
    store: StateStore, domain: str
) -> tuple[pd.DataFrame | None, tuple[str, ...]]:
    snaps = state_history(domain, store=store)
    if not snaps:
        return None, ()
    frames = [s.payload for s in snaps]
    cycles = tuple(s.cycle_id for s in snaps)
    return pd.concat(frames, ignore_index=True), cycles


def read_signals_from_state(
    store: StateStore,
    keys: Iterable[str],
    *,
    as_of: str,
    window_days: int = 90,
    throughput_by_key: Mapping[str, float] | None = None,
    location_id: str | None = None,
    supplier_id: str | None = None,
    key_col: str = "nosilo_id",
    tolerance_pct: float = 0.0,
    tolerance_units: float = 0.0,
) -> dict[str, dict[str, MeasuredSignal]]:
    """Compute all epistemic SKU signals directly from a client's ``StateStore``."""
    key_list = [str(k) for k in keys]
    throughput = throughput_by_key or {}

    cc_df, cc_cycles = _domain_history_frame(store, "cycle_counts")
    adj_df, adj_cycles = _domain_history_frame(store, "inventory_adjustments")
    qi_df, qi_cycles = _domain_history_frame(store, "quality_inspections")
    loss_df, loss_cycles = _domain_history_frame(store, "loss_incidents")

    ira_bias = compute_ira_and_book_bias(
        cc_df,
        key_list,
        as_of=as_of,
        window_days=window_days,
        key_col=key_col,
        tolerance_pct=tolerance_pct,
        tolerance_units=tolerance_units,
        location_id=location_id,
        source_cycles=cc_cycles,
    )
    shrink = compute_unexplained_shrinkage(
        cc_df,
        adj_df,
        throughput,
        key_list,
        as_of=as_of,
        window_days=window_days,
        key_col=key_col,
        location_id=location_id,
        source_cycles=cc_cycles + adj_cycles,
    )
    theft = compute_confirmed_theft(
        loss_df,
        adj_df,
        throughput,
        key_list,
        as_of=as_of,
        window_days=window_days,
        key_col=key_col,
        location_id=location_id,
        source_cycles=loss_cycles + adj_cycles,
    )
    quality = compute_quality_signals(
        qi_df,
        key_list,
        as_of=as_of,
        window_days=window_days,
        key_col=key_col,
        supplier_id=supplier_id,
        location_id=location_id,
        source_cycles=qi_cycles,
    )

    out: dict[str, dict[str, MeasuredSignal]] = {}
    for k in key_list:
        ira_sig, bias_sig = ira_bias[k]
        defect_sig, lot_sig = quality[k]
        out[k] = {
            "ira_rate": ira_sig,
            "book_bias_pct": bias_sig,
            "unexplained_shrinkage_rate": shrink[k],
            "confirmed_theft_rate": theft[k],
            "observed_defect_rate": defect_sig,
            "lot_rejection_rate": lot_sig,
        }
    return out


def to_trunk_phantom_bias(signed_book_bias: float | Decimal | None) -> Decimal | None:
    """Translate cycle-count ``(physical - book) / book`` bias into Trunk's ``(book - physical) / book``.

    ``src.reconciliation`` and :func:`compute_ira_and_book_bias` define ``book_bias_pct`` as
    ``(physical - system) / system`` (where ``-0.20`` means 20% phantom stock), whereas
    ``src.trunk.world_state.SkuRecord`` defines ``book_bias_pct`` as ``(book - physical) / book``
    (where ``+0.20`` means 20% phantom stock and ``L1_MASA_FISICA`` clamps negatives to zero).
    Passing a negative cycle-count bias directly into ``SkuRecord`` would silently zero out
    phantom inventory; this bridge normalizes the sign convention explicitly.
    """
    if signed_book_bias is None:
        return None
    dec = signed_book_bias if isinstance(signed_book_bias, Decimal) else Decimal(str(signed_book_bias))
    if not dec.is_finite():
        raise ValueError(f"signed_book_bias must be finite, got {signed_book_bias!r}")
    return max(Decimal("0"), -dec)


def signal_to_trunk_phantom_bias(signal: MeasuredSignal) -> Decimal | None:
    """Convert a ``book_bias_pct`` :class:`MeasuredSignal` to Trunk phantom shrink fraction."""
    if signal.epistemic_class == "not_measured" or signal.value is None:
        return None
    return to_trunk_phantom_bias(signal.value)
