"""Capa habilitante de punta a punta, OFFLINE: el modelo propone; el codigo determinista dispone; la
persona nombrada firma.

Fuente: *The Deployment Chasm*, §5.1 (el Edge-Policy Owner calibra bandas de
tolerancia), la fila "4. Commit" de los cuatro niveles de autoridad (lo que pasa directo lo hace bajo
una carta firmada por un ejecutivo, dentro de limites de perdida) y §10.3.3 (condiciones de una
supervision valida: tiempo minimo de inspeccion, evidencia a la vista, veto sin castigo).

Sobre un CSV de muestra (o el tuyo, mismas columnas):

1. propone un punto de pedido por SKU con el motor (``src.safety_stock``);
2. lo que cae en la banda pasa directo al ERP simulado, y el audit cita la carta y la banda;
3. lo que no, espera firma en la cola, con el motivo;
4. una revisora lo abre e intenta firmar antes del tiempo minimo: se rechaza;
5. firma despues, con su nombre: se aplica;
6. otra propuesta se veta, y queda como calibracion;
7. la duena de la banda la ajusta a la baja (se aplica sola) e intenta pasar la carta (se rechaza);
8. se deshace la escritura firmada.

Tiempo simulado (no duerme), ERP simulado en memoria, y los topes son valores de demo: en un cliente
los fija la duena de la banda, no este archivo. Si no hay ``LINCHPIN_APPROVAL_SECRET``, genera uno solo
para este proceso: las firmas son HMAC reales, atadas al contenido. Lo que la demo no tiene es login:
la identidad de la revisora la declara este archivo; en la web la pone el proxy de identidad.

Usage:
    python examples/run_capa_habilitante.py
    python examples/run_capa_habilitante.py --csv mis_skus.csv
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import secrets
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nosilo_core import edge_policy, writeback  # noqa: E402
from nosilo_core.access import PRINCIPAL_HUMAN, Principal  # noqa: E402
from scm_agent.autonomy import (  # noqa: E402
    TIER_T1,
    AutonomyLedger,
    approve_pending_writeback,
    enforce_writeback_tier,
    open_pending_writeback,
    reject_pending,
)
from src.safety_stock import safety_stock  # noqa: E402

SAMPLE_CSV = """sku,demanda_diaria,desvio_diario,lead_time_dias,punto_de_pedido_actual,costo_unitario
TOR-M8,40,8,7,330,0.35
ROD-6204,12,4,10,140,2.10
FIL-AC-90,6,3,14,70,8.50
VAL-ESF-1,3,2,21,40,32.00
"""
COLUMNS = ("sku", "demanda_diaria", "desvio_diario", "lead_time_dias", "punto_de_pedido_actual", "costo_unitario")
SERVICE_LEVEL = 0.95
TARGET = "erp-simulado"
FIELD = "reorder_point"

# Valores de demo, no medidos.
COO, OWNER, REVIEWER = "a.rojas", "m.rios", Principal(id="c.mora", kind=PRINCIPAL_HUMAN)
DEMO_POLICY = {
    "charter": {"charter_id": "C1", "signed_by": COO, "version": 1, "max_loss": 3000, "fields": [FIELD],
                "min_review_seconds": 15, "signers": [REVIEWER.id]},
    "envelopes": {FIELD: {"owner": OWNER, "version": 1, "min_review_seconds": 30,
                          "max_abs_change": None, "max_pct_change": 0.20, "max_loss": 1500}},
}
T0 = datetime(2026, 10, 31, 9, 0, tzinfo=timezone.utc).timestamp()


def _clock(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%H:%M:%S")


def _change_text(cs: writeback.Changeset) -> str:
    return "; ".join(f"{c.entity_id}: {c.before} -> {c.after}" for c in cs.changes)


def read_rows(text: str) -> list[dict]:
    """Las filas del CSV como numeros. ``ValueError`` que dice que falta o que no se pudo leer."""
    reader = csv.DictReader(io.StringIO(text))
    missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise ValueError(f"faltan columnas: {missing} (se esperan {list(COLUMNS)})")
    rows = []
    for line, raw in enumerate(reader, start=2):
        try:
            rows.append({"sku": raw["sku"].strip(), **{c: float(raw[c]) for c in COLUMNS[1:]}})
        except ValueError as exc:
            raise ValueError(f"linea {line}: {exc}") from exc
    return rows


def propose(row: dict) -> int:
    """Punto de pedido = demanda x lead time + stock de seguridad (z95 x desvio x raiz(lead time))."""
    ss = safety_stock(row["desvio_diario"], SERVICE_LEVEL, row["lead_time_dias"]).safety_stock
    return math.ceil(row["demanda_diaria"] * row["lead_time_dias"] + ss)


def run(*, rows: list[dict] | None = None, out=print) -> dict:
    """Corre los ocho pasos e imprime cada uno con ``out``. Devuelve los conteos, para los tests."""
    rows = rows if rows is not None else read_rows(SAMPLE_CSV)
    made_secret = not os.environ.get("LINCHPIN_APPROVAL_SECRET") and not writeback.unsigned_approvals_allowed()
    if made_secret:
        os.environ["LINCHPIN_APPROVAL_SECRET"] = secrets.token_hex(32)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            return _run(rows, Path(tmp) / "politica_de_borde.json", out)
    finally:
        if made_secret:
            os.environ.pop("LINCHPIN_APPROVAL_SECRET", None)


def _run(rows: list[dict], policy_path: Path, out) -> dict:
    policy_path.write_text(json.dumps(DEMO_POLICY), encoding="utf-8")
    policy_store = edge_policy.EdgePolicyStore(policy_path)
    policy = policy_store.policy()
    erp = writeback.InMemoryStore({r["sku"]: {FIELD: int(r["punto_de_pedido_actual"])} for r in rows})
    ledger = AutonomyLedger(":memory:")
    charter, band = policy.charter, policy.envelopes[FIELD]

    out("Capa habilitante -- demo offline (datos de muestra, ERP simulado, tiempo simulado)")
    out("Regla: el modelo propone; el codigo determinista dispone; la persona nombrada firma.")
    out(f"Carta {charter.charter_id} v{charter.version}, firmada por {charter.signed_by} (COO): campos "
        f"{sorted(charter.fields)}, tope de exposicion {charter.max_loss:g} por cambio.")
    out(f"Banda {band.field} v{band.version}, duena {band.owner}: variacion max {band.max_pct_change:.0%}, "
        f"exposicion max {band.max_loss:g}, revision minima {band.min_review_seconds:g} s.")
    out("(valores de demo, no medidos: en un cliente los fija la duena de la banda)")

    out("")
    out("1. Propuestas (punto de pedido = demanda x lead time + z95 x desvio x raiz(lead time))")
    out(f"   {'SKU':<12}{'actual':>8}{'propuesto':>11}{'variacion':>11}{'exposicion':>12}")
    staged = []
    for r in rows:
        current, proposed = int(r["punto_de_pedido_actual"]), propose(r)
        exposure = round(abs(proposed - current) * r["costo_unitario"], 2)
        pct = (proposed - current) / current if current else float("inf")
        edits = {r["sku"]: {FIELD: proposed}}
        cs = writeback.stage(erp, TARGET, edits, risk_tier=writeback.TIER_REVERSIBLE,
                             idempotency_key=writeback.derive_idempotency_key("demo-rop", edits))
        staged.append((r, cs, exposure))
        out(f"   {r['sku']:<12}{current:>8}{proposed:>11}{pct:>11.1%}{exposure:>12.2f}")

    direct, queued = [], []
    for i, (r, cs, exposure) in enumerate(staged):
        evidence = {k: r[k] for k in COLUMNS[1:]}
        outcome = enforce_writeback_tier(erp, cs, TIER_T1, now=T0 + i, ledger=ledger, policy=policy,
                                         exposure=exposure, evidence=evidence)
        (direct if outcome.status == "executed" else queued).append((r, cs))
    pending = {rec.event_id: rec for rec in ledger.list_pending()}

    out("")
    out("2. Pasan directo (dentro de la banda; el audit cita la carta y la banda, no 'auto')")
    authority = {rec.event_id: rec.payload["authority"] for rec in ledger.list_all() if rec.status == "auto_executed"}
    for _, cs in direct:
        out(f"   {_change_text(cs)} | {authority[cs.idempotency_key]}")
    out("")
    out("3. Esperan firma (fuera de la banda)")
    for _, cs in queued:
        rec = pending[cs.idempotency_key]
        out(f"   {_change_text(cs)} | {'; '.join(rec.payload['reasons'])}")
    if len(queued) < 2:
        out("")
        out(f"Para mostrar firma, veto y deshacer hacen falta al menos dos propuestas fuera de la banda; "
            f"con este CSV quedaron {len(queued)}. La demo para aca.")
        ledger.close()
        return {"directo": len(direct), "en_cola": len(queued), "firmado": 0, "vetado": 0,
                "banda_version_final": band.version, "deshecho_ok": False,
                "erp_final": {r["sku"]: erp.read(r["sku"])[FIELD] for r in rows}}

    (signed_row, signed_cs), (vetoed_row, vetoed_cs) = queued[0], queued[1]
    signed_id, vetoed_id = pending[signed_cs.idempotency_key].id, pending[vetoed_cs.idempotency_key].id
    t_open = T0 + 100

    out("")
    out("4. Firma antes de tiempo")
    open_pending_writeback(ledger, signed_id, REVIEWER.id, now=t_open)
    try:
        approve_pending_writeback(ledger, signed_id, erp, signer=REVIEWER, now=t_open + 5)
        out("   ERROR: se acepto una firma antes del tiempo minimo")
    except ValueError as exc:
        out(f"   {REVIEWER.id} abre {signed_row['sku']} a las {_clock(t_open)} e intenta firmar 5 s despues "
            f"-> rechazado: {exc}")

    out("")
    out("5. Firma con nombre")
    signed = approve_pending_writeback(ledger, signed_id, erp, signer=REVIEWER, now=t_open + 31)
    out(f"   {REVIEWER.id} firma 31 s despues de abrir -> {signed.summary.split(':')[0]}: "
        f"{_change_text(signed_cs)}; el ERP ahora dice {erp.read(signed_row['sku'])[FIELD]}")

    out("")
    out("6. Veto (queda como calibracion de la banda, no como falla de quien frena)")
    reason = "proveedor con lead time en revision"
    reject_pending(ledger, vetoed_id, rejected_by=REVIEWER.id, reason=reason, now=t_open + 40)
    out(f"   {vetoed_row['sku']} vetado por {REVIEWER.id}: \"{reason}\"")

    out("")
    out("7. Ajuste de la banda (calibrar es un cambio mas: audit y deshacer)")
    tighten = edge_policy.propose_calibration(policy_store, FIELD, {"max_pct_change": 0.15}, requested_by=OWNER)
    edge_policy.apply_calibration(policy_store, tighten, requested_by=OWNER, now=t_open + 60)
    new_band = policy_store.policy().envelopes[FIELD]
    out(f"   {OWNER} baja la variacion maxima de {band.max_pct_change:.0%} a {new_band.max_pct_change:.0%} "
        f"-> aplicado sin firma: {policy_store.audit_entry(tighten.idempotency_key).approved_by} "
        f"(banda v{new_band.version})")
    try:
        edge_policy.propose_calibration(policy_store, FIELD, {"max_loss": 4000}, requested_by=OWNER)
        out("   ERROR: se acepto una banda mas floja que la carta")
    except ValueError as exc:
        out(f"   {OWNER} intenta subir la exposicion maxima a 4000 -> rechazado: {exc}")

    out("")
    out("8. Deshacer")
    erp.rollback(signed_cs.idempotency_key)
    restored = erp.read(signed_row["sku"])[FIELD]
    out(f"   se deshace la escritura firmada de {signed_row['sku']} -> el ERP vuelve a {restored}")

    final = {r["sku"]: erp.read(r["sku"])[FIELD] for r in rows}
    out("")
    out(f"Resumen: {len(direct)} directo, {len(queued)} a la cola, 1 firmado, 1 vetado, 1 deshecho. "
        f"ERP final: {final}")
    ledger.close()
    return {
        "directo": len(direct),
        "en_cola": len(queued),
        "firmado": 1,
        "vetado": 1,
        "banda_version_final": new_band.version,
        "deshecho_ok": restored == int(signed_row["punto_de_pedido_actual"]),
        "erp_final": final,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--csv", help=f"CSV con columnas {', '.join(COLUMNS)} (por defecto, la muestra)")
    args = parser.parse_args(argv)
    try:
        rows = read_rows(Path(args.csv).read_text(encoding="utf-8") if args.csv else SAMPLE_CSV)
    except (OSError, ValueError) as exc:
        print(f"No se pudo leer el CSV: {exc}", file=sys.stderr)
        return 2
    if len(rows) < 2:
        print("Hacen falta al menos dos SKU para mostrar la cola.", file=sys.stderr)
        return 2
    run(rows=rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
