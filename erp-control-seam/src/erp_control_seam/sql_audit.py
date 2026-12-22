"""Fail-closed SQL audit assertions, in two flavours.

1. `run_control_plane_sql_audit` runs over the tables this system really writes: the control-plane
   database (subledger, receiving desk, audit ledger) and a site node's database. It asks whether
   every sensitive fact has its proof behind it:
     CONTROL_1  a return (124) or a scrap (555) with no accepted site envelope behind it
     CONTROL_2  a release (105) with no verified blind count behind it, or counted by the same
                badge that returned or scrapped the difference
     CONTROL_3  an open purchase order with no applied draft command, or a posted bill with no
                named signature in the audit ledger
     SITE_1     an admission over quarantine capacity with no signed, single-use permit
     SITE_2     a site outbox and a server ingestion log that do not hold the same envelopes

2. `run_fail_closed_sql_audit` is a Level-0 adapter for raw SAP-style dumps (the six tables named
   in the queries). It knows nothing about this system's own tables; it exists to audit a legacy
   extract before any of the controls above are in place.
     ASSERTION_1  write-offs and inventory differences (551-556, 701-704, 707-708) without
                  verified scale proof
     ASSERTION_2  inventory differences (701-704, 707-708) without a blind count by someone else
     ASSERTION_3  purchase orders above 90 days of coverage without CFO approval, one by one and,
                  for the unapproved ones, summed per SKU and site over a rolling window (split orders)

Both fail closed: NULL evidence is a violation, a date that is not ISO `YYYY-MM-DD` is in scope
rather than skipped, and `go_live_date` itself must be ISO or the audit refuses to run.

The queries are assembled from the constants in this module only; the one value that comes from
a caller, `go_live_date`, is validated and passed as a bound parameter.
"""
# ruff: noqa: S608

from __future__ import annotations

import re
import sqlite3
from datetime import date

_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ISO_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"
MAX_COVERAGE_DAYS = 90
DEFAULT_AGGREGATE_WINDOW_DAYS = 30


def _require_iso_date(go_live_date: str) -> str:
    if not isinstance(go_live_date, str) or not _ISO_DATE.fullmatch(go_live_date):
        raise ValueError(f"go_live_date must be an ISO date YYYY-MM-DD, got {go_live_date!r}.")
    try:
        date.fromisoformat(go_live_date)
    except ValueError as not_a_day:
        raise ValueError(f"go_live_date must be a real calendar day, got {go_live_date!r}.") from not_a_day
    return go_live_date


def _in_scope(column: str) -> str:
    """Rows dated on or after go-live, plus every row whose date is not ISO (it cannot be ruled out)."""
    return f"({column} NOT GLOB '{_ISO_GLOB}' OR {column} >= :go_live_date)"


# -- 1. the system's own tables ---------------------------------------------------------------------

_MOVEMENT_DAY = "substr(pm.ts_utc, 1, 10)"
_ACCEPTED_ENVELOPE = (
    "LEFT JOIN site_ingested_envelopes env "
    "ON env.site_id = pm.source_site_id AND env.seq_no = pm.source_seq_no AND env.outcome = 'APPLIED'"
)

CONTROL_PLANE_SQL_ASSERTIONS: dict[str, str] = {
    "CONTROL_1_REMOVAL_WITHOUT_SITE_PROOF": f"""
        SELECT pm.event_id, pm.movement_code, pm.ts_utc,
               'NO_SITE_PROOF: return or scrap with no accepted site envelope behind it' AS violation_reason
        FROM physical_movements pm
        {_ACCEPTED_ENVELOPE}
        WHERE pm.movement_code IN ('124', '555')
          AND {_in_scope(_MOVEMENT_DAY)}
          AND env.seq_no IS NULL
        ORDER BY pm.id;
    """,
    "CONTROL_2_RELEASE_WITHOUT_BLIND_COUNT": f"""
        SELECT pm.event_id, pm.counter_badge_id, ch.challenge_id,
               CASE
                   WHEN env.seq_no IS NULL THEN 'NO_SITE_PROOF: release with no accepted site envelope behind it'
                   WHEN ch.challenge_id IS NULL THEN 'NO_BLIND_COUNT: release with no verified blind count'
                   WHEN ch.counter_badge_id IS NULL THEN 'SOD_UNKNOWN: blind count with no counter badge'
                   ELSE 'SOD_VIOLATION: the counter also returned or scrapped the difference'
               END AS violation_reason
        FROM physical_movements pm
        {_ACCEPTED_ENVELOPE}
        LEFT JOIN blind_challenges ch
            ON ch.delivery_id = pm.delivery_id AND ch.sku = pm.sku AND ch.outcome = 'READY_FOR_SERVER_105'
        WHERE pm.movement_code = '105'
          AND {_in_scope(_MOVEMENT_DAY)}
          AND (
              env.seq_no IS NULL
              OR ch.challenge_id IS NULL
              OR ch.counter_badge_id IS NULL
              OR EXISTS (
                  SELECT 1 FROM physical_movements removal
                  WHERE removal.po_number = pm.po_number
                    AND removal.delivery_id = pm.delivery_id
                    AND removal.sku = pm.sku
                    AND removal.movement_code IN ('124', '555')
                    AND removal.counter_badge_id = ch.counter_badge_id
              )
          )
        ORDER BY pm.id;
    """,
    "CONTROL_3_DOCUMENT_WITHOUT_AUTHORIZED_COMMAND": f"""
        SELECT h.po_number AS document, h.status,
               'GOVERNANCE_BYPASS: purchase order with no applied draft command' AS violation_reason
        FROM purchase_order_headers h
        LEFT JOIN audit_entries a
            ON a.po_number = h.po_number AND a.operation = 'CREATE_DRAFT_PO' AND a.status = 'APPLIED'
           AND a.external_id = h.erp_external_id
        WHERE h.status IN ('OPEN', 'CLOSED') AND a.idempotency_key IS NULL
        UNION ALL
        SELECT b.idempotency_key, b.status,
               'GOVERNANCE_BYPASS: posted bill with no named signature in the audit ledger'
        FROM (
            SELECT idempotency_key, status, MIN(substr(ts_utc, 1, 10)) AS posted_day
            FROM vendor_bills WHERE status = 'POSTED' GROUP BY idempotency_key
        ) b
        LEFT JOIN audit_entries a
            ON a.idempotency_key = b.idempotency_key AND a.operation = 'POST_VENDOR_BILL' AND a.status = 'APPLIED'
           AND a.auth_mode = 'NAMED_SIGNER_ED25519' AND a.signature_ed25519 IS NOT NULL
        WHERE {_in_scope("b.posted_day")} AND a.idempotency_key IS NULL
        ORDER BY 1;
    """,
    "CONTROL_4_T1_SPLIT_ENVELOPE_EXCEEDED": f"""
        SELECT a.idempotency_key, a.operation, a.supplier_tax_id, a.currency,
               CASE
                   WHEN a.supplier_tax_id IS NULL OR a.supplier_tax_id = ''
                     OR a.currency IS NULL OR a.currency = ''
                     OR a.computed_exposure_minor IS NULL
                     OR a.envelope_max_exposure_minor IS NULL
                     OR a.created_at_epoch IS NULL
                       THEN 'T1_AUDIT_INCOMPLETE: NULL T1 exposure evidence fails closed'
                   ELSE 'T1_SPLIT_ENVELOPE_BYPASS: Rolling 24h T1 exposure exceeds envelope limit'
               END AS violation_reason
        FROM audit_entries a
        WHERE a.auth_mode = 'STANDING_CHARTER'
          AND {_in_scope("substr(a.applied_at_utc, 1, 10)")}
          AND (
              a.supplier_tax_id IS NULL OR a.supplier_tax_id = ''
              OR a.currency IS NULL OR a.currency = ''
              OR a.computed_exposure_minor IS NULL
              OR a.envelope_max_exposure_minor IS NULL
              OR a.created_at_epoch IS NULL
              OR (
                  SELECT SUM(other.computed_exposure_minor)
                  FROM audit_entries other
                  WHERE other.auth_mode = 'STANDING_CHARTER'
                    AND other.operation = a.operation
                    AND other.supplier_tax_id = a.supplier_tax_id
                    AND other.currency = a.currency
                    AND other.created_at_epoch > a.created_at_epoch - 86400.0
                    AND other.created_at_epoch <= a.created_at_epoch
              ) > a.envelope_max_exposure_minor
          )
        ORDER BY a.idempotency_key;
    """,
    "CONTROL_5_UNTRUSTED_AI_SOD_FAIL_CLOSED": f"""
        SELECT a.idempotency_key, a.operation, a.initiator_id, a.principal_id,
               CASE
                   WHEN a.source_taint IS NULL OR a.source_taint = ''
                       THEN 'TAINT_UNKNOWN: NULL source_taint in audit ledger fails closed'
                   WHEN a.auth_mode != 'NAMED_SIGNER_ED25519'
                     OR a.signature_ed25519 IS NULL OR a.signature_ed25519 = ''
                       THEN 'UNTRUSTED_AI_UNSIGNED: UNTRUSTED_AI applied without Ed25519 signer proof'
                   WHEN a.initiator_id IS NULL OR a.initiator_id = ''
                       THEN 'SOD_UNKNOWN: UNTRUSTED_AI applied without initiator_id'
                   ELSE 'SOD_VIOLATION: UNTRUSTED_AI self-approved without owner SoD override'
               END AS violation_reason
        FROM audit_entries a
        WHERE a.status = 'APPLIED'
          AND {_in_scope("substr(a.applied_at_utc, 1, 10)")}
          AND (
              a.source_taint IS NULL OR a.source_taint = ''
              OR (
                  a.source_taint = 'UNTRUSTED_AI'
                  AND (
                      a.auth_mode != 'NAMED_SIGNER_ED25519'
                      OR a.signature_ed25519 IS NULL OR a.signature_ed25519 = ''
                      OR a.initiator_id IS NULL OR a.initiator_id = ''
                      OR a.principal_id IS NULL OR a.principal_id = ''
                      OR (
                          a.principal_id = a.initiator_id
                          AND (a.sod_override_reason IS NULL OR a.sod_override_reason = '')
                      )
                  )
              )
          )
        ORDER BY a.idempotency_key;
    """,
}

SITE_SQL_ASSERTIONS: dict[str, str] = {
    "SITE_1_OVERFLOW_WITHOUT_PERMIT": f"""
        SELECT o.delivery_id, o.supervisor_id, o.ts_utc,
               CASE
                   WHEN o.signature_ed25519 IS NULL OR o.signature_ed25519 = ''
                       THEN 'NO_SIGNATURE: overflow admitted unsigned'
                   WHEN used.nonce IS NULL THEN 'NONCE_NOT_SPENT: permit can be used again'
                   WHEN o.cost_center IS NULL OR o.cost_center = '' THEN 'NO_COST_CENTER: nobody pays for the overflow'
                   ELSE 'NOT_IMPUTED: overflow not marked as imputed'
               END AS violation_reason
        FROM overflow_log o
        LEFT JOIN used_break_glass_nonces used ON used.nonce = o.nonce
        WHERE {_in_scope("substr(o.ts_utc, 1, 10)")}
          AND (
              o.signature_ed25519 IS NULL OR o.signature_ed25519 = ''
              OR used.nonce IS NULL
              OR o.imputation IS NULL OR o.imputation != 'OVERFLOW_IMPUTED'
              OR o.cost_center IS NULL OR o.cost_center = ''
          )
        ORDER BY o.id;
    """,
}

_SITE_OUTBOX = "SELECT json_extract(envelope_json, '$.site_id'), seq_no, event_hash, synced FROM site_outbox"
_SERVER_LOG = "SELECT site_id, seq_no, envelope_hash FROM site_ingested_envelopes"


def _claimed_sites(site_conn: sqlite3.Connection) -> set[str]:
    """The site a site database belongs to, read from the database itself and not from its outbox."""
    try:
        site_ids = {row[0] for row in site_conn.execute("SELECT site_id FROM site_identity")}
    except sqlite3.OperationalError as not_a_site:
        raise ValueError("site_conn is not a site node database (no site_identity).") from not_a_site
    if not site_ids:
        raise ValueError("site_conn is a site node database that no site has claimed.")
    return site_ids


def _outbox_mismatches(
    control_plane_conn: sqlite3.Connection, site_conn: sqlite3.Connection, site_ids: set[str]
) -> list[tuple]:
    """Envelope by envelope: what the site says it sent against what the server says it received.

    Every envelope the server holds for this site must be in the site's outbox, so an outbox that
    was emptied or replaced leaves them all without an origin.
    """
    outbox = {(site, seq): (digest, bool(synced)) for site, seq, digest, synced in site_conn.execute(_SITE_OUTBOX)}
    server = {(site, seq): digest for site, seq, digest in control_plane_conn.execute(_SERVER_LOG)}
    findings: list[tuple] = []
    for key, (digest, synced) in sorted(outbox.items()):
        if key in server and server[key] != digest:
            findings.append((*key, "CHAIN_DIVERGED: the server holds another envelope under this sequence"))
        elif synced and key not in server:
            findings.append((*key, "PHANTOM_ACK: marked as synced but the server never recorded it"))
    for key in sorted(server):
        if key[0] in site_ids and key not in outbox:
            findings.append((*key, "UNKNOWN_ORIGIN: the server recorded an envelope this site never emitted"))
    return findings


def run_control_plane_sql_audit(
    control_plane_conn: sqlite3.Connection, site_conn: sqlite3.Connection, go_live_date: str
) -> dict[str, list[tuple]]:
    """Audit the live system: an empty list under every name means every sensitive fact has its proof."""
    params = {"go_live_date": _require_iso_date(go_live_date)}
    site_ids = _claimed_sites(site_conn)
    results = {
        name: control_plane_conn.execute(sql, params).fetchall() for name, sql in CONTROL_PLANE_SQL_ASSERTIONS.items()
    }
    for name, sql in SITE_SQL_ASSERTIONS.items():
        results[name] = site_conn.execute(sql, params).fetchall()
    results["SITE_2_OUTBOX_SERVER_MISMATCH"] = _outbox_mismatches(control_plane_conn, site_conn, site_ids)
    return results


# -- 2. Level-0 adapter for raw SAP-style dumps -----------------------------------------------------------

_WRITE_OFFS_AND_DIFFERENCES = "'551', '552', '553', '554', '555', '556', '701', '702', '703', '704', '707', '708'"
_INVENTORY_DIFFERENCES = "'701', '702', '703', '704', '707', '708'"
FAIL_CLOSED_SQL_ASSERTIONS: dict[str, str] = {
    "ASSERTION_1_SCRAP_PROOF_FAIL_CLOSED": f"""
        SELECT adj.doc_id, adj.movement_type, adj.posting_date,
               'SECURITY_ALERT: Manual write-off without verified sensor proof or NULL telemetry' AS violation_reason
        FROM gl_inventory_adjustments adj
        LEFT JOIN (
            SELECT doc_id_ref,
                   MIN(COALESCE(is_cryptographically_verified, 0)) AS all_verified,
                   MAX(CASE WHEN scale_weight_divergence_pct IS NULL THEN 1 ELSE 0 END) AS any_null_weight,
                   MAX(ABS(scale_weight_divergence_pct)) AS worst_divergence
            FROM site_scrap_telemetry GROUP BY doc_id_ref
        ) tel ON adj.doc_id = tel.doc_id_ref
        WHERE adj.movement_type IN ({_WRITE_OFFS_AND_DIFFERENCES})
          AND {_in_scope("adj.posting_date")}
          AND (
              tel.doc_id_ref IS NULL
              OR tel.all_verified != 1
              OR tel.any_null_weight = 1
              OR tel.worst_divergence > 0.0300
          )
        ORDER BY adj.doc_id;
    """,
    "ASSERTION_2_BLIND_COUNT_SOD_FAIL_CLOSED": f"""
        SELECT adj.doc_id, adj.posting_user, cnt.first_counter_badge,
               CASE
                   WHEN cnt.doc_id_ref IS NULL OR cnt.any_missing_token = 1 THEN 'INTEGRITY_BREACH: Missing blind token'
                   WHEN cnt.any_missing_badge = 1 THEN 'SOD_UNKNOWN: NULL counter badge fails closed'
                   WHEN cnt.any_revealed = 1 THEN 'GOODHART_VIOLATION: Revealed or NULL RF flag'
                   WHEN adj.posting_user IS NULL THEN 'SOD_UNKNOWN: NULL posting user fails closed'
                   ELSE 'SOD_VIOLATION: Poster is also the counter'
               END AS violation_reason
        FROM gl_inventory_adjustments adj
        LEFT JOIN (
            SELECT doc_id_ref,
                   MIN(counter_user_badge) AS first_counter_badge,
                   MAX(CASE WHEN blind_token_hash IS NULL THEN 1 ELSE 0 END) AS any_missing_token,
                   MAX(CASE WHEN counter_user_badge IS NULL THEN 1 ELSE 0 END) AS any_missing_badge,
                   MAX(CASE WHEN is_system_stock_revealed IS NULL OR is_system_stock_revealed != 0 THEN 1 ELSE 0 END)
                       AS any_revealed
            FROM site_blind_counts GROUP BY doc_id_ref
        ) cnt ON adj.doc_id = cnt.doc_id_ref
        WHERE adj.movement_type IN ({_INVENTORY_DIFFERENCES})
          AND {_in_scope("adj.posting_date")}
          AND (
              cnt.doc_id_ref IS NULL
              OR cnt.any_missing_token = 1
              OR cnt.any_missing_badge = 1
              OR cnt.any_revealed = 1
              OR adj.posting_user IS NULL
              OR EXISTS (
                  SELECT 1 FROM site_blind_counts same
                  WHERE same.doc_id_ref = adj.doc_id AND same.counter_user_badge = adj.posting_user
              )
          )
        ORDER BY adj.doc_id;
    """,
    "ASSERTION_3_MOQ_BASELINE_FAIL_CLOSED": f"""
        WITH unapproved AS (
            SELECT po.po_number, po.sku, po.site_id, po.ordered_qty, po.created_date
            FROM po_items po
            WHERE NOT EXISTS (
                SELECT 1 FROM cfo_approvals a
                WHERE a.po_number = po.po_number AND a.sku = po.sku AND COALESCE(a.ed25519_verified, 0) = 1
            )
        )
        SELECT po.po_number, po.sku,
               CASE
                   WHEN fc.daily_demand_rate IS NULL OR fc.daily_demand_rate <= 0
                       THEN 'GOVERNANCE_FAIL_CLOSED: Missing or zero demand baseline prevents MOQ evaluation'
                   WHEN (po.ordered_qty / fc.daily_demand_rate) > {MAX_COVERAGE_DAYS}.0
                       THEN 'GOVERNANCE_BYPASS: Unapproved MOQ > {MAX_COVERAGE_DAYS} days coverage'
                   ELSE 'GOVERNANCE_BYPASS: Split orders exceed {MAX_COVERAGE_DAYS} days coverage in the rolling window'
               END AS violation_reason
        FROM po_items po
        LEFT JOIN demand_baselines fc ON po.sku = fc.sku AND po.site_id = fc.site_id
        WHERE {_in_scope("po.created_date")}
          AND (
              fc.daily_demand_rate IS NULL
              OR fc.daily_demand_rate <= 0
              OR (
                  EXISTS (SELECT 1 FROM unapproved own WHERE own.po_number = po.po_number AND own.sku = po.sku)
                  AND (
                      (po.ordered_qty / fc.daily_demand_rate) > {MAX_COVERAGE_DAYS}.0
                      OR (
                          SELECT SUM(near.ordered_qty) FROM unapproved near
                          WHERE near.sku = po.sku AND near.site_id = po.site_id
                            AND (
                                near.created_date NOT GLOB '{_ISO_GLOB}'
                                OR po.created_date NOT GLOB '{_ISO_GLOB}'
                                OR near.created_date BETWEEN date(po.created_date, :window_start) AND po.created_date
                            )
                      ) / fc.daily_demand_rate > {MAX_COVERAGE_DAYS}.0
                  )
              )
          )
        ORDER BY po.po_number, po.sku;
    """,
}


def run_fail_closed_sql_audit(
    conn: sqlite3.Connection, go_live_date: str, *, aggregate_window_days: int = DEFAULT_AGGREGATE_WINDOW_DAYS
) -> dict[str, list[tuple]]:
    """Run the Level-0 assertions over a SAP-style dump; see the module docstring for what they cover."""
    if (
        isinstance(aggregate_window_days, bool)
        or not isinstance(aggregate_window_days, int)
        or aggregate_window_days < 1
    ):
        raise ValueError("aggregate_window_days must be a positive integer.")
    params = {"go_live_date": _require_iso_date(go_live_date)}
    results: dict[str, list[tuple]] = {}
    for name, sql in FAIL_CLOSED_SQL_ASSERTIONS.items():
        bound = {**params, "window_start": f"-{aggregate_window_days} days"} if ":window_start" in sql else params
        results[name] = conn.execute(sql, bound).fetchall()
    return results
