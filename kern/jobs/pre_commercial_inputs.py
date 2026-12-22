"""Intake, state store, censoring-aware elasticity, and competitor parsing for Pre-Commercial."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from jobs import forecast_cycle
from src.columns import pick_column
from src.csv_io import read_client_csv
from src.elasticity_batch import SkuElasticityFit, estimate_portfolio_elasticities
from src.price_optimizer import CompetitorPriceContext, PriceOptimizationResult, optimize_portfolio_prices
from src.pricing_intel.models import CompetitorOffer
from src.slv_gate import filter_censored_price_points
from src.state.store import StateStore
from src.state.system_state import _cycle_sort_key, snapshot

_ORDER_COLS = ("order_id", "Order ID", "OrderID", "order")
_DATE_COLS = ("order_date", "date", "Date", "order_purchase_timestamp", "fecha_venta")
_PROD_COLS = ("product_id", "sku", "SKU", "item_id", "Product", "product")
_QTY_COLS = ("quantity", "qty", "units", "Quantity", "Units")
_COST_COLS = ("unit_cost", "cogs", "cost", "costo_unitario", "Cost", "COGS")
_SALE_PRICE_COLS = ("realized_net_unit_price", "sale_price", "net_unit_price", "pvp", "precio_venta", "selling_price", "price")
_SEG_COLS = ("segment", "channel", "Customer Segment", "customer_segment", "customer_id")
_CAT_COLS = ("category", "Category", "categoria")
_RET_COLS = ("returns_units", "returns", "Returns", "return_qty")
_FREIGHT_COLS = ("outbound_freight", "freight_value", "Shipping Cost", "freight")
_OVERHEAD_COLS = ("overhead", "Overhead")
_STOCK_ON_HAND_COLS = ("on_hand", "stock", "Stock", "qty_on_hand")
_STOCK_LT_COLS = ("lead_time_days", "lead_time", "leadtime")
_STOCK_DATE_COLS = ("date", "snapshot_date", "Date")


@dataclass(frozen=True)
class SkuState:
    product_id: str
    on_hand: float
    daily_demand: float
    days_of_cover: float
    unit_cost: float
    current_price: float | None
    lead_time_days: float
    on_order: float | None
    days_since_last_sale: float | None
    shelf_life_days: float | None
    channel_gating_pct: float
    transit_lead_time_days: float
    disposal_cost_per_unit: float
    days_to_end_date: float | None
    category: str | None


def parse_dt_utc(raw: object) -> datetime:
    ts = pd.to_datetime(raw, utc=True)
    if pd.isna(ts):
        raise ValueError(f"invalid timestamp: {raw!r}")
    return ts.to_pydatetime()


def resolve_order_columns(df: pd.DataFrame, params: dict) -> dict[str, str | None]:
    cols = {
        "order_id": pick_column(df, params.get("order_id_col"), _ORDER_COLS),
        "order_date": pick_column(df, params.get("order_date_col"), _DATE_COLS),
        "product_id": pick_column(df, params.get("product_col"), _PROD_COLS),
        "quantity": pick_column(df, params.get("qty_col"), _QTY_COLS),
        "unit_cost": pick_column(df, params.get("unit_cost_col"), _COST_COLS),
        "sale_price": pick_column(df, params.get("sale_price_col"), _SALE_PRICE_COLS),
    }
    missing = [k for k, v in cols.items() if v is None]
    if missing:
        raise ValueError(f"order_lines CSV missing required columns: {missing} (seen: {list(df.columns)})")
    if cols["sale_price"] == cols["unit_cost"]:
        raise ValueError("ambiguous price/unit_cost headers: supply distinct realized_net_unit_price and unit_cost")
    cols["segment"] = pick_column(df, params.get("segment_col"), _SEG_COLS)
    cols["category"] = pick_column(df, params.get("category_col"), _CAT_COLS)
    cols["returns"] = pick_column(df, params.get("returns_col"), _RET_COLS)
    cols["freight"] = pick_column(df, params.get("freight_col"), _FREIGHT_COLS)
    cols["overhead"] = pick_column(df, params.get("overhead_col"), _OVERHEAD_COLS)
    return cols


def resolve_stock_columns(df: pd.DataFrame, params: dict) -> dict[str, str | None]:
    cols = {
        "date": pick_column(df, params.get("stock_date_col"), _STOCK_DATE_COLS),
        "product_id": pick_column(df, params.get("stock_product_col"), _PROD_COLS),
        "on_hand": pick_column(df, params.get("on_hand_col"), _STOCK_ON_HAND_COLS),
        "lead_time_days": pick_column(df, params.get("lead_time_col"), _STOCK_LT_COLS),
    }
    missing = [k for k, v in cols.items() if v is None]
    if missing:
        raise ValueError(f"daily_stock_snapshots CSV missing required columns: {missing}")
    return cols


def _read_csv_checked(path: str | Path) -> pd.DataFrame:
    try:
        return read_client_csv(path)
    except pd.errors.EmptyDataError as exc:
        raise ValueError(f"CSV file is empty (0 bytes): {path}") from exc


def load_payload(order_lines_path: str | Path, stock_path: str | Path, params: dict | None = None) -> dict[str, Any]:
    params = dict(params or {})
    orders_df = _read_csv_checked(order_lines_path).copy()
    if orders_df.empty:
        raise ValueError("order_lines CSV is empty")
    stock_df = _read_csv_checked(stock_path).copy()
    if stock_df.empty:
        raise ValueError("daily_stock_snapshots CSV is empty")
    o_cols, s_cols = resolve_order_columns(orders_df, params), resolve_stock_columns(stock_df, params)
    orders_df["_pid"] = orders_df[o_cols["product_id"]].astype(str).str.strip()
    stock_df["_pid"] = stock_df[s_cols["product_id"]].astype(str).str.strip()
    as_of_raw = params.get("as_of")
    as_of_dt = parse_dt_utc(as_of_raw) if as_of_raw is not None else parse_dt_utc(pd.to_datetime(stock_df[s_cols["date"]]).max())
    market = str(params.get("market") or "cl").strip().lower()
    cycle_id = str(params.get("cycle_id") or f"pre-commercial-{as_of_dt.date().isoformat()}")

    def _opt(key: str) -> pd.DataFrame | None:
        return _read_csv_checked(params[key]) if params.get(key) else None

    return {
        "orders_df": orders_df, "stock_df": stock_df, "o_cols": o_cols, "s_cols": s_cols,
        "own_prices_df": _opt("own_prices_path"), "competitor_offers_df": _opt("competitor_offers_path"),
        "campaign_calendar_df": _opt("campaign_calendar_path"), "presale_queries_df": _opt("presale_queries_path"),
        "as_of": as_of_dt, "market": market, "cycle_id": cycle_id, "params": params,
    }


def resolve_store(
    payload: dict[str, Any],
) -> tuple[StateStore, StateStore | None, tempfile.TemporaryDirectory | None, bool]:
    explicit = payload.get("store") or payload["params"].get("store")
    if explicit is not None:
        return explicit, explicit, None, False
    client_store = forecast_cycle.store_from_params(payload["params"])
    if client_store is not None:
        return client_store, client_store, None, True
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    return StateStore(Path(tmp.name) / "ephemeral_state"), None, tmp, True


def ingest_own_prices(own_df: pd.DataFrame | None, store: StateStore) -> None:
    if own_df is None or own_df.empty:
        return
    df = own_df.copy()
    df["_ts"] = df["observed_at"].map(parse_dt_utc)
    df["product_id"] = df["product_id"].astype(str).str.strip()
    df["price"] = pd.to_numeric(df["price"], errors="raise").astype(float)
    df["currency"] = df["currency"].astype(str).str.strip().str.upper()
    latest_id = store.latest_cycle_id("prices_own")
    keep_cols = ["product_id", "price", "currency"] + (["channel"] if "channel" in df.columns else [])
    for ts_val, grp in df.groupby("_ts", sort=True):
        ts_dt = ts_val.to_pydatetime() if hasattr(ts_val, "to_pydatetime") else ts_val
        ts_dt = ts_dt.replace(tzinfo=timezone.utc) if ts_dt.tzinfo is None else ts_dt
        cid = ts_dt.isoformat()
        if latest_id is not None and _cycle_sort_key(cid) <= _cycle_sort_key(latest_id):
            continue
        snapshot("prices_own", grp[keep_cols].reset_index(drop=True), cid, store=store, now=ts_dt)
        latest_id = cid


def build_weekly_history(
    orders_df: pd.DataFrame, stock_df: pd.DataFrame, o_cols: dict[str, str | None], s_cols: dict[str, str | None]
) -> tuple[pd.DataFrame, dict[str, dict[str, tuple[float, float]]], dict[str, str]]:
    odf, sdf = orders_df.copy(), stock_df.copy()
    odf["_week"] = pd.to_datetime(odf[o_cols["order_date"]]).dt.to_period("W-MON").astype(str)
    odf["_qty"] = pd.to_numeric(odf[o_cols["quantity"]], errors="raise").astype(float)
    odf["_price"] = pd.to_numeric(odf[o_cols["sale_price"]], errors="raise").astype(float)
    odf["_rev"] = odf["_qty"] * odf["_price"]
    sdf["_dt"] = pd.to_datetime(sdf[s_cols["date"]])
    sdf["_week"] = sdf["_dt"].dt.to_period("W-MON").astype(str)
    sdf["_inv"] = pd.to_numeric(sdf[s_cols["on_hand"]], errors="raise").astype(float)
    inv_map = sdf.sort_values("_dt").groupby(["_pid", "_week"])["_inv"].min().to_dict()
    cat_map = {}
    if o_cols["category"]:
        for pid, grp in odf.groupby("_pid"):
            vals = [str(v).strip() for v in grp[o_cols["category"]].dropna() if str(v).strip()]
            if vals:
                cat_map[str(pid)] = vals[-1]
    rows, period_map = [], {}
    for (pid, wk), grp in odf.groupby(["_pid", "_week"], sort=True):
        qty = float(grp["_qty"].sum())
        avg_p = float(grp["_rev"].sum() / qty) if qty > 0 else 0.0
        inv_end = float(inv_map.get((str(pid), str(wk)), 1.0))
        rows.append({"product_id": str(pid), "week": str(wk), "quantity": qty, "price": avg_p, "on_hand_end": inv_end})
        period_map.setdefault(str(wk), {})[str(pid)] = (qty, avg_p)
    return pd.DataFrame(rows), period_map, cat_map


def _opt_float_dict(row: dict[str, Any], key: str, default: float | None = None) -> float | None:
    val = row.get(key)
    if val is not None and pd.notna(val):
        return float(val)
    return default


def _opt_float(row: dict[str, Any], key: str, default: float) -> float:
    val = _opt_float_dict(row, key)
    return default if val is None else val


def build_sku_states(
    orders_df: pd.DataFrame, stock_df: pd.DataFrame, o_cols: dict[str, str | None],
    s_cols: dict[str, str | None], cat_map: dict[str, str], as_of: datetime,
) -> tuple[dict[str, SkuState], pd.DataFrame]:
    odf, sdf = orders_df.copy(), stock_df.copy()
    odf["_dt"] = pd.to_datetime(odf[o_cols["order_date"]])
    odf["_qty"] = pd.to_numeric(odf[o_cols["quantity"]], errors="raise").astype(float)
    odf["_cost"] = pd.to_numeric(odf[o_cols["unit_cost"]], errors="raise").astype(float)
    span_days = max(1.0, float((odf["_dt"].max() - odf["_dt"].min()).days) + 1.0) if not odf.empty else 1.0
    sdf["_dt"] = pd.to_datetime(sdf[s_cols["date"]])
    latest_rows = sdf.sort_values("_dt").groupby("_pid", as_index=False).last().copy()
    states: dict[str, SkuState] = {}
    for row in latest_rows.to_dict("records"):
        pid = str(row["_pid"])
        on_hand = float(row[s_cols["on_hand"]])
        lt = float(row[s_cols["lead_time_days"]])
        sub_o = odf[odf["_pid"] == pid]
        daily_d = (float(sub_o["_qty"].sum()) / span_days) if not sub_o.empty else 0.0
        cur_p = float(sub_o.sort_values("_dt")[o_cols["sale_price"]].iloc[-1]) if not sub_o.empty else None
        cost_val = float(sub_o["_cost"].iloc[-1]) if not sub_o.empty else _opt_float(row, "unit_cost", 0.0)
        raw_dsls = _opt_float_dict(row, "days_since_last_sale")
        dsls = raw_dsls if raw_dsls is not None else (float((as_of.date() - sub_o["_dt"].max().date()).days) if not sub_o.empty else None)
        end_raw = row.get("end_date")
        end_days = float((pd.to_datetime(end_raw).date() - as_of.date()).days) if end_raw is not None and pd.notna(end_raw) else None
        states[pid] = SkuState(
            product_id=pid, on_hand=on_hand, daily_demand=daily_d, days_of_cover=(on_hand / daily_d) if daily_d > 0 else float("inf"),
            unit_cost=cost_val, current_price=cur_p, lead_time_days=lt, on_order=_opt_float_dict(row, "on_order"),
            days_since_last_sale=dsls, shelf_life_days=_opt_float_dict(row, "shelf_life_days"),
            channel_gating_pct=_opt_float(row, "channel_gating_pct", 0.0),
            transit_lead_time_days=_opt_float(row, "transit_lead_time_days", 0.0),
            disposal_cost_per_unit=_opt_float(row, "disposal_cost_per_unit", 0.5),
            days_to_end_date=end_days, category=cat_map.get(pid),
        )
    latest_rows["product_id"] = latest_rows["_pid"]
    latest_rows["on_hand"] = pd.to_numeric(latest_rows[s_cols["on_hand"]]).astype(float)
    latest_rows["lead_time_days"] = pd.to_numeric(latest_rows[s_cols["lead_time_days"]]).astype(float)
    latest_rows["daily_demand"] = [states[p].daily_demand for p in latest_rows["_pid"]]
    latest_rows["unit_cost"] = [states[p].unit_cost for p in latest_rows["_pid"]]
    return states, latest_rows


def fit_censored_elasticities(
    weekly_df: pd.DataFrame, cat_map: dict[str, str], sku_states: dict[str, SkuState],
    min_margin_pct: float, comp_contexts: dict[str, CompetitorPriceContext],
) -> tuple[dict[str, SkuElasticityFit], dict[str, PriceOptimizationResult], dict[str, int], dict[str, tuple[list[float], list[float]]]]:
    censored_counts, clean_rows, clean_hist = {}, [], {}
    for pid, grp in weekly_df.groupby("product_id", sort=True):
        res = filter_censored_price_points(grp["price"], grp["quantity"], grp["on_hand_end"])
        censored_counts[str(pid)] = res.n_censored_excluded
        if res.prices:
            clean_hist[str(pid)] = (list(res.prices), list(res.quantities))
            cat = cat_map.get(str(pid), "_default")
            clean_rows.extend({"product_id": str(pid), "price": p, "quantity": q, "category": cat} for p, q in zip(res.prices, res.quantities))
    if not clean_rows:
        return {}, {}, censored_counts, clean_hist
    fits = estimate_portfolio_elasticities(pd.DataFrame(clean_rows), category_col="category")
    safe_fits = {
        pid: (replace(f, identified=False) if (f.identified and (f.ci_low is None or f.ci_high is None)) else f)
        for pid, f in fits.items()
    }
    landed = {pid: st.unit_cost for pid, st in sku_states.items() if st.unit_cost > 0}
    cur_prices = {pid: st.current_price for pid, st in sku_states.items() if st.current_price is not None}
    opt = optimize_portfolio_prices(safe_fits, landed_costs=landed, current_prices=cur_prices, min_margin_pct=min_margin_pct, competitor_contexts=comp_contexts)
    return fits, opt, censored_counts, clean_hist


def parse_competitor_offers(comp_df: pd.DataFrame | None) -> list[CompetitorOffer]:
    if comp_df is None or comp_df.empty:
        return []
    offers = [
        CompetitorOffer(
            observed_at=parse_dt_utc(getattr(r, "observed_at")), site=str(getattr(r, "site")).strip().lower(),
            competitor_sku_ref=str(getattr(r, "competitor_sku_ref")).strip(),
            matched_product_id=str(getattr(r, "matched_product_id")).strip() or None,
            match_confidence=float(getattr(r, "match_confidence")),
            price=Decimal(str(getattr(r, "price", getattr(r, "price_normalized")))),
            currency=str(getattr(r, "currency")).strip().upper(),
            price_normalized=Decimal(str(getattr(r, "price_normalized"))),
            shipping=Decimal(str(getattr(r, "shipping"))) if hasattr(r, "shipping") and pd.notna(getattr(r, "shipping")) else None,
            availability=str(getattr(r, "availability")).strip(), promo_flag=bool(getattr(r, "promo_flag")),
            list_price=Decimal(str(getattr(r, "list_price"))) if hasattr(r, "list_price") and pd.notna(getattr(r, "list_price")) else None,
            acquisition_tier=str(getattr(r, "acquisition_tier")).strip(), extractor=str(getattr(r, "extractor")).strip(),
            extractor_version=str(getattr(r, "extractor_version")).strip(),
            extraction_confidence=float(getattr(r, "extraction_confidence", 1.0)),
        )
        for r in comp_df.itertuples(index=False)
    ]
    return sorted(offers, key=lambda o: o.observed_at)
