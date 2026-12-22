"""P2P_9_APPROVAL_LATENCY and Level-0 working-capital latency valuation (`latency_cost.py`).

Every check uses synthetic workflow exports and a Net-30 placebo benchmark: no live ERP or real
client transition export has been run yet.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from erp_control_seam.adapters.level0 import (
    SkuDemandProfile,
    estimate_approval_latency_capital,
    p2p_assertions,
)
from erp_control_seam.adapters.level0.business_central import BusinessCentralExportNormalizer
from erp_control_seam.adapters.level0.canonical import open_canonical
from erp_control_seam.adapters.level0.contract import (
    APPROVAL_STEPS_TEMPLATE,
    Level0Error,
    Level0Options,
    Level0Sources,
)
from erp_control_seam.adapters.level0.latency_cost import EVALUATED
from erp_control_seam.adapters.level0.netsuite import NetSuiteSavedSearchNormalizer
from erp_control_seam.adapters.level0.quickbooks import QuickBooksReportNormalizer
from erp_control_seam.adapters.level0.xero import XeroBillExportNormalizer

P2P_9 = "P2P_9_APPROVAL_LATENCY"
HEADER = ",".join(APPROVAL_STEPS_TEMPLATE.values())
SALT = b"approval-latency-level0-salt-key"
MDY = Level0Options(date_format="MDY")
MDY_HASHED = Level0Options(date_format="MDY", vendor_column_holds="name", vendor_salt=SALT, person_column_holds="name")


def _write_steps(tmp_path: Path, rows: list[str], *, header: str = HEADER, name: str = "approval_steps.csv") -> Path:
    path = tmp_path / name
    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
    return path


def _run_netsuite(tmp_path: Path, rows: list[str], *, max_hours: Decimal | None = Decimal("24"), header: str = HEADER,
                  options: Level0Options = MDY):
    path = _write_steps(tmp_path, rows, header=header)
    conn = open_canonical(":memory:")
    try:
        NetSuiteSavedSearchNormalizer(options).normalize(Level0Sources(approval_steps=path), conn)
        return p2p_assertions.run_p2p_assertions(
            conn, in_scope_from="2026-11-01", max_approval_latency_hours=max_hours
        )[P2P_9]
    finally:
        conn.close()


def _marks(res: p2p_assertions.AssertionResult) -> list[tuple[str, str]]:
    return [(ref, reason) for ref, reason, _ in res.rows]


def test_p2p_9_flags_only_preventable_steps_above_threshold_and_ignores_net30(tmp_path: Path) -> None:
    rows = [
        # Exact 24h boundary -> CLEAN
        "S-BOUND,PO-1,SKU-1,APPROVAL_QUEUE,2026-11-02T08:00:00Z,2026-11-03T08:00:00Z,U1,24X7",
        # 24h + 1s -> APPROVAL_LATENCY_EXCEEDED
        "S-APPR,PO-2,SKU-1,APPROVAL_QUEUE,2026-11-02T08:00:00Z,2026-11-03T08:00:01Z,U1,24X7",
        # 36h handoff across time zones (+08:00 to -05:00) -> HANDOFF_LATENCY_EXCEEDED
        "S-HAND,PO-3,SKU-2,HANDOFF_WAIT,2026-11-02T09:00:00+08:00,2026-11-03T08:00:00-05:00,U2,24X7",
        # 30-day Net-30 contractual term + 72h system pause -> placebo excluded
        "S-NET30,PO-4,SKU-1,CONTRACTUAL_TERM,2026-11-01T00:00:00Z,2026-12-01T00:00:00Z,SYS,NET30",
        "S-PAUSE,PO-5,SKU-1,SYSTEM_PAUSE,2026-11-02T00:00:00Z,2026-11-05T00:00:00Z,SYS,BATCH",
        # Out of scope (before 2026-11-01) -> excluded
        "S-OLD,PO-0,SKU-1,APPROVAL_QUEUE,2026-10-15T00:00:00Z,2026-10-25T00:00:00Z,U1,24X7",
    ]
    res = _run_netsuite(tmp_path, rows, max_hours=Decimal("24"))
    assert res.status == "VIOLATIONS"
    assert res.evaluated == 3
    # S-HAND starts at 2026-11-02T01:00:00Z (+08:00), which precedes S-APPR at 08:00:00Z
    assert _marks(res) == [
        ("step:S-HAND", "HANDOFF_LATENCY_EXCEEDED"),
        ("step:S-APPR", "APPROVAL_LATENCY_EXCEEDED"),
    ]


def test_p2p_9_requires_threshold_and_rejects_bad_threshold(tmp_path: Path) -> None:
    res = _run_netsuite(
        tmp_path,
        ["S-1,PO-1,SKU-1,APPROVAL_QUEUE,2026-11-02T08:00:00Z,2026-11-02T10:00:00Z,U1,24X7"],
        max_hours=None,
    )
    assert (res.status, res.reason, res.evaluated) == ("NOT_EVALUABLE", "NO_LATENCY_THRESHOLD", None)

    for bad in (Decimal("0"), Decimal("-1"), Decimal("8761"), Decimal("1.12345"), 24.0):
        with pytest.raises(Level0Error) as exc:
            _run_netsuite(tmp_path, [], max_hours=bad)  # type: ignore[arg-type]
        assert exc.value.code == "LATENCY_THRESHOLD_OUT_OF_RANGE"


def test_p2p_9_fails_closed_on_missing_contract_columns_or_pure_placebo(tmp_path: Path) -> None:
    no_class = _run_netsuite(
        tmp_path,
        ["S-1,PO-1,SKU-1,2026-11-02T08:00:00Z,2026-11-02T10:00:00Z,U1,24X7"],
        header="step_id,po_key,sku,started_at_utc,ended_at_utc,actor,calendar",
    )
    assert (no_class.status, no_class.reason) == ("NOT_EVALUABLE", "NO_COLUMN:approval_steps.step_class")

    no_cal = _run_netsuite(
        tmp_path,
        ["S-1,PO-1,SKU-1,APPROVAL_QUEUE,2026-11-02T08:00:00Z,2026-11-02T10:00:00Z,U1"],
        header="step_id,po_key,sku,step_class,started_at_utc,ended_at_utc,actor",
    )
    assert (no_cal.status, no_cal.reason) == ("NOT_EVALUABLE", "NO_COLUMN:approval_steps.calendar")

    only_placebo = _run_netsuite(
        tmp_path,
        ["S-N30,PO-1,SKU-1,CONTRACTUAL_TERM,2026-11-02T00:00:00Z,2026-12-02T00:00:00Z,SYS,NET30"],
    )
    assert (only_placebo.status, only_placebo.reason) == ("NOT_EVALUABLE", "NO_APPROVAL_STEPS")


def test_p2p_9_marks_blank_metadata_naive_timestamps_bad_classes_and_reversed_clocks(tmp_path: Path) -> None:
    rows = [
        "S-BLANK-CLS,PO-1,SKU-1,,2026-11-02T08:00:00Z,2026-11-02T09:00:00Z,U1,24X7",
        "S-BLANK-CAL,PO-2,SKU-1,APPROVAL_QUEUE,2026-11-02T08:00:00Z,2026-11-02T09:00:00Z,U1,",
        "S-NAIVE,PO-3,SKU-1,APPROVAL_QUEUE,2026-11-02T08:00:00,2026-11-02T09:00:00Z,U1,24X7",
        "S-BADTS,PO-4,SKU-1,APPROVAL_QUEUE,2026-02-30T08:00:00Z,2026-11-02T09:00:00Z,U1,24X7",
        "S-BADCLS,PO-5,SKU-1,BOGUS_CLASS,2026-11-02T08:00:00Z,2026-11-02T09:00:00Z,U1,24X7",
        "S-REV,PO-6,SKU-1,APPROVAL_QUEUE,2026-11-02T10:00:00Z,2026-11-02T09:00:00Z,U1,24X7",
    ]
    res = _run_netsuite(tmp_path, rows, max_hours=Decimal("48"))
    assert res.status == "VIOLATIONS"
    assert _marks(res) == [
        ("step:S-BLANK-CAL", "CALENDAR_MISSING"),
        ("step:S-BLANK-CLS", "STEP_CLASS_MISSING"),
        ("approval_steps.csv:4", "UNREADABLE_ROW:TIMESTAMP_NAIVE"),
        ("approval_steps.csv:5", "UNREADABLE_ROW:TIMESTAMP_UNREADABLE"),
        ("approval_steps.csv:6", "UNREADABLE_ROW:STEP_CLASS_UNKNOWN"),
        ("approval_steps.csv:7", "UNREADABLE_ROW:ENDED_BEFORE_STARTED"),
    ]


def test_cross_erp_normalizers_handle_approval_steps_and_hash_actors(tmp_path: Path) -> None:
    path = _write_steps(
        tmp_path,
        ["S-1,PO-1,SKU-1,APPROVAL_QUEUE,2026-11-02T08:00:00+09:00,2026-11-02T20:00:00+09:00,Jane Buyer,BUS_HRS"],
    )
    # Business Central clean pass + hashed actor privacy
    conn_bc = open_canonical(":memory:")
    try:
        BusinessCentralExportNormalizer(MDY_HASHED).normalize(Level0Sources(approval_steps=path), conn_bc)
        actor, elapsed = conn_bc.execute("SELECT actor_key, elapsed_seconds FROM l0_approval_steps").fetchone()
        assert actor.startswith("h:") and "Jane" not in actor and elapsed == 12 * 3600
        res_bc = p2p_assertions.run_p2p_assertions(
            conn_bc, in_scope_from="2026-11-01", max_approval_latency_hours=Decimal("12")
        )[P2P_9]
        assert (res_bc.status, res_bc.evaluated) == ("CLEAN", 1)
    finally:
        conn_bc.close()

    # QuickBooks enforces actor hashing unless actor_key is overridden
    conn_qb = open_canonical(":memory:")
    try:
        qb_unhashed_person = Level0Options(date_format="MDY", vendor_column_holds="name", vendor_salt=SALT)
        with pytest.raises(Level0Error) as exc_qb:
            QuickBooksReportNormalizer(qb_unhashed_person).normalize(Level0Sources(approval_steps=path), conn_qb)
        assert exc_qb.value.code == "PERSON_NAMES_IN_EXPORT"
        QuickBooksReportNormalizer(MDY_HASHED).normalize(Level0Sources(approval_steps=path), conn_qb)
        assert conn_qb.execute("SELECT COUNT(*) FROM l0_approval_steps").fetchone() == (1,)
    finally:
        conn_qb.close()

    # Xero refuses non-bill sources
    conn_xero = open_canonical(":memory:")
    try:
        xero_opts = Level0Options(date_format="DMY", vendor_column_holds="name", vendor_salt=SALT)
        with pytest.raises(Level0Error) as exc_xero:
            XeroBillExportNormalizer(xero_opts).normalize(Level0Sources(approval_steps=path), conn_xero)
        assert exc_xero.value.code == "NOT_A_XERO_EXPORT"
    finally:
        conn_xero.close()


def test_latency_cost_values_safety_stock_pipeline_and_excludes_placebos(tmp_path: Path) -> None:
    # SKU-1: 2 approval steps (2 days, 4 days -> mean 3d, std sqrt(2) d), SKU-2 in EUR (1 step of 1 day)
    rows = [
        "S-1,PO-1,SKU-1,APPROVAL_QUEUE,2026-11-02T00:00:00Z,2026-11-04T00:00:00Z,U1,24X7",
        "S-2,PO-2,SKU-1,HANDOFF_WAIT,2026-11-05T00:00:00Z,2026-11-09T00:00:00Z,U2,24X7",
        "S-3,PO-3,SKU-2,APPROVAL_QUEUE,2026-11-06T00:00:00Z,2026-11-07T00:00:00Z,U3,24X7",
    ]
    placebos = [
        f"S-N30-{i},PO-P{i},SKU-1,CONTRACTUAL_TERM,2026-11-01T00:00:00Z,2026-12-01T00:00:00Z,SYS,NET30"
        for i in range(50)
    ] + [
        f"S-PAUSE-{i},PO-S{i},SKU-2,SYSTEM_PAUSE,2026-11-01T00:00:00Z,2026-11-03T00:00:00Z,SYS,BATCH"
        for i in range(10)
    ]
    profiles = [
        SkuDemandProfile("SKU-1", "USD", 2500, Decimal("10"), Decimal("4"), Decimal("14"), Decimal("1")),
        SkuDemandProfile("SKU-2", "EUR", 1000, Decimal("5"), Decimal("2"), Decimal("7"), Decimal("0")),
    ]

    def run_for(step_rows: list[str]):
        p = _write_steps(tmp_path, step_rows, name=f"steps_{len(step_rows)}.csv")
        c = open_canonical(":memory:")
        try:
            NetSuiteSavedSearchNormalizer(MDY).normalize(Level0Sources(approval_steps=p), c)
            return estimate_approval_latency_capital(
                c, sku_profiles=profiles, in_scope_from="2026-11-01", cycle_service_level=Decimal("0.95")
            )
        finally:
            c.close()

    clean_rep = run_for(rows)
    placebo_rep = run_for(rows + placebos)

    assert clean_rep.status == EVALUATED
    assert placebo_rep.status == EVALUATED
    assert placebo_rep.excluded_placebo_steps == 60
    assert clean_rep.per_sku == placebo_rep.per_sku
    assert clean_rep.totals_by_currency == placebo_rep.totals_by_currency

    usd = placebo_rep.totals_by_currency["USD"]
    eur = placebo_rep.totals_by_currency["EUR"]
    assert usd.sku_count == 1 and eur.sku_count == 1
    assert usd.delta_ss_minor > 0 and usd.added_pipeline_minor == 3 * 10 * 2500
    assert eur.added_pipeline_minor == 1 * 5 * 1000
    assert usd.total_added_capital_minor == usd.delta_ss_minor + usd.added_pipeline_minor


def test_latency_cost_fail_closed_contracts_and_validation(tmp_path: Path) -> None:
    empty_conn = open_canonical(":memory:")
    try:
        with pytest.raises(Level0Error) as exc_empty:
            estimate_approval_latency_capital(
                empty_conn, sku_profiles=[], in_scope_from="2026-11-01", cycle_service_level=Decimal("0.95")
            )
        assert exc_empty.value.code == "CANONICAL_DB_EMPTY"
    finally:
        empty_conn.close()

    with pytest.raises(Level0Error) as exc_prof:
        SkuDemandProfile("", "USD", 100, Decimal("1"), Decimal("1"), Decimal("1"))
    assert exc_prof.value.code == "INVALID_DEMAND_PROFILE"

    with pytest.raises(Level0Error) as exc_neg:
        SkuDemandProfile("SKU-1", "USD", 100, Decimal("-1"), Decimal("1"), Decimal("1"))
    assert exc_neg.value.code == "INVALID_DEMAND_PROFILE"

    # Missing source / missing column / unreadable row / no sku match / bad csl / duplicate sku
    conn = open_canonical(":memory:")
    try:
        po_path = tmp_path / "po.csv"
        po_path.write_text("Internal ID,Document Number,Date,Name: Internal ID,Item: Internal ID,Quantity,Item Rate,Amount,Currency\n1,PO-1,11/02/2026,501,SKU-1,1,1.00,1.00,USD\n", encoding="utf-8")
        NetSuiteSavedSearchNormalizer(MDY).normalize(Level0Sources(po_lines=po_path), conn)
        prof = SkuDemandProfile("SKU-1", "USD", 100, Decimal("1"), Decimal("1"), Decimal("1"))
        no_src = estimate_approval_latency_capital(conn, sku_profiles=[prof], in_scope_from="2026-11-01", cycle_service_level=Decimal("0.95"))
        assert (no_src.status, no_src.reason) == ("NOT_EVALUABLE", "NO_SOURCE:approval_steps")

        for bad_csl in (Decimal("0"), Decimal("1"), Decimal("0.999999999999999999")):
            with pytest.raises(Level0Error) as exc_csl:
                estimate_approval_latency_capital(conn, sku_profiles=[prof], in_scope_from="2026-11-01", cycle_service_level=bad_csl)
            assert exc_csl.value.code == "SERVICE_LEVEL_OUT_OF_RANGE"

        with pytest.raises(Level0Error) as exc_dup:
            estimate_approval_latency_capital(conn, sku_profiles=[prof, prof], in_scope_from="2026-11-01", cycle_service_level=Decimal("0.95"))
        assert exc_dup.value.code == "DUPLICATE_SKU_PROFILE"
    finally:
        conn.close()

    # Unreadable row makes latency_cost NOT_EVALUABLE
    bad_path = _write_steps(tmp_path, ["S-1,PO-1,SKU-1,APPROVAL_QUEUE,2026-11-02T08:00:00,2026-11-02T09:00:00Z,U1,24X7"])
    conn_bad = open_canonical(":memory:")
    try:
        NetSuiteSavedSearchNormalizer(MDY).normalize(Level0Sources(approval_steps=bad_path), conn_bad)
        rep_bad = estimate_approval_latency_capital(
            conn_bad,
            sku_profiles=[SkuDemandProfile("SKU-1", "USD", 100, Decimal("1"), Decimal("1"), Decimal("1"))],
            in_scope_from="2026-11-01",
            cycle_service_level=Decimal("0.95"),
        )
        assert (rep_bad.status, rep_bad.reason, rep_bad.unreadable_rows) == ("NOT_EVALUABLE", "UNREADABLE_APPROVAL_STEPS", 1)
    finally:
        conn_bad.close()

    # No matching SKU -> NO_SKU_MATCH
    ok_path = _write_steps(tmp_path, ["S-1,PO-1,OTHER-SKU,APPROVAL_QUEUE,2026-11-02T08:00:00Z,2026-11-02T09:00:00Z,U1,24X7"])
    conn_nomatch = open_canonical(":memory:")
    try:
        NetSuiteSavedSearchNormalizer(MDY).normalize(Level0Sources(approval_steps=ok_path), conn_nomatch)
        rep_nm = estimate_approval_latency_capital(
            conn_nomatch,
            sku_profiles=[SkuDemandProfile("SKU-1", "USD", 100, Decimal("1"), Decimal("1"), Decimal("1"))],
            in_scope_from="2026-11-01",
            cycle_service_level=Decimal("0.95"),
        )
        assert (rep_nm.status, rep_nm.reason) == ("NOT_EVALUABLE", "NO_SKU_MATCH")
    finally:
        conn_nomatch.close()


@given(
    queue_hours=st.lists(st.integers(min_value=1, max_value=240), min_size=1, max_size=8),
    placebo_days=st.lists(st.integers(min_value=1, max_value=90), min_size=0, max_size=5),
    extra_hours=st.integers(min_value=1, max_value=120),
)
@settings(max_examples=25, deadline=None)
def test_property_latency_cost_conservation_monotonicity_and_placebo_invariance(
    tmp_path_factory, queue_hours: list[int], placebo_days: list[int], extra_hours: int
) -> None:
    tmp_dir = tmp_path_factory.mktemp("hyp_latency")
    t0 = datetime(2026, 11, 2, 0, 0, 0, tzinfo=timezone.utc)
    base_rows = [
        f"S-{i},PO-{i},SKU-1,APPROVAL_QUEUE,{t0.isoformat().replace('+00:00', 'Z')},"
        f"{(t0 + timedelta(hours=h)).isoformat().replace('+00:00', 'Z')},U1,24X7"
        for i, h in enumerate(queue_hours)
    ]
    placebo_rows = [
        f"P-{i},PO-P{i},SKU-1,CONTRACTUAL_TERM,{t0.isoformat().replace('+00:00', 'Z')},"
        f"{(t0 + timedelta(days=d)).isoformat().replace('+00:00', 'Z')},SYS,NET30"
        for i, d in enumerate(placebo_days)
    ]
    longer_rows = [
        f"S-{i},PO-{i},SKU-1,APPROVAL_QUEUE,{t0.isoformat().replace('+00:00', 'Z')},"
        f"{(t0 + timedelta(hours=h + extra_hours)).isoformat().replace('+00:00', 'Z')},U1,24X7"
        for i, h in enumerate(queue_hours)
    ]
    prof = [SkuDemandProfile("SKU-1", "USD", 5000, Decimal("8"), Decimal("3"), Decimal("10"), Decimal("1"))]

    def eval_rows(rows: list[str], tag: str):
        p = _write_steps(tmp_dir, rows, name=f"{tag}.csv")
        c = open_canonical(":memory:")
        try:
            NetSuiteSavedSearchNormalizer(MDY).normalize(Level0Sources(approval_steps=p), c)
            return estimate_approval_latency_capital(
                c, sku_profiles=prof, in_scope_from="2026-11-01", cycle_service_level=Decimal("0.95")
            )
        finally:
            c.close()

    r_base = eval_rows(base_rows, "base")
    r_placebo = eval_rows(base_rows + placebo_rows, "placebo")
    r_longer = eval_rows(longer_rows, "longer")

    assert r_base.per_sku == r_placebo.per_sku
    assert r_base.totals_by_currency == r_placebo.totals_by_currency
    assert r_placebo.excluded_placebo_steps == len(placebo_days)

    sku = r_base.per_sku[0]
    assert sku.baseline_ss_minor + sku.delta_ss_minor == sku.delayed_ss_minor
    assert r_base.totals_by_currency["USD"].total_added_capital_minor == sku.total_added_capital_minor
    assert r_longer.totals_by_currency["USD"].total_added_capital_minor >= r_base.totals_by_currency["USD"].total_added_capital_minor
