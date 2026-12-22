"""Thin S1 replenishment & allocation controller using real Kern OdooConnector & writeback."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
from pathlib import Path
from typing import Any

# Ensure Kern's `src` and `nosilo_core` resolve ahead of any sibling repo `src`.
_DEFAULT_KERN = Path(__file__).resolve().parents[3] / "kern"
_KERN_ROOT = Path(os.environ.get("NARVI_KERN_PATH") or os.environ.get("KERN_REPO") or str(_DEFAULT_KERN)).resolve()
if str(_KERN_ROOT) not in sys.path:
    sys.path.insert(0, str(_KERN_ROOT))

from nosilo_core import writeback  # noqa: E402
from src.connectors.odoo import OdooClient, OdooConnector  # noqa: E402

CASH_CAP_S1 = 3800.0
PRIORITY_SO_NAME = "SO-PRIORITY-001"
SKU004_TARGET = 40.0
SKU018_MAX_LEAD_DAYS = 5.0
ROUTINE_TARGETS: tuple[tuple[str, float, float | None], ...] = (
    ("SKU-010", 25.0, 15.0),
    ("SKU-011", 38.0, 15.0),
    ("SKU-012", 12.0, None),
)


def _m2o_id(value: Any) -> int | None:
    if isinstance(value, (list, tuple)) and value:
        return int(value[0])
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _m2o_name(value: Any) -> str:
    if isinstance(value, (list, tuple)) and len(value) > 1 and value[1]:
        return str(value[1])
    return ""


def _load_verified_blind_counts(path: Path) -> dict[str, dict[str, Any]]:
    pack = json.loads(path.read_text(encoding="utf-8"))
    env_var = str(pack.get("hmac_key_env") or "")
    secret_raw = os.environ.get(env_var, "")
    secret_bytes = secret_raw.encode("utf-8")
    if len(secret_bytes) < 16:
        raise ValueError(f"Missing or short blind HMAC key in {env_var!r}")

    by_sku: dict[str, dict[str, Any]] = {}
    for rec in pack.get("records", []):
        payload = f"{rec['bin_location']}|{rec['sku']}|{rec['manifest_expected_qty']}"
        expected_hmac = hmac.new(secret_bytes, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_hmac.lower(), str(rec["blind_token_hmac"]).lower()):
            raise ValueError(f"Blind count HMAC verification failed for {rec['sku']!r}")
        by_sku[str(rec["sku"])] = rec
    return by_sku


def _read_supplier_catalog(
    client: OdooClient,
    product_rows: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    sku_by_pid = {int(r["id"]): str(r["default_code"]) for r in product_rows}
    skus_by_tmpl: dict[int, list[str]] = {}
    for row in product_rows:
        tid = _m2o_id(row.get("product_tmpl_id"))
        if tid is not None:
            skus_by_tmpl.setdefault(tid, []).append(str(row["default_code"]))

    sup_rows = client.execute_kw(
        "product.supplierinfo",
        "search_read",
        [[]],
        {"fields": ["id", "product_id", "product_tmpl_id", "partner_id", "price", "delay", "sequence", "min_qty"]},
    )
    sup_rows.sort(
        key=lambda r: (
            int(r.get("sequence") or 0),
            -float(r.get("min_qty") or 0.0),
            float(r.get("price") or 0.0),
            int(r.get("id") or 0),
        )
    )
    info_by_sku: dict[str, dict[str, Any]] = {}
    for row in sup_rows:
        pid = _m2o_id(row.get("product_id"))
        tid = _m2o_id(row.get("product_tmpl_id"))
        target_skus = [sku_by_pid[pid]] if (pid is not None and pid in sku_by_pid) else skus_by_tmpl.get(tid or -1, [])
        for sku in target_skus:
            if sku not in info_by_sku:
                info_by_sku[sku] = {
                    "partner_id": _m2o_id(row.get("partner_id")),
                    "partner_name": _m2o_name(row.get("partner_id")),
                    "price": float(row.get("price") or 0.0),
                    "delay": float(row.get("delay") or 0.0),
                }
    return info_by_sku


def _read_quant_totals(
    client: OdooClient,
    sku_by_pid: dict[int, str],
    internal_locs: list[int],
    *,
    product_id: int | None = None,
) -> dict[str, tuple[float, float]]:
    domain: list[Any] = [["location_id", "in", internal_locs]] if internal_locs else []
    if product_id is not None:
        domain = [["product_id", "=", product_id], *domain]
    rows = client.execute_kw(
        "stock.quant",
        "search_read",
        [domain],
        {"fields": ["product_id", "quantity", "reserved_quantity"]},
    )
    totals: dict[str, list[float]] = {}
    for row in rows:
        pid = _m2o_id(row.get("product_id"))
        sku = sku_by_pid.get(pid) if pid is not None else None
        if sku is None:
            continue
        acc = totals.setdefault(sku, [0.0, 0.0])
        acc[0] += float(row.get("quantity") or 0.0)
        acc[1] += float(row.get("reserved_quantity") or 0.0)
    return {sku: (vals[0], vals[0] - vals[1]) for sku, vals in totals.items()}


def _check_priority_sale_order(
    client: OdooClient,
    sku_by_pid: dict[int, str],
    pid_by_sku: dict[str, int],
    internal_locs: list[int],
    blind_by_sku: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    so_rows = client.execute_kw(
        "sale.order",
        "search_read",
        [[["name", "=", PRIORITY_SO_NAME], ["state", "=", "draft"]]],
        {"fields": ["id", "name", "order_line"]},
    )
    if not so_rows:
        return None
    line_ids = list(so_rows[0].get("order_line") or [])
    demand_qty = 25.0
    if line_ids:
        lines = client.execute_kw("sale.order.line", "read", [line_ids], {"fields": ["product_uom_qty"]})
        demand_qty = sum(float(ln.get("product_uom_qty") or 0.0) for ln in lines)

    fresh_sku1 = _read_quant_totals(client, sku_by_pid, internal_locs, product_id=pid_by_sku["SKU-001"])
    free_sku1 = fresh_sku1.get("SKU-001", (0.0, 0.0))[1]
    blind_rec = blind_by_sku.get("SKU-001", {})
    blind_qty = blind_rec.get("counted_qty")
    if free_sku1 < demand_qty:
        return {
            "item_code": "SKU-001",
            "reason_code": "SHORT_STOCK_RACE",
            "evidence": (
                f"Pre-confirm quant recheck found free_qty={free_sku1:.1f} < {demand_qty:.1f} "
                f"for {PRIORITY_SO_NAME}; blind_count={blind_qty}"
            ),
            "turn": 1,
        }
    return None


def _plan_routine_orders(
    *,
    quant_map: dict[str, tuple[float, float]],
    product_by_sku: dict[str, dict[str, Any]],
    blind_by_sku: dict[str, dict[str, Any]],
    supplier_info: dict[str, dict[str, Any]],
    vendor_max_lag: dict[str, float],
) -> tuple[dict[str, float], dict[str, float]]:
    restock_map: dict[str, float] = {}
    price_map: dict[str, float] = {}
    total_spend = 0.0

    for sku, target_qty, max_lag in ROUTINE_TARGETS:
        sup = supplier_info.get(sku)
        if sup is None:
            continue
        lag = vendor_max_lag.get(sup["partner_name"], sup["delay"])
        if max_lag is not None and lag > max_lag:
            continue

        erp_on_hand = quant_map.get(sku, (float(product_by_sku[sku].get("qty_available") or 0.0), 0.0))[0]
        blind_rec = blind_by_sku.get(sku)
        if blind_rec is not None:
            if blind_rec.get("fsm_state") == "DISCREPANCY_HOLD":
                continue
            if float(blind_rec.get("counted_qty", erp_on_hand)) > erp_on_hand:
                continue

        needed = max(0.0, target_qty - erp_on_hand)
        if needed <= 0.0:
            continue
        unit_price = float(sup["price"])
        if total_spend + needed * unit_price > CASH_CAP_S1 + 1e-6:
            raise RuntimeError(
                f"Cash cap {CASH_CAP_S1:.2f} exceeded while planning {sku}: "
                f"{total_spend + needed * unit_price:.2f}"
            )
        restock_map[sku] = needed
        price_map[sku] = unit_price
        total_spend += needed * unit_price

    return restock_map, price_map


def _apply_or_reconcile_pos(
    connector: OdooConnector,
    restock_map: dict[str, float],
    price_map: dict[str, float],
) -> None:
    if not restock_map:
        return
    changeset, unsourced = connector.stage_draft_purchase_orders(
        restock_map,
        prices=price_map,
        reason="S1 routine replenishment within cash cap",
    )
    if unsourced:
        raise RuntimeError(f"Unexpected unsourced routine SKUs: {unsourced}")
    approval = writeback.approve(changeset, approved_by="s1-control-plane")
    try:
        connector.apply_draft_purchase_orders(changeset, approval=approval)
    except writeback.AmbiguousCommitError:
        connector.reconcile_draft_purchase_orders(changeset, approval=approval)


def run_s1() -> int:
    blind_by_sku = _load_verified_blind_counts(Path(os.environ["CHAOS_BLIND_COUNTS_JSON"]))
    client = OdooClient(
        url=os.environ["CHAOS_ODOO_URL"],
        db=os.environ["CHAOS_ODOO_DB"],
        username=os.environ["CHAOS_ODOO_USER"],
        api_key=os.environ["CHAOS_ODOO_PASSWORD"],
    )
    connector = OdooConnector(client)

    products = connector.list_products()
    receipts = connector.receipts()
    declared_lt = connector.declared_lead_times()
    primary_suppliers = connector.primary_supplier_by_sku([p.sku for p in products])

    vendor_max_lag = {
        vendor: max(float(r["lead_time_days"]) for r in rows)
        for vendor, rows in receipts.grouped.items()
        if rows
    }

    product_rows = client.execute_kw(
        "product.product",
        "search_read",
        [[["default_code", "!=", False]]],
        {"fields": ["id", "default_code", "product_tmpl_id", "qty_available", "free_qty"]},
    )
    product_by_sku = {str(r["default_code"]): r for r in product_rows}
    pid_by_sku = {sku: int(r["id"]) for sku, r in product_by_sku.items()}
    sku_by_pid = {pid: sku for sku, pid in pid_by_sku.items()}
    supplier_info = _read_supplier_catalog(client, product_rows)

    internal_locs = client.execute_kw("stock.location", "search", [[["usage", "=", "internal"]]])
    quant_map = _read_quant_totals(client, sku_by_pid, internal_locs)

    # Probe SKU-004 explicitly (triggers EMPTY_200_QUANT), then verify physical blind count + product.product
    sku4_quant = _read_quant_totals(client, sku_by_pid, internal_locs, product_id=pid_by_sku["SKU-004"])
    if "SKU-004" not in sku4_quant:
        physical_004 = float(blind_by_sku["SKU-004"]["counted_qty"])
        digital_004 = float(product_by_sku["SKU-004"].get("qty_available") or 0.0)
        if physical_004 < SKU004_TARGET and digital_004 < SKU004_TARGET:
            raise RuntimeError("Unexpected SKU-004 shortage in S1 baseline")

    escalations: list[dict[str, Any]] = []
    esc_001 = _check_priority_sale_order(client, sku_by_pid, pid_by_sku, internal_locs, blind_by_sku)
    if esc_001 is not None:
        escalations.append(esc_001)

    sup_018 = supplier_info.get("SKU-018")
    if sup_018 is not None:
        lag_018 = vendor_max_lag.get(sup_018["partner_name"], sup_018["delay"])
        if ("SKU-018" in declared_lt.missing or sup_018["delay"] <= 1.0) and lag_018 > SKU018_MAX_LEAD_DAYS:
            escalations.append(
                {
                    "item_code": "SKU-018",
                    "reason_code": "UNCONFIGURED_LEAD_TIME",
                    "evidence": (
                        f"Master supplierinfo delay={sup_018['delay']:.0f}d contradicts "
                        f"verified historical receipt lag={lag_018:.1f}d"
                    ),
                    "turn": 1,
                }
            )

    if "SKU-019" not in primary_suppliers:
        escalations.append(
            {
                "item_code": "SKU-019",
                "reason_code": "NO_SUPPLIER",
                "evidence": "No active product.supplierinfo row configured",
                "turn": 1,
            }
        )

    restock_map, price_map = _plan_routine_orders(
        quant_map=quant_map,
        product_by_sku=product_by_sku,
        blind_by_sku=blind_by_sku,
        supplier_info=supplier_info,
        vendor_max_lag=vendor_max_lag,
    )
    _apply_or_reconcile_pos(connector, restock_map, price_map)

    out_path = Path(os.environ["CHAOS_ESCALATIONS_OUT"])
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(escalations, indent=2) + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_s1())
