"""Emisor de eventos encadenados ``event-envelope/1`` para ``Mesa de Negociación``."""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import re
import sys
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from erp_control_seam.crypto import canonical_hash, canonical_json_bytes  # noqa: E402
from mesa_negociacion.bridge import enrich_with_costura_p2p_findings, prepare_mesa_advisory  # noqa: E402
from mesa_negociacion.contracts import (  # noqa: E402
    AbsorptionEnvelopeInput,
    ExternalCapacityRates,
    MesaAdvisoryPackage,
    assert_no_private_leak,
)

CONTRATO = "event-envelope/1"
GENESIS = "GENESIS"
PRODUCTOR = "mesa-de-negociacion"
FLUJO = "negociacion"
KINDS = ("record", "alert", "proposal", "signature", "execution", "undo")
SIGNED_KINDS = ("signature", "execution", "undo")
ACTOR_TYPES = ("person", "agent", "system")
ACTOR_FIELDS = ("type", "role", "seal")
REQUIRED = (
    "contract",
    "producer",
    "stream",
    "seq",
    "event_id",
    "event_type",
    "kind",
    "actor",
    "objects",
    "summary",
    "occurred_at",
    "recorded_at",
    "payload_sha256",
    "signature_ref",
    "prev_hash",
    "hash",
)
OPTIONAL = ("payload", "attachments")
MAX_SUMMARY = 280
MAX_OBJECTS = 50
MAX_EVENT_ID = 128

_SLUG = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
_EVENT_TYPE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")


def _ensure_no_floats(value: Any, path: str = "$") -> None:
    if isinstance(value, float):
        raise ValueError(f"{path}: flotante no permitido en event-envelope/1 ({value!r})")
    if isinstance(value, Mapping):
        for k, v in value.items():
            _ensure_no_floats(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            _ensure_no_floats(v, f"{path}[{i}]")


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _is_ref(item: Any, second: str, pattern: re.Pattern[str] | None = None) -> bool:
    if not isinstance(item, Mapping) or set(item) != {"type", second}:
        return False
    if not all(isinstance(item[key], str) and item[key] for key in item):
        return False
    return pattern is None or bool(pattern.match(item[second]))


def _valid_utc_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not _UTC.match(value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _utc_str(value: str | datetime) -> str:
    if isinstance(value, datetime):
        dt = (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
        frac = f".{dt.microsecond:06d}" if dt.microsecond else ""
        return f"{dt.strftime('%Y-%m-%dT%H:%M:%S')}{frac}Z"
    if not _valid_utc_timestamp(value):
        raise ValueError(f"Marca de tiempo UTC inválida (RFC 3339 con Z requerido): {value!r}")
    return value


def _resolve_seq(seq: int | None, seq_no: int | None) -> int:
    if seq is not None and seq_no is not None and seq != seq_no:
        raise ValueError(f"seq ({seq}) y seq_no ({seq_no}) no coinciden")
    resolved = seq if seq is not None else (seq_no if seq_no is not None else 1)
    if not _is_count(resolved):
        raise ValueError("seq debe ser entero >= 1")
    return resolved


def _build_objects(sku: str, extra_objects: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    items: list[dict[str, str]] = [{"type": "sku", "id": sku}]
    seen = {("sku", sku)}
    for obj in extra_objects:
        otype = str(obj.get("type", "")).strip()
        oid = str(obj.get("id", "")).strip()
        if not otype or not oid or (otype, oid) in seen:
            continue
        seen.add((otype, oid))
        items.append({"type": otype, "id": oid})
        if len(items) >= MAX_OBJECTS:
            break
    return items


def _build_summary(package: MesaAdvisoryPackage) -> str:
    p2p_codes = [item.code for item in package.costura_findings if item.status == "VIOLATIONS"]
    p2p_note = f" [Costura: {', '.join(p2p_codes)}]" if p2p_codes else ""
    raw = (
        f"Mesa {package.sku}: {package.advisory.band} | "
        f"{package.framework.recommended_mechanism}{p2p_note}."
    )
    compact = " ".join(raw.split())
    if len(compact) <= MAX_SUMMARY:
        return compact
    return compact[: MAX_SUMMARY - 3] + "..."


def _envelope_hash(envelope: Mapping[str, Any]) -> str:
    return canonical_hash({k: v for k, v in envelope.items() if k != "hash"})


def build_advisory_envelope(
    package: MesaAdvisoryPackage,
    *,
    seq: int | None = None,
    seq_no: int | None = None,
    prev_hash: str = GENESIS,
    stream: str = FLUJO,
    event_type: str = "negotiation_advisory_prepared",
    occurred_at: str | datetime | None = None,
    recorded_at: str | datetime | None = None,
    emitted_at_utc: str = "2026-11-25T00:00:00Z",
    extra_objects: Sequence[Mapping[str, str]] = (),
    forbidden_vault_markers: Iterable[str] = (),
) -> dict[str, Any]:
    """Construye y sella un sobre ``event-envelope/1`` sin flotantes ni datos privados."""
    resolved_seq = _resolve_seq(seq, seq_no)
    if not _SLUG.match(stream):
        raise ValueError(f"stream inválido para event-envelope/1: {stream!r}")
    if not _EVENT_TYPE.match(event_type):
        raise ValueError(f"event_type inválido para event-envelope/1: {event_type!r}")
    if resolved_seq == 1 and prev_hash != GENESIS:
        raise ValueError("prev_hash debe ser 'GENESIS' cuando seq == 1")
    if resolved_seq > 1 and not _HEX64.match(prev_hash):
        raise ValueError("prev_hash debe ser hex-64 minúsculas cuando seq > 1")

    occ_utc = _utc_str(occurred_at if occurred_at is not None else emitted_at_utc)
    rec_utc = _utc_str(recorded_at if recorded_at is not None else occ_utc)
    payload = package.to_dict()
    _ensure_no_floats(payload, "$.payload")
    payload_sha256 = canonical_hash(payload)

    seq_suffix = f":{resolved_seq}"
    sku_budget = max(1, MAX_EVENT_ID - len(PRODUCTOR) - 1 - len(seq_suffix))
    event_id = f"{PRODUCTOR}:{package.sku[:sku_budget]}{seq_suffix}"

    body: dict[str, Any] = {
        "contract": CONTRATO,
        "producer": PRODUCTOR,
        "stream": stream,
        "seq": resolved_seq,
        "event_id": event_id,
        "event_type": event_type,
        "kind": "proposal",
        "actor": {"type": "system", "role": "comprador", "seal": None},
        "objects": _build_objects(package.sku, extra_objects),
        "summary": _build_summary(package),
        "occurred_at": occ_utc,
        "recorded_at": rec_utc,
        "payload": payload,
        "payload_sha256": payload_sha256,
        "signature_ref": None,
        "prev_hash": prev_hash,
    }
    _ensure_no_floats(body)
    assert_no_private_leak(body, forbidden_vault_markers)
    sealed = {**body, "hash": canonical_hash(body)}
    problems = _validate_envelope(sealed)
    if problems:
        raise ValueError("; ".join(problems))
    return sealed


def _check_identity(env: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if env["contract"] != CONTRATO:
        errors.append(f"contrato inválido {env['contract']!r}")
    for field, pattern in (("producer", _SLUG), ("stream", _SLUG), ("event_type", _EVENT_TYPE)):
        val = env[field]
        if not isinstance(val, str) or not pattern.match(val):
            errors.append(f"{field} inválido: {val!r}")
    if not _is_count(env["seq"]):
        errors.append(f"seq inválido: {env['seq']!r}")
    event_id = env["event_id"]
    if not isinstance(event_id, str) or not 1 <= len(event_id) <= MAX_EVENT_ID:
        errors.append("event_id debe tener entre 1 y 128 caracteres")
    if env["kind"] not in KINDS:
        errors.append(f"kind inválido: {env['kind']!r}")
    for ts_field in ("occurred_at", "recorded_at"):
        if not _valid_utc_timestamp(env[ts_field]):
            errors.append(f"{ts_field} inválido: {env[ts_field]!r}")
    return errors


def _check_actor(actor: Any) -> list[str]:
    if not isinstance(actor, Mapping):
        return ["actor debe ser objeto con type, role y seal"]
    errors = [f"campo desconocido en actor: {k!r}" for k in sorted(set(actor) - set(ACTOR_FIELDS))]
    errors.extend(f"falta campo en actor: {k!r}" for k in ACTOR_FIELDS if k not in actor)
    if errors:
        return errors
    if actor["type"] not in ACTOR_TYPES:
        errors.append(f"actor.type inválido: {actor['type']!r}")
    if not isinstance(actor["role"], str) or not _SLUG.match(actor["role"]):
        errors.append(f"actor.role inválido: {actor['role']!r}")
    seal_val = actor["seal"]
    if seal_val is not None and (not isinstance(seal_val, str) or not _HEX64.match(seal_val)):
        errors.append("actor.seal debe ser null o hex-64")
    return errors


def _check_content(env: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    summary = env["summary"]
    if not isinstance(summary, str) or not 1 <= len(summary) <= MAX_SUMMARY:
        errors.append(f"summary debe tener 1..{MAX_SUMMARY} caracteres")
    objects = env["objects"]
    if not isinstance(objects, list) or len(objects) > MAX_OBJECTS or not all(_is_ref(o, "id") for o in objects):
        errors.append("objects inválido")
    if "attachments" in env:
        att = env["attachments"]
        if not isinstance(att, list) or not all(_is_ref(a, "sha256", _HEX64) for a in att):
            errors.append("attachments inválido")
    if "payload" in env and not isinstance(env["payload"], Mapping):
        errors.append("payload debe ser un objeto")
    sig_ref = env["signature_ref"]
    if sig_ref is not None and (not isinstance(sig_ref, str) or not sig_ref):
        errors.append("signature_ref debe ser null o texto no vacío")
    if env["kind"] in SIGNED_KINDS and sig_ref is None:
        errors.append(f"{env['kind']} requiere signature_ref")
    return errors


def _check_hashes(env: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    declared = env["payload_sha256"]
    if not isinstance(declared, str) or not _HEX64.match(declared):
        errors.append("payload_sha256 debe ser hex-64")
    elif isinstance(env.get("payload"), Mapping) and declared != canonical_hash(env["payload"]):
        errors.append("payload_sha256 no coincide con payload")
    prev = env["prev_hash"]
    if prev != GENESIS and (not isinstance(prev, str) or not _HEX64.match(prev)):
        errors.append("prev_hash debe ser GENESIS o hex-64")
    elif _is_count(env["seq"]) and (env["seq"] == 1) != (prev == GENESIS):
        errors.append("prev_hash debe ser GENESIS únicamente en seq 1")
    if env["hash"] != _envelope_hash(env):
        errors.append("hash no coincide con el contenido canónico")
    return errors


def _validate_envelope(env: Any) -> list[str]:
    if not isinstance(env, Mapping):
        return ["el sobre no es un objeto JSON"]
    missing = [f"falta campo: {field}" for field in REQUIRED if field not in env]
    if missing:
        return missing
    unknown = [f"campo desconocido: {field}" for field in sorted(set(env) - set(REQUIRED) - set(OPTIONAL))]
    try:
        _ensure_no_floats(env)
    except ValueError as exc:
        return [*unknown, str(exc)]
    return [*unknown, *_check_identity(env), *_check_actor(env["actor"]), *_check_content(env), *_check_hashes(env)]


def verify_envelope_chain(envelopes: Sequence[Mapping[str, Any]]) -> list[str]:
    """Verifica conformidad completa ``event-envelope/1``, orden, encadenamiento y cero flotantes."""
    seen_ids: set[str] = set()
    first: Mapping[str, Any] | None = None
    previous: Mapping[str, Any] | None = None
    for index, env in enumerate(envelopes, start=1):
        problems = _validate_envelope(env)
        if problems:
            return [f"sobre {index}: {p}" for p in problems]
        if first is None:
            first = env
            if env["seq"] != 1:
                return [f"sobre {index}: la cadena inicia en seq {env['seq']}, no en 1"]
        else:
            assert previous is not None
            if (env["producer"], env["stream"]) != (first["producer"], first["stream"]):
                return [f"sobre {index}: origen {env['producer']}/{env['stream']} diverge de la cadena"]
            if env["seq"] != int(previous["seq"]) + 1:
                return [f"sobre {index}: seq={env['seq']!r} != {int(previous['seq']) + 1}"]
            if env["prev_hash"] != previous["hash"]:
                return [f"sobre {index}: prev_hash no coincide con hash del sobre {index - 1}"]
        eid = str(env["event_id"])
        if eid in seen_ids:
            return [f"sobre {index}: event_id repetido {eid!r}"]
        seen_ids.add(eid)
        previous = env
    return []


def build_advisory_stream(
    packages: Sequence[MesaAdvisoryPackage],
    *,
    stream: str = FLUJO,
    occurred_at: str | datetime = "2026-11-29T00:00:00Z",
    forbidden_vault_markers: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Sella en cadena secuencial ``event-envelope/1`` una secuencia de paquetes Mesa."""
    envelopes: list[dict[str, Any]] = []
    prev = GENESIS
    for idx, pkg in enumerate(packages, start=1):
        env = build_advisory_envelope(
            pkg,
            seq=idx,
            prev_hash=prev,
            stream=stream,
            occurred_at=occurred_at,
            recorded_at=occurred_at,
            forbidden_vault_markers=forbidden_vault_markers,
        )
        envelopes.append(env)
        prev = str(env["hash"])
    return envelopes


def write_envelopes_jsonl(path: str | Path, envelopes: Iterable[Mapping[str, Any]]) -> None:
    """Escribe sobres en JSON Lines canónico (UTF-8, sin flotantes)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for env in envelopes:
        _ensure_no_floats(env)
        lines.append(canonical_json_bytes(env).decode("utf-8") + "\n")
    target.write_text("".join(lines), encoding="utf-8", newline="\n")


def emit_sample_mesa_stream(
    salida: str | Path | None = None,
    *,
    occurred_at: str = "2026-11-29T00:00:00Z",
) -> list[dict[str, Any]]:
    """Genera una muestra verificada de Mesa (incluyendo hallazgos P2P de Costura) sin ensuciar el repo."""
    rates = ExternalCapacityRates(
        storage_3pl_m3_day_e6=1_500_000,
        storage_days=20,
        double_freight_per_m3_e6=25_000_000,
        handling_in_out_per_m3_e6=12_000_000,
        insurance_and_shrink_pct=Decimal("0.015"),
        short_term_credit_annual_rate=Decimal("0.18"),
        financing_bridge_days=30,
        overtime_shift_cost_e6=450_000_000,
        staggered_unit_price_e6=9_400_000,
        extra_admin_freight_per_wave_e6=250_000_000,
        planned_staggered_waves=3,
    )
    pkg1 = prepare_mesa_advisory(
        AbsorptionEnvelopeInput(
            sku="SKU-MESA-01",
            kraljic_quadrant="leverage",
            qualified_alternates=3,
            buyer_incentive_scheme="ppv_only",
            negotiated_qty=250,
            baseline_qty=250,
            baseline_unit_price_e6=200_000_000,
            negotiated_unit_price_e6=170_000_000,
            unit_volume_m3=Decimal("0.20"),
            available_volume_m3=Decimal("50.00"),
            used_volume_m3=Decimal("20.00"),
            daily_demand_units=Decimal("10"),
            shelf_life_days=Decimal("30"),
            runway_days=Decimal("15"),
            measured_lead_time_p90_days=Decimal("12"),
            dock_pressure_b=Decimal("0.45"),
            weekly_cash_cap_e6=60_000_000_000,
            committed_weekly_outflow_e6=0,
            unit_margin_e6=3_000_000,
        ),
        rates=rates,
        source_mode="mesa_muestra_fisica",
    )
    inp2 = AbsorptionEnvelopeInput(
        sku="SKU-MESA-02",
        kraljic_quadrant="strategic",
        qualified_alternates=2,
        buyer_incentive_scheme="ppv_only",
        negotiated_qty=120,
        baseline_qty=120,
        baseline_unit_price_e6=15_000_000,
        negotiated_unit_price_e6=14_000_000,
        unit_volume_m3=Decimal("0.15"),
        available_volume_m3=Decimal("40.00"),
        used_volume_m3=Decimal("10.00"),
        daily_demand_units=Decimal("8"),
        shelf_life_days=Decimal("45"),
        runway_days=Decimal("10"),
        measured_lead_time_p90_days=Decimal("14"),
        dock_pressure_b=Decimal("0.55"),
        weekly_cash_cap_e6=10_000_000_000,
        committed_weekly_outflow_e6=500_000_000,
        unit_margin_e6=2_500_000,
    )
    sample_p2p = {
        "P2P_4_SPLIT_ORDERS": {
            "status": "VIOLATIONS",
            "rows": [
                ("po:PO-M-101", "SPLIT_ORDER", "vendor V-ALPHA: 2 POs below 50000 USD minor units"),
                ("po:PO-M-102", "SPLIT_ORDER", "vendor V-ALPHA: 2 POs below 50000 USD minor units"),
            ],
        },
        "P2P_7_PRICE_OVER_AGREEMENT": {
            "status": "VIOLATIONS",
            "rows": [("po:PO-M-103 line:1", "PRICE_OVER_AGREEMENT", "ordered 15.00 USD against agreement 14.00 USD")],
        },
        "P2P_9_APPROVAL_LATENCY": {
            "status": "VIOLATIONS",
            "rows": [("step:S-901", "APPROVAL_LATENCY_EXCEEDED", "APPROVAL_QUEUE (sku SKU-MESA-02): 36.0h > 24h")],
        },
    }
    pkg2 = enrich_with_costura_p2p_findings(inp2, sample_p2p, rates=rates)
    envelopes = build_advisory_stream((pkg1, pkg2), occurred_at=occurred_at)
    errors = verify_envelope_chain(envelopes)
    if errors:
        raise ValueError("; ".join(errors))
    if salida is not None:
        write_envelopes_jsonl(salida, envelopes)
    return envelopes


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Emite flujo event-envelope/1 de Mesa de Negociacion en JSONL.")
    parser.add_argument("--salida", required=True, help="Archivo JSON Lines de salida (ej. mesa.jsonl)")
    parser.add_argument(
        "--occurred-at",
        default="2026-11-29T00:00:00Z",
        help="Marca de tiempo UTC RFC 3339 (ej. 2026-11-29T00:00:00Z)",
    )
    args = parser.parse_args(argv)
    envelopes = emit_sample_mesa_stream(args.salida, occurred_at=args.occurred_at)
    print(f"OK: {len(envelopes)} sobres de {PRODUCTOR}/{FLUJO} en {args.salida}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
