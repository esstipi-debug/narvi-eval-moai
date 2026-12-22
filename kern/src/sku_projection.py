"""Dual-role SKU projection: canonical bitemporal store <-> dense SoA NumPy arrays.

Governance, provenance, access policy, and recoding history live in
``SqliteEntityStore`` (AoS). Mathematical solvers, monitors, and ``simworld``
operate strictly over contiguous columnar vectors indexed by dense ``int32``
positions (SoA) with explicit ``has_*`` boolean masks so ``ABSENT`` and a
measured ``0.0`` never collapse.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import numpy as np

from nosilo_core.entities import SqliteEntityStore
from src.entities import SKU, SKU_SITE
from src.sku_signals import MeasuredSignal

ROLE_TO_INT: dict[str, int] = {
    "UNKNOWN": 0,
    "RAW": 1,
    "WIP": 2,
    "FG": 3,
    "MRO": 4,
    "PACKAGING": 5,
    "CONSUMABLE": 6,
}
INT_TO_ROLE: dict[int, str] = {v: k for k, v in ROLE_TO_INT.items()}

_SIGNAL_KEYS: tuple[str, ...] = (
    "ira_rate",
    "book_bias_pct",
    "unexplained_shrinkage_rate",
    "confirmed_theft_rate",
    "observed_defect_rate",
)


@dataclass(frozen=True)
class SkuIndex:
    """Per-run bijection between canonical ``nosilo_id`` and dense index ``0..N-1``."""

    nosilo_ids: tuple[str, ...]
    sku_codes: tuple[str, ...]
    id_to_idx: Mapping[str, int]
    code_to_idx: Mapping[str, int]

    def resolve_idx(self, token: str) -> int | None:
        idx = self.id_to_idx.get(token)
        if idx is not None:
            return idx
        return self.code_to_idx.get(token)


@dataclass(frozen=True)
class SkuColumnarView:
    """Structure-of-Arrays (SoA) read model for solvers, monitors, and simulation."""

    index: SkuIndex
    as_of: str
    location_id: str | None

    unit_cost: np.ndarray
    has_unit_cost: np.ndarray
    list_price: np.ndarray
    has_list_price: np.ndarray
    shelf_life_days: np.ndarray
    has_shelf_life: np.ndarray
    operational_role: np.ndarray
    has_operational_role: np.ndarray

    ira_rate: np.ndarray
    has_ira: np.ndarray
    book_bias_pct: np.ndarray
    has_book_bias: np.ndarray
    unexplained_shrinkage_rate: np.ndarray
    has_shrinkage: np.ndarray
    confirmed_theft_rate: np.ndarray
    has_confirmed_theft: np.ndarray
    observed_defect_rate: np.ndarray
    has_defect_rate: np.ndarray

    signal_sample_size: Mapping[str, np.ndarray]


def _extract_positive_or_zero_float(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _fill_sku_master_rows(
    sku_versions: Sequence[object],
    *,
    nosilo_ids: list[str],
    sku_codes: list[str],
    id_to_idx: dict[str, int],
    code_to_idx: dict[str, int],
    unit_cost: np.ndarray,
    has_unit_cost: np.ndarray,
    list_price: np.ndarray,
    has_list_price: np.ndarray,
    shelf_life_days: np.ndarray,
    has_shelf_life: np.ndarray,
    signals_by_id: Mapping[str, Mapping[str, MeasuredSignal]] | None,
    signal_arrays: Mapping[str, tuple[np.ndarray, np.ndarray]],
    sample_sizes: Mapping[str, np.ndarray],
) -> None:
    for i, ver in enumerate(sku_versions):
        nid = ver.nosilo_id  # type: ignore[attr-defined]
        fields = ver.fields  # type: ignore[attr-defined]
        nosilo_ids.append(nid)
        id_to_idx[nid] = i

        code_fv = fields.get("sku_code")
        code = str(code_fv.value) if code_fv is not None and code_fv.value is not None else ""
        sku_codes.append(code)
        if code:
            code_to_idx[code] = i

        uc_fv = fields.get("unit_cost")
        if uc_fv is not None:
            uc_val = _extract_positive_or_zero_float(uc_fv.value)
            if uc_val is not None:
                unit_cost[i] = uc_val
                has_unit_cost[i] = True

        lp_fv = fields.get("list_price")
        if lp_fv is not None:
            lp_val = _extract_positive_or_zero_float(lp_fv.value)
            if lp_val is not None:
                list_price[i] = lp_val
                has_list_price[i] = True

        sl_fv = fields.get("shelf_life_days")
        if sl_fv is not None:
            sl_val = _extract_positive_or_zero_float(sl_fv.value)
            if sl_val is not None:
                shelf_life_days[i] = sl_val
                has_shelf_life[i] = True

        if signals_by_id is not None:
            _fill_sku_signal_row(i, nid, code, signals_by_id, signal_arrays, sample_sizes)


def _fill_sku_signal_row(
    idx: int,
    nid: str,
    code: str,
    signals_by_id: Mapping[str, Mapping[str, MeasuredSignal]],
    signal_arrays: Mapping[str, tuple[np.ndarray, np.ndarray]],
    sample_sizes: Mapping[str, np.ndarray],
) -> None:
    sig_map = signals_by_id.get(nid)
    if sig_map is None and code:
        sig_map = signals_by_id.get(code)
    if not sig_map:
        return
    for key, (vals, mask) in signal_arrays.items():
        _assign_signal(sig_map, key, idx, vals, mask, sample_sizes[key])


def _fill_site_roles(
    entity_store: SqliteEntityStore,
    *,
    location_nosilo_id: str,
    as_of: str,
    known_at: str,
    id_to_idx: Mapping[str, int],
    operational_role: np.ndarray,
    has_operational_role: np.ndarray,
) -> None:
    site_versions = entity_store.as_of_bulk(
        SKU_SITE.name, valid_at=as_of, known_at=known_at
    )
    for sver in site_versions:
        loc_fv = sver.fields.get("location_nosilo_id")
        sku_fv = sver.fields.get("sku_nosilo_id")
        if loc_fv is None or sku_fv is None or loc_fv.value != location_nosilo_id:
            continue
        idx = id_to_idx.get(str(sku_fv.value))
        if idx is None:
            continue
        role_fv = sver.fields.get("operational_role")
        if role_fv is not None and role_fv.value is not None:
            role_code = ROLE_TO_INT.get(str(role_fv.value).upper(), 0)
            if role_code > 0:
                operational_role[idx] = role_code
                has_operational_role[idx] = True


def project_sku_view(
    entity_store: SqliteEntityStore,
    *,
    as_of: str,
    known_at: str | None = None,
    location_nosilo_id: str | None = None,
    signals_by_id: Mapping[str, Mapping[str, MeasuredSignal]] | None = None,
) -> SkuColumnarView:
    """Project canonical SKU and optional SKU-site entities into a dense SoA view."""
    effective_known = known_at if known_at is not None else as_of
    sku_versions = entity_store.as_of_bulk(
        SKU.name, valid_at=as_of, known_at=effective_known
    )
    n = len(sku_versions)

    nosilo_ids: list[str] = []
    sku_codes: list[str] = []
    id_to_idx: dict[str, int] = {}
    code_to_idx: dict[str, int] = {}

    unit_cost = np.full(n, np.nan, dtype=np.float64)
    has_unit_cost = np.zeros(n, dtype=bool)
    list_price = np.full(n, np.nan, dtype=np.float64)
    has_list_price = np.zeros(n, dtype=bool)
    shelf_life_days = np.full(n, np.nan, dtype=np.float64)
    has_shelf_life = np.zeros(n, dtype=bool)
    operational_role = np.zeros(n, dtype=np.int8)
    has_operational_role = np.zeros(n, dtype=bool)

    ira_rate = np.full(n, np.nan, dtype=np.float64)
    has_ira = np.zeros(n, dtype=bool)
    book_bias_pct = np.full(n, np.nan, dtype=np.float64)
    has_book_bias = np.zeros(n, dtype=bool)
    shrinkage_rate = np.full(n, np.nan, dtype=np.float64)
    has_shrinkage = np.zeros(n, dtype=bool)
    theft_rate = np.full(n, np.nan, dtype=np.float64)
    has_theft = np.zeros(n, dtype=bool)
    defect_rate = np.full(n, np.nan, dtype=np.float64)
    has_defect = np.zeros(n, dtype=bool)

    signal_arrays = {
        "ira_rate": (ira_rate, has_ira),
        "book_bias_pct": (book_bias_pct, has_book_bias),
        "unexplained_shrinkage_rate": (shrinkage_rate, has_shrinkage),
        "confirmed_theft_rate": (theft_rate, has_theft),
        "observed_defect_rate": (defect_rate, has_defect),
    }
    sample_sizes: dict[str, np.ndarray] = {
        k: np.zeros(n, dtype=np.int32) for k in _SIGNAL_KEYS
    }

    _fill_sku_master_rows(
        sku_versions,
        nosilo_ids=nosilo_ids,
        sku_codes=sku_codes,
        id_to_idx=id_to_idx,
        code_to_idx=code_to_idx,
        unit_cost=unit_cost,
        has_unit_cost=has_unit_cost,
        list_price=list_price,
        has_list_price=has_list_price,
        shelf_life_days=shelf_life_days,
        has_shelf_life=has_shelf_life,
        signals_by_id=signals_by_id,
        signal_arrays=signal_arrays,
        sample_sizes=sample_sizes,
    )

    aliases = entity_store.historical_aliases(SKU.name, "sku_code")
    for alias_code, alias_nid in aliases.items():
        idx = id_to_idx.get(alias_nid)
        if idx is not None:
            code_to_idx.setdefault(alias_code, idx)

    if location_nosilo_id is not None and n > 0:
        _fill_site_roles(
            entity_store,
            location_nosilo_id=location_nosilo_id,
            as_of=as_of,
            known_at=effective_known,
            id_to_idx=id_to_idx,
            operational_role=operational_role,
            has_operational_role=has_operational_role,
        )

    index = SkuIndex(
        nosilo_ids=tuple(nosilo_ids),
        sku_codes=tuple(sku_codes),
        id_to_idx=id_to_idx,
        code_to_idx=code_to_idx,
    )
    return SkuColumnarView(
        index=index,
        as_of=as_of,
        location_id=location_nosilo_id,
        unit_cost=unit_cost,
        has_unit_cost=has_unit_cost,
        list_price=list_price,
        has_list_price=has_list_price,
        shelf_life_days=shelf_life_days,
        has_shelf_life=has_shelf_life,
        operational_role=operational_role,
        has_operational_role=has_operational_role,
        ira_rate=ira_rate,
        has_ira=has_ira,
        book_bias_pct=book_bias_pct,
        has_book_bias=has_book_bias,
        unexplained_shrinkage_rate=shrinkage_rate,
        has_shrinkage=has_shrinkage,
        confirmed_theft_rate=theft_rate,
        has_confirmed_theft=has_theft,
        observed_defect_rate=defect_rate,
        has_defect_rate=has_defect,
        signal_sample_size=sample_sizes,
    )


def _assign_signal(
    sig_map: Mapping[str, MeasuredSignal],
    key: str,
    idx: int,
    values: np.ndarray,
    mask: np.ndarray,
    samples: np.ndarray,
) -> None:
    sig = sig_map.get(key)
    if sig is None:
        return
    samples[idx] = sig.sample_size
    if sig.epistemic_class != "not_measured" and sig.value is not None:
        values[idx] = float(sig.value)
        mask[idx] = True


def effective_on_hand_from_bias(
    book_on_hand: np.ndarray,
    book_bias_pct: np.ndarray,
    has_bias: np.ndarray,
    sample_sizes: np.ndarray,
    *,
    min_samples: int = 2,
) -> np.ndarray:
    """Discount book stock when repeated physical counts show phantom inventory."""
    book = np.asarray(book_on_hand, dtype=np.float64)
    bias = np.asarray(book_bias_pct, dtype=np.float64)
    mask = np.asarray(has_bias, dtype=bool)
    samples = np.asarray(sample_sizes, dtype=np.int32)

    apply = mask & (samples >= min_samples) & np.isfinite(bias) & (bias < 0.0)
    adjusted = np.where(apply, book * (1.0 + bias), book)
    return np.maximum(0.0, adjusted)


def effective_demand_with_shrinkage(
    base_demand: np.ndarray,
    shrinkage_rate: np.ndarray,
    has_shrinkage: np.ndarray,
    sample_sizes: np.ndarray,
    *,
    min_samples: int = 2,
) -> np.ndarray:
    """Inflate effective depletion rate by measured unexplained shrinkage."""
    demand = np.asarray(base_demand, dtype=np.float64)
    shrink = np.asarray(shrinkage_rate, dtype=np.float64)
    mask = np.asarray(has_shrinkage, dtype=bool)
    samples = np.asarray(sample_sizes, dtype=np.int32)

    apply = mask & (samples >= min_samples) & np.isfinite(shrink) & (shrink > 0.0)
    return np.where(apply, demand * (1.0 + shrink), demand)


def gross_order_for_yield(
    net_qty: np.ndarray,
    defect_rate: np.ndarray,
    has_defect: np.ndarray,
    sample_sizes: np.ndarray,
    *,
    min_samples: int = 2,
    max_defect_cap: float = 0.50,
) -> tuple[np.ndarray, np.ndarray]:
    """Scale net order quantity for expected dock rejection, flagging extreme rates."""
    net = np.asarray(net_qty, dtype=np.float64)
    rate = np.asarray(defect_rate, dtype=np.float64)
    mask = np.asarray(has_defect, dtype=bool)
    samples = np.asarray(sample_sizes, dtype=np.int32)

    active = mask & (samples >= min_samples) & np.isfinite(rate) & (rate > 0.0)
    escalated = active & (rate > max_defect_cap)
    scale_ok = active & (rate <= max_defect_cap)
    denom = np.where(scale_ok, 1.0 - rate, 1.0)
    gross = np.where(scale_ok, net / denom, net)
    return gross, escalated


def project_to_legacy_stock_rows(
    view: SkuColumnarView,
    on_hand: Sequence[float] | np.ndarray,
    reorder_point: Sequence[float] | np.ndarray,
    avg_daily_demand: Sequence[float] | np.ndarray,
    on_order: Sequence[float | None] | None = None,
    *,
    adjust_phantom_inventory: bool = False,
    min_bias_samples: int = 2,
) -> list[dict]:
    """Adapt ``SkuColumnarView`` back into legacy ``src.alerting.detect_events`` dicts."""
    n = len(view.index.nosilo_ids)
    oh = np.asarray(on_hand, dtype=np.float64)
    rop = np.asarray(reorder_point, dtype=np.float64)
    add = np.asarray(avg_daily_demand, dtype=np.float64)
    if oh.shape != (n,) or rop.shape != (n,) or add.shape != (n,):
        raise ValueError(
            f"array lengths must equal view SKU count ({n}): got oh={oh.shape}, rop={rop.shape}, add={add.shape}"
        )
    if on_order is not None and len(on_order) != n:
        raise ValueError(f"on_order length ({len(on_order)}) must equal view SKU count ({n})")

    if adjust_phantom_inventory:
        oh = effective_on_hand_from_bias(
            oh,
            view.book_bias_pct,
            view.has_book_bias,
            view.signal_sample_size["book_bias_pct"],
            min_samples=min_bias_samples,
        )

    rows: list[dict] = []
    for i in range(n):
        row: dict = {
            "product_id": view.index.sku_codes[i] or view.index.nosilo_ids[i],
            "nosilo_id": view.index.nosilo_ids[i],
            "on_hand": float(oh[i]),
            "reorder_point": float(rop[i]),
            "avg_daily_demand": float(add[i]),
        }
        if on_order is not None:
            row["on_order"] = on_order[i]
        rows.append(row)
    return rows
