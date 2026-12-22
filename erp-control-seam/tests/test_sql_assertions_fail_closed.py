"""Level-0 SQL audit assertions over a SAP-style dump: NULL evidence and non-ISO dates fail closed."""

from __future__ import annotations

import sqlite3

from erp_control_seam.sql_audit import run_control_plane_sql_audit, run_fail_closed_sql_audit
from erp_control_seam.wire import LedgerOperation, Taint
from stack import SUPPLIER_A, T0, close_stack, make_stack


def _build_audit_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE gl_inventory_adjustments (
            doc_id TEXT PRIMARY KEY,
            movement_type TEXT NOT NULL,
            posting_date TEXT NOT NULL,
            posting_user TEXT
        );
        CREATE TABLE site_scrap_telemetry (
            transaction_id TEXT PRIMARY KEY,
            doc_id_ref TEXT NOT NULL,
            is_cryptographically_verified INTEGER,
            scale_weight_divergence_pct REAL
        );
        CREATE TABLE site_blind_counts (
            doc_id_ref TEXT PRIMARY KEY,
            blind_token_hash TEXT,
            counter_user_badge TEXT,
            is_system_stock_revealed INTEGER
        );
        CREATE TABLE po_items (
            po_number TEXT NOT NULL,
            sku TEXT NOT NULL,
            site_id TEXT NOT NULL,
            ordered_qty REAL NOT NULL,
            created_date TEXT NOT NULL,
            PRIMARY KEY (po_number, sku)
        );
        CREATE TABLE demand_baselines (
            sku TEXT NOT NULL,
            site_id TEXT NOT NULL,
            daily_demand_rate REAL,
            PRIMARY KEY (sku, site_id)
        );
        CREATE TABLE cfo_approvals (
            po_number TEXT NOT NULL,
            sku TEXT NOT NULL,
            ed25519_verified INTEGER,
            PRIMARY KEY (po_number, sku)
        );
        """
    )
    conn.commit()
    return conn


def test_clean_records_produce_zero_sql_violations() -> None:
    conn = _build_audit_db()
    try:
        conn.execute("INSERT INTO gl_inventory_adjustments VALUES ('DOC-OK-1', '551', '2026-11-10', 'FIN-01')")
        conn.execute("INSERT INTO site_scrap_telemetry VALUES ('TX-1', 'DOC-OK-1', 1, 0.012)")

        conn.execute("INSERT INTO gl_inventory_adjustments VALUES ('DOC-OK-2', '701', '2026-11-11', 'FIN-01')")
        conn.execute("INSERT INTO site_scrap_telemetry VALUES ('TX-2', 'DOC-OK-2', 1, 0.015)")
        conn.execute("INSERT INTO site_blind_counts VALUES ('DOC-OK-2', 'hash123', 'OP-42', 0)")

        conn.execute("INSERT INTO po_items VALUES ('PO-OK', 'SKU-1', 'DC-1', 100.0, '2026-11-12')")
        conn.execute("INSERT INTO demand_baselines VALUES ('SKU-1', 'DC-1', 2.0)")  # 50 days <= 90 days

        conn.execute("INSERT INTO po_items VALUES ('PO-BIG-APPROVED', 'SKU-1', 'DC-1', 500.0, '2026-11-12')")
        conn.execute("INSERT INTO cfo_approvals VALUES ('PO-BIG-APPROVED', 'SKU-1', 1)")

        res = run_fail_closed_sql_audit(conn, go_live_date="2026-11-01")
        assert res["ASSERTION_1_SCRAP_PROOF_FAIL_CLOSED"] == []
        assert res["ASSERTION_2_BLIND_COUNT_SOD_FAIL_CLOSED"] == []
        assert res["ASSERTION_3_MOQ_BASELINE_FAIL_CLOSED"] == []
    finally:
        conn.close()


def test_all_five_historical_null_gaps_and_sap_dats_fail_closed() -> None:
    """Explicitly injects every SQL NULL bug + non-ISO SAP DATS string from raw audit_assertions_sap.sql."""
    conn = _build_audit_db()
    try:
        # Gap 1: is_cryptographically_verified IS NULL (legacy `= FALSE` silently skipped NULL!)
        conn.execute("INSERT INTO gl_inventory_adjustments VALUES ('DOC-NULL-VERIF', '551', '2026-11-10', 'FIN-01')")
        conn.execute("INSERT INTO site_scrap_telemetry VALUES ('TX-N1', 'DOC-NULL-VERIF', NULL, 0.01)")

        # Gap 2: scale_weight_divergence_pct IS NULL (legacy `> 0.03` silently skipped NULL!)
        conn.execute("INSERT INTO gl_inventory_adjustments VALUES ('DOC-NULL-WEIGHT', '552', '2026-11-10', 'FIN-01')")
        conn.execute("INSERT INTO site_scrap_telemetry VALUES ('TX-N2', 'DOC-NULL-WEIGHT', 1, NULL)")

        # A SAP DATS string such as '20261101' is not an ISO date. Compared as text it sorts AFTER
        # '2026-11-01' ('1' > '-'), so this row would be in scope by accident; the assertion puts every
        # non-ISO date in scope on purpose. The opposite case, a non-ISO go_live_date that would hide
        # every ISO row, is refused with ValueError (see test_h27_* in test_audit_regression_27.py).
        conn.execute("INSERT INTO gl_inventory_adjustments VALUES ('DOC-SAP-DATS', '551', '20261101', 'FIN-01')")

        # Gap 3: counter_user_badge IS NULL (legacy `posting_user = counter_user_badge` evaluated UNKNOWN -> skipped!)
        conn.execute("INSERT INTO gl_inventory_adjustments VALUES ('DOC-NULL-BADGE', '701', '2026-11-11', 'FIN-01')")
        conn.execute("INSERT INTO site_scrap_telemetry VALUES ('TX-N3', 'DOC-NULL-BADGE', 1, 0.01)")
        conn.execute("INSERT INTO site_blind_counts VALUES ('DOC-NULL-BADGE', 'hash-ok', NULL, 0)")

        # Gap 4: is_system_stock_revealed IS NULL (legacy `= TRUE` silently skipped NULL!)
        conn.execute("INSERT INTO gl_inventory_adjustments VALUES ('DOC-NULL-REVEAL', '702', '2026-11-11', 'FIN-01')")
        conn.execute("INSERT INTO site_scrap_telemetry VALUES ('TX-N4', 'DOC-NULL-REVEAL', 1, 0.01)")
        conn.execute("INSERT INTO site_blind_counts VALUES ('DOC-NULL-REVEAL', 'hash-ok', 'OP-99', NULL)")

        # Gap 5: daily_demand_rate IS NULL or missing baseline row (legacy INNER JOIN dropped new SKUs!)
        conn.execute("INSERT INTO po_items VALUES ('PO-NULL-DEMAND', 'SKU-NEW', 'DC-1', 9999.0, '2026-11-12')")
        conn.execute("INSERT INTO po_items VALUES ('PO-NULL-RATE', 'SKU-Z', 'DC-1', 500.0, '2026-11-12')")
        conn.execute("INSERT INTO demand_baselines VALUES ('SKU-Z', 'DC-1', NULL)")

        res = run_fail_closed_sql_audit(conn, go_live_date="2026-11-01")

        a1_docs = {row[0] for row in res["ASSERTION_1_SCRAP_PROOF_FAIL_CLOSED"]}
        assert {"DOC-NULL-VERIF", "DOC-NULL-WEIGHT", "DOC-SAP-DATS"}.issubset(a1_docs)

        a2_docs = {row[0] for row in res["ASSERTION_2_BLIND_COUNT_SOD_FAIL_CLOSED"]}
        assert {"DOC-NULL-BADGE", "DOC-NULL-REVEAL"}.issubset(a2_docs)

        a3_pos = {row[0] for row in res["ASSERTION_3_MOQ_BASELINE_FAIL_CLOSED"]}
        assert {"PO-NULL-DEMAND", "PO-NULL-RATE"}.issubset(a3_pos)
    finally:
        conn.close()


def test_control_plane_sql_assertions_catch_split_t1_and_untrusted_sod_fail_closed() -> None:
    s = make_stack(None, max_loss_minor=50_000, draft_envelope_max=5_000, bill_envelope_max=5_000)
    try:
        sub, queue, wb, buyer, charter = s["sub"], s["queue"], s["wb"], s["buyer"], s["charter"]
        po1 = sub.stage_draft_po_command(
            po_number="PO-SQL-1", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "4.5", 1_000)]
        )
        _, cmd1, _ = queue.submit(po1, now_utc=T0)
        assert wb.execute(cmd1, now_utc=T0).applied is True

        clean = {k: v for k, v in run_control_plane_sql_audit(s["conn"], s["site"].connection, "2026-01-01").items() if v}
        assert clean == {}

        # Inject a second raw T1 audit row in the 24h window that exceeds envelope limit (bypassing queue/engine).
        s["conn"].execute(
            "INSERT INTO audit_entries (idempotency_key, erp_external_ref, operation, po_number, supplier_tax_id, "
            " currency, computed_exposure_minor, envelope_max_exposure_minor, source_taint, initiator_id, "
            " sod_override_reason, content_hash_sha256, principal_id, reason_code, external_id, status, "
            " applied_at_utc, created_at_epoch, auth_mode, signature_ed25519, nonce, issued_at_utc, expires_at_utc, "
            " charter_hash_sha256, source_document_sha256, queue_record_id, queue_clearance_mac, fencing_token) "
            "VALUES ('dpo-injected-t1', 'NARVI:dpo-injected-t1', 'CREATE_DRAFT_PO', 'PO-INJ-T1', ?, 'USD', "
            " 4500, 5000, 'TRUSTED_CORE', NULL, NULL, ?, ?, 'T1_STANDING_CHARTER_IN_BAND', 'ERP-INJ-1', "
            " 'APPLIED', ?, ?, 'STANDING_CHARTER', NULL, 'nonce-inj-t1-0001', ?, ?, ?, NULL, 'pend-inj-1', ?, 99)",
            (
                SUPPLIER_A,
                "a" * 64,
                charter.standing_principal_id,
                T0.isoformat(),
                T0.timestamp() + 30.0,
                T0.isoformat(),
                T0.isoformat(),
                charter.charter_hash(),
                "b" * 64,
            ),
        )
        # Inject a raw self-approved UNTRUSTED_AI audit row without an SoD override.
        s["conn"].execute(
            "INSERT INTO audit_entries (idempotency_key, erp_external_ref, operation, po_number, supplier_tax_id, "
            " currency, computed_exposure_minor, envelope_max_exposure_minor, source_taint, initiator_id, "
            " sod_override_reason, content_hash_sha256, principal_id, reason_code, external_id, status, "
            " applied_at_utc, created_at_epoch, auth_mode, signature_ed25519, nonce, issued_at_utc, expires_at_utc, "
            " charter_hash_sha256, source_document_sha256, queue_record_id, queue_clearance_mac, fencing_token) "
            "VALUES ('dpo-injected-sod', 'NARVI:dpo-injected-sod', 'CREATE_DRAFT_PO', 'PO-INJ-SOD', ?, 'USD', "
            " 1000, 5000, ?, ?, NULL, ?, ?, 'SELF_NO_OVR', 'ERP-INJ-2', "
            " 'APPLIED', ?, ?, 'NAMED_SIGNER_ED25519', ?, 'nonce-inj-sod-0001', ?, ?, ?, NULL, 'pend-inj-2', ?, 100)",
            (
                SUPPLIER_A,
                Taint.UNTRUSTED_AI.value,
                buyer.principal_id,
                "c" * 64,
                buyer.principal_id,
                T0.isoformat(),
                T0.timestamp() + 40.0,
                "d" * 128,
                T0.isoformat(),
                T0.isoformat(),
                charter.charter_hash(),
                "e" * 64,
            ),
        )

        res = run_control_plane_sql_audit(s["conn"], s["site"].connection, "2026-01-01")
        assert {r[0] for r in res["CONTROL_4_T1_SPLIT_ENVELOPE_EXCEEDED"]} >= {"dpo-injected-t1"}
        assert {r[0] for r in res["CONTROL_5_UNTRUSTED_AI_SOD_FAIL_CLOSED"]} == {"dpo-injected-sod"}
    finally:
        close_stack(s)
