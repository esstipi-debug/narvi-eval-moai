"""Level-0 Pre-Commercial Playbook CLI entry point (offline-first).

Runs the deterministic supply-chain-to-Sales playbook on Level-0 CSVs or a
self-contained offline ``--demo`` scenario exercising every commercial bucket.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jobs import pre_commercial_job as pcj  # noqa: E402
from scm_agent.pre_commercial_gate import check_client_opt_in  # noqa: E402
from src import client_profile  # noqa: E402
from src.connectors.meli_catalog import demo_meli_catalog  # noqa: E402
from src.cost_to_serve import ServiceCostRates  # noqa: E402
from src.deliverable import Branding  # noqa: E402


def _demo_order_and_stock_rows() -> tuple[list[dict], list[dict]]:
    order_rows: list[dict] = []
    stock_rows: list[dict] = []
    dates = ["2026-10-05", "2026-10-12", "2026-10-19", "2026-10-26", "2026-11-02", "2026-11-09"]
    prices_head = [18.0, 20.0, 22.0, 24.0, 19.0, 20.0]
    qtys_head = [42.0, 32.0, 25.0, 19.0, 37.0, 32.0]
    prices_exc = [50.0, 45.0, 40.0, 50.0, 42.0, 38.0]
    qtys_exc = [7.0, 9.0, 12.0, 7.0, 10.0, 13.0]

    for idx, d in enumerate(dates):
        oid_a = f"ORD-{idx}-A"
        order_rows.append({"order_id": oid_a, "order_date": d, "product_id": "SKU-OOS", "quantity": 10.0,
                           "realized_net_unit_price": 45.0, "unit_cost": 20.0, "segment": "Retail", "category": "Audio", "outbound_freight": 12.0})
        order_rows.append({"order_id": oid_a, "order_date": d, "product_id": "SKU-COMP", "quantity": 6.0,
                           "realized_net_unit_price": 25.0, "unit_cost": 10.0, "segment": "Retail", "category": "Cables", "outbound_freight": 5.0})
        order_rows.append({"order_id": f"ORD-{idx}-B", "order_date": d, "product_id": "SKU-HEAD", "quantity": qtys_head[idx],
                           "realized_net_unit_price": prices_head[idx], "unit_cost": 10.0, "segment": "Marketplace", "category": "Audio", "outbound_freight": 15.0})
        order_rows.append({"order_id": f"ORD-{idx}-C", "order_date": d, "product_id": "SKU-EXCESS", "quantity": qtys_exc[idx],
                           "realized_net_unit_price": prices_exc[idx], "unit_cost": 20.0, "segment": "B2B", "category": "Storage", "outbound_freight": 18.0})
        order_rows.append({"order_id": f"ORD-{idx}-D", "order_date": d, "product_id": "SKU-PERISH", "quantity": 14.0,
                           "realized_net_unit_price": 40.0, "unit_cost": 18.0, "segment": "Retail", "category": "Food", "outbound_freight": 8.0})
        order_rows.append({"order_id": f"ORD-{idx}-E", "order_date": d, "product_id": "SKU-LAUNCH", "quantity": 8.0,
                           "realized_net_unit_price": 60.0, "unit_cost": 25.0, "segment": "Retail", "category": "Gadgets", "outbound_freight": 10.0})

        stock_rows.extend([
            {"date": d, "product_id": "SKU-OOS", "on_hand": 220.0, "lead_time_days": 7.0},
            {"date": d, "product_id": "SKU-COMP", "on_hand": 15.0, "lead_time_days": 10.0},
            {"date": d, "product_id": "SKU-HEAD", "on_hand": 240.0, "lead_time_days": 7.0},
            {"date": d, "product_id": "SKU-EXCESS", "on_hand": 420.0, "lead_time_days": 14.0},
            {"date": d, "product_id": "SKU-PERISH", "on_hand": 120.0, "lead_time_days": 5.0, "shelf_life_days": 16.0, "disposal_cost_per_unit": 3.0},
            {"date": d, "product_id": "SKU-LAUNCH", "on_hand": 10.0, "lead_time_days": 14.0},
        ])
    return order_rows, stock_rows


def _demo_files(tmp_dir: Path) -> tuple[str, str, dict]:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    order_rows, stock_rows = _demo_order_and_stock_rows()
    orders_p, stock_p = tmp_dir / "order_lines.csv", tmp_dir / "daily_stock_snapshots.csv"
    pd.DataFrame(order_rows).to_csv(orders_p, index=False)
    pd.DataFrame(stock_rows).to_csv(stock_p, index=False)

    own_rows = [
        {"observed_at": "2026-10-20T12:00:00Z", "product_id": "SKU-EXCESS", "price": 45.0, "currency": "USD"},
        {"observed_at": "2026-10-20T12:00:00Z", "product_id": "SKU-PERISH", "price": 40.0, "currency": "USD"},
        {"observed_at": "2026-11-05T12:00:00Z", "product_id": "SKU-EXCESS", "price": 45.0, "currency": "USD"},
        {"observed_at": "2026-11-05T12:00:00Z", "product_id": "SKU-PERISH", "price": 40.0, "currency": "USD"},
    ]
    comp_rows = [
        {"observed_at": "2026-11-05T12:00:00Z", "site": "rival.example", "competitor_sku_ref": "R-OOS", "matched_product_id": "SKU-OOS",
         "match_confidence": 0.95, "price_normalized": 47.0, "currency": "USD", "availability": "InStock", "promo_flag": False, "acquisition_tier": "L1", "extractor": "demo", "extractor_version": "1"},
        {"observed_at": "2026-11-09T12:00:00Z", "site": "rival.example", "competitor_sku_ref": "R-OOS", "matched_product_id": "SKU-OOS",
         "match_confidence": 0.95, "price_normalized": 47.0, "currency": "USD", "availability": "OutOfStock", "promo_flag": False, "acquisition_tier": "L1", "extractor": "demo", "extractor_version": "1"},
        {"observed_at": "2026-11-09T12:00:00Z", "site": "rival.example", "competitor_sku_ref": "R-HEAD", "matched_product_id": "SKU-HEAD",
         "match_confidence": 0.95, "price_normalized": 35.0, "currency": "USD", "availability": "InStock", "promo_flag": False, "acquisition_tier": "L1", "extractor": "demo", "extractor_version": "1"},
        {"observed_at": "2026-11-09T12:00:00Z", "site": "rival.example", "competitor_sku_ref": "R-EXC", "matched_product_id": "SKU-EXCESS",
         "match_confidence": 0.95, "price_normalized": 18.0, "currency": "USD", "availability": "InStock", "promo_flag": False, "acquisition_tier": "L1", "extractor": "demo", "extractor_version": "1"},
    ]
    camp_rows = [{"product_id": "SKU-LAUNCH", "launch_date": "2026-11-15", "expected_lift_pct": 0.5, "campaign_duration_days": 7, "expedite_surcharge": 6.0, "unit_margin": 35.0, "requester_cost_center": "Retail"}]
    presale_rows = [{"q": "Auriculares inalambricos demo", "sku": "SKU-OOS", "site_id": "MLA", "manufacturing_days": 15, "price": 45.0}]

    own_p, comp_p = tmp_dir / "prices_own_history.csv", tmp_dir / "competitor_offers.csv"
    camp_p, pre_p = tmp_dir / "campaign_calendar.csv", tmp_dir / "presale_queries.csv"
    pd.DataFrame(own_rows).to_csv(own_p, index=False)
    pd.DataFrame(comp_rows).to_csv(comp_p, index=False)
    pd.DataFrame(camp_rows).to_csv(camp_p, index=False)
    pd.DataFrame(presale_rows).to_csv(pre_p, index=False)
    return str(orders_p), str(stock_p), {
        "own_prices_path": str(own_p), "competitor_offers_path": str(comp_p),
        "campaign_calendar_path": str(camp_p), "presale_queries_path": str(pre_p),
        "market": "cl", "as_of": "2026-11-10T00:00:00Z", "meli_rpc": demo_meli_catalog(), "meli_demo": True,
        "service_cost_rates": ServiceCostRates(cost_per_order=2.0, cost_per_unit_shipped=0.5, return_handling_per_unit=1.5),
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Level-0 Pre-Commercial Playbook CLI.")
    parser.add_argument("--orders", help="order_lines.csv path")
    parser.add_argument("--stock", help="daily_stock_snapshots.csv path")
    parser.add_argument("--own-prices", help="optional prices_own_history.csv path")
    parser.add_argument("--competitors", help="optional competitor_offers.csv path")
    parser.add_argument("--campaigns", help="optional campaign_calendar.csv path")
    parser.add_argument("--presale", help="optional presale_queries.csv path")
    parser.add_argument("--market", default=None, help="jurisdiction code (cl, eu, uk, us, ...)")
    parser.add_argument("--client", default="Client")
    parser.add_argument("--clients-root", help="client profile directory enforcing per-client opt-in")
    parser.add_argument("--enable-for-client", action="store_true", help="persist pre_commercial_enabled=True for --client")
    parser.add_argument("--state-client-id", help="isolated src.state partition name")
    parser.add_argument("--state-path", help="optional root directory for src.state partitions")
    parser.add_argument("--out", default="deliverables/pre_commercial")
    parser.add_argument("--lang", default="es", choices=("es", "en"))
    parser.add_argument("--brand-name", help="optional white-label brand name")
    parser.add_argument("--demo", action="store_true", help="run bundled offline demo scenario")
    args = parser.parse_args()
    if not args.demo and not (args.orders and args.stock):
        parser.error("pass --orders <order_lines.csv> --stock <daily_stock_snapshots.csv>, or --demo")
    return args


def _resolve_opt_in_market(args: argparse.Namespace) -> tuple[str | None, int | None]:
    market_arg = args.market.strip().lower() if args.market else None
    if args.enable_for_client and not args.clients_root:
        print("OPT-IN ERROR: --enable-for-client requires --clients-root.", file=sys.stderr)
        return None, 2
    if not args.clients_root:
        return market_arg or "cl", None
    if client_profile.is_generic_client_label(args.client):
        print(f"OPT-IN REFUSED: generic client label {args.client!r} cannot hold a profile.", file=sys.stderr)
        return None, 2
    try:
        slug = client_profile.slugify_client_id(args.client)
    except ValueError as exc:
        print(f"OPT-IN REFUSED: {exc}", file=sys.stderr)
        return None, 2
    profile = client_profile.load_profile(slug, root=args.clients_root)
    if args.enable_for_client:
        eff_market = market_arg or (profile.pre_commercial_market if profile else None) or "cl"
        profile = client_profile.upsert_profile(
            args.client, args.client, root=args.clients_root,
            pre_commercial_enabled=True, pre_commercial_market=eff_market,
        )
    ok, reason = check_client_opt_in(profile)
    if not ok:
        print(f"OPT-IN REFUSED: {reason}", file=sys.stderr)
        return None, 2
    return market_arg or (profile.pre_commercial_market if profile else None) or "cl", None


def main() -> int:
    args = _parse_args()
    if args.demo:
        orders_p, stock_p, params = _demo_files(Path(args.out) / "_demo_inputs")
        if args.market:
            params["market"] = args.market.strip().lower()
    else:
        market, err_code = _resolve_opt_in_market(args)
        if err_code is not None:
            return err_code
        orders_p, stock_p = args.orders, args.stock
        params = {"market": market}
        for flag, key in (
            (args.own_prices, "own_prices_path"), (args.competitors, "competitor_offers_path"),
            (args.campaigns, "campaign_calendar_path"), (args.presale, "presale_queries_path"),
            (args.state_client_id, "state_client_id"), (args.state_path, "state_path"),
        ):
            if flag:
                params[key] = flag

    payload = pcj.prepare(orders_p, stock_p, params)
    report = pcj.run(payload)
    issues = pcj.verify(report)
    if issues:
        print("QA FAILED - deliverable not written:", file=sys.stderr)
        for issue in issues:
            print("  - " + issue, file=sys.stderr)
        return 1

    branding = Branding(name=args.brand_name) if args.brand_name else None
    written = pcj.write_deliverable(report, args.out, client=args.client, lang=args.lang, branding=branding)
    print(f"Summary: {report.summary.encode('ascii', 'replace').decode('ascii')}")
    for label, path in sorted(written.items()):
        print(f"  {label}: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
