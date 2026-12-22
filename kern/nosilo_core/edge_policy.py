"""Politica de borde: la banda que calibra su dueno, dentro de la carta que firma un ejecutivo.

Fuente: *The Deployment Chasm*, §5.1 "From Compiler to Edge-Policy Owner" y la fila
"4. Commit" de los cuatro niveles de autoridad. El libro separa dos caminos para escribir en el
sistema del cliente:

- **Clases firmadas:** cada paquete de cambios lleva la firma de una persona nombrada.
- **Clases que pasan directo:** se escriben sin firma por transaccion, bajo una autorizacion
  permanente que firma un ejecutivo nombrado (la carta del dia 0), dentro de limites de perdida.

Este modulo es el segundo camino hecho codigo, y la frontera entre los dos:

``Charter``
    La carta: quien la firmo, que campos pueden pasar directo y el tope de exposicion por paquete.
``Envelope``
    La banda de un campo, que calibra su dueno (el mando medio del libro): tope absoluto, tope
    relativo, tope de exposicion propio y el tiempo minimo de inspeccion para lo que cae afuera.
``evaluate``
    Decide si un ``writeback.Changeset`` pasa directo o va a la cola, y por que. Falla cerrada: una
    politica invalida, un campo sin banda, un valor que no es numero, un riesgo irreversible o una
    exposicion que nadie informo mandan el cambio a la cola, nunca al sistema.
``EdgePolicyStore`` / ``propose_calibration`` / ``apply_calibration``
    Calibrar una banda es un changeset mas: queda en el audit y se deshace. Ajustarla a la baja se
    aplica solo (la direccion segura, como la degradacion T1->T2 de la Regla de Oro 11); aflojarla
    exige la firma de su dueno; pasar la carta no se puede desde aca, porque eso es una carta nueva.

Lo que no hace: no calcula la exposicion (el nucleo no sabe de costos; la informa quien propone el
cambio) y no inventa valores por defecto. Un tope o un tiempo minimo que nadie fijo no existe: sin
banda, el cambio va a la cola.

Puro y solo stdlib, como el resto del nucleo (``tests/test_core_boundary.py``).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from . import writeback
from .governance_limits import InterventionLock

#: ``Changeset.target`` de toda calibracion.
TARGET = "edge-policy"

_UPPER_LIMITS = ("max_abs_change", "max_pct_change", "max_loss", "max_value")
_LOWER_LIMITS = ("min_value", "window_seconds")
_LIMITS = ("max_abs_change", "max_pct_change", "max_loss")
_BOUNDS = ("min_value", "max_value", "window_seconds")
#: Lo que su dueno puede mover. El dueno y el campo no: reasignar una banda es parte de la carta.
_CALIBRATABLE = ("min_review_seconds", *_LIMITS, *_BOUNDS)


@dataclass(frozen=True)
class Charter:
    """La autorizacion permanente que firma un ejecutivo nombrado (la carta del dia 0).

    ``min_review_seconds`` es el piso de inspeccion para todo lo que espera firma, incluido lo que no
    cae en ninguna banda: sin piso, un cambio fuera de toda banda -- el mas riesgoso -- se podria
    firmar al instante. ``signers`` son los ids de quienes pueden firmar lo que espera en la cola;
    vacio = cualquier persona autenticada (``scm_agent.autonomy`` lo deja escrito en el pendiente).

    Con ``signature_ed25519`` y un ``CharterVerifier`` (p.ej. ``src.charter_crypto.Ed25519CharterVerifier``),
    la carta se verifica criptograficamente bajo ``canonical_body()`` y falla cerrada ante
    cualquier alteracion. ``require_sod_for_untrusted_ai`` activa la segregacion de funciones
    (SoD) para operaciones originadas en ``UNTRUSTED_AI``.
    """

    charter_id: str
    signed_by: str
    version: int
    max_loss: float
    fields: frozenset[str]
    min_review_seconds: float = 0.0
    signers: frozenset[str] = frozenset()
    signature_ed25519: str | None = None
    require_sod_for_untrusted_ai: bool = False

    def canonical_body(self) -> dict[str, object]:
        """Representacion canonica determinista para firma y verificacion Ed25519."""
        return {
            "charter_id": self.charter_id,
            "signed_by": self.signed_by,
            "version": self.version,
            "max_loss": float(self.max_loss) if _is_number(self.max_loss) else self.max_loss,
            "fields": sorted(self.fields),
            "min_review_seconds": (
                float(self.min_review_seconds) if _is_number(self.min_review_seconds) else self.min_review_seconds
            ),
            "signers": sorted(self.signers),
            "require_sod_for_untrusted_ai": self.require_sod_for_untrusted_ai,
        }


@runtime_checkable
class CharterVerifier(Protocol):
    """Protocolo de verificacion criptografica de una carta (inyectado desde capa 1)."""

    def verify_charter(self, charter: Charter) -> bool: ...


@runtime_checkable
class SoDVerifier(Protocol):
    """Protocolo de verificacion de segregacion de funciones (SoD) por campo y origen."""

    def check_sod(
        self,
        *,
        charter: Charter,
        field: str,
        source_taint: str,
        initiator_id: str | None,
        approver_id: str,
        override_reason: str | None,
    ) -> str | None: ...


@dataclass(frozen=True)
class Envelope:
    """La banda de un campo. ``max_pct_change`` es una fraccion: 0.15 = 15%."""

    field: str
    owner: str
    version: int
    min_review_seconds: float
    max_abs_change: float | None = None
    max_pct_change: float | None = None
    max_loss: float | None = None
    min_value: float | None = None
    max_value: float | None = None
    window_seconds: float | None = None


@dataclass(frozen=True)
class AppliedChangeRecord:
    """Cambio ya aplicado en el sistema de registro, para medir deriva acumulada en ventana."""

    idempotency_key: str
    entity_id: str
    field: str
    before: object
    after: object
    applied_at: float


@dataclass(frozen=True)
class EdgePolicy:
    charter: Charter
    envelopes: Mapping[str, Envelope]


@dataclass(frozen=True)
class Verdict:
    """Lo que ``evaluate`` decide. ``authority`` solo existe cuando el cambio pasa directo, y es lo
    que el audit registra en lugar de ``"auto"``. ``min_review_seconds`` es el de la banda mas
    exigente que el cambio toca: lo que la cola tiene que hacer esperar a quien revisa."""

    straight_through: bool
    breaches: tuple[str, ...]
    authority: str | None
    min_review_seconds: float


def _is_number(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # un int mas grande que cualquier float
        return False


def _validate_charter(charter: Charter) -> list[str]:
    errors: list[str] = []
    if not str(charter.signed_by).strip():
        errors.append(f"carta {charter.charter_id}: sin firmante")
    if not _is_number(charter.max_loss) or charter.max_loss < 0:
        errors.append(f"carta {charter.charter_id}: max_loss tiene que ser un numero >= 0")
    if not _is_number(charter.min_review_seconds) or charter.min_review_seconds < 0:
        errors.append(f"carta {charter.charter_id}: min_review_seconds tiene que ser un numero >= 0")
    if any(not str(s).strip() for s in charter.signers):
        errors.append(f"carta {charter.charter_id}: firmante vacio en la lista de firmantes")
    if not isinstance(charter.require_sod_for_untrusted_ai, bool):
        errors.append(f"carta {charter.charter_id}: require_sod_for_untrusted_ai tiene que ser booleano")
    return errors


def _validate_envelope(key: str, band: Envelope, charter: Charter) -> list[str]:
    errors: list[str] = []
    name = f"banda {band.field}"
    if key != band.field:
        errors.append(f"{name}: registrada bajo la clave {key!r}")
    if band.field not in charter.fields:
        errors.append(f"{name}: el campo no esta en la carta {charter.charter_id}")
    if not str(band.owner).strip():
        errors.append(f"{name}: sin dueno")
    if not _is_number(band.min_review_seconds) or band.min_review_seconds < 0:
        errors.append(f"{name}: min_review_seconds tiene que ser un numero >= 0")
    for limit in _LIMITS:
        value = getattr(band, limit)
        if value is not None and (not _is_number(value) or value < 0):
            errors.append(f"{name}: {limit} tiene que ser un numero >= 0")
    for bound_name in ("min_value", "max_value"):
        value = getattr(band, bound_name)
        if value is not None and not _is_number(value):
            errors.append(f"{name}: {bound_name} tiene que ser un numero finito")
    if _is_number(band.min_value) and _is_number(band.max_value) and band.min_value > band.max_value:
        errors.append(f"{name}: min_value ({band.min_value:g}) supera max_value ({band.max_value:g})")
    if band.window_seconds is not None and (not _is_number(band.window_seconds) or band.window_seconds <= 0):
        errors.append(f"{name}: window_seconds tiene que ser un numero > 0")
    if _is_number(band.max_loss) and _is_number(charter.max_loss) and band.max_loss > charter.max_loss:
        errors.append(f"{name}: max_loss {band.max_loss:g} supera la carta {charter.charter_id} ({charter.max_loss:g})")
    return errors


def validate_policy(
    policy: EdgePolicy,
    *,
    verifier: CharterVerifier | None = None,
    require_signature: bool = False,
) -> list[str]:
    """Los errores de la politica; vacio = valida. Mismo contrato que ``guided.verify_guided``."""
    errors = _validate_charter(policy.charter)
    if require_signature:
        sig = policy.charter.signature_ed25519
        if not (isinstance(sig, str) and sig.strip()):
            errors.append(f"carta {policy.charter.charter_id}: falta firma Ed25519")
        if verifier is None:
            errors.append(f"carta {policy.charter.charter_id}: falta verificador de firma Ed25519")
    if verifier is not None and not verifier.verify_charter(policy.charter):
        errors.append(f"carta {policy.charter.charter_id}: firma Ed25519 invalida o ausente")
    for key, band in policy.envelopes.items():
        errors.extend(_validate_envelope(key, band, policy.charter))
    return errors


def _change_breaches(where: str, before: Any, after: Any, band: Envelope) -> list[str]:
    if not _is_number(after) or (before is not None and not _is_number(before)):
        return [f"{where}: valor no numerico"]
    if before is None:
        return [f"{where}: sin valor previo para medir el cambio"]
    delta = abs(float(after) - float(before))
    breaches: list[str] = []
    if band.min_value is not None and after < band.min_value:
        breaches.append(f"{where}: valor {after:g} debajo del minimo {band.min_value:g}")
    if band.max_value is not None and after > band.max_value:
        breaches.append(f"{where}: valor {after:g} sobre el maximo {band.max_value:g}")
    if band.max_abs_change is not None and delta > band.max_abs_change:
        breaches.append(f"{where}: cambio {delta:g} supera el tope absoluto {band.max_abs_change:g}")
    if band.max_pct_change is not None:
        if before == 0:
            breaches.append(f"{where}: sin valor previo distinto de cero para medir la variacion")
        elif delta / abs(float(before)) > band.max_pct_change:
            breaches.append(
                f"{where}: variacion {delta / abs(float(before)):.0%} supera el tope {band.max_pct_change:.0%}"
            )
    return breaches


def _window_breaches(
    where: str,
    change: writeback.Change,
    band: Envelope,
    idempotency_key: str,
    history: Sequence[AppliedChangeRecord] | None,
    now: float | None,
) -> list[str]:
    """Controla deriva neta y variacion total acumulada en ``band.window_seconds`` entre changesets."""
    if band.window_seconds is None:
        return []
    if history is None or now is None or not _is_number(now):
        return [f"{where}: sin historial o reloj para evaluar ventana de {band.window_seconds:g} s"]
    now_f = float(now)
    cutoff = now_f - float(band.window_seconds)
    for rec in history:
        if rec.entity_id == change.entity_id and rec.field == change.field and not _is_number(rec.applied_at):
            return [f"{where}: marca de tiempo invalida en historial de ventana"]
    active = sorted(
        (
            r
            for r in history
            if r.entity_id == change.entity_id
            and r.field == change.field
            and r.idempotency_key != idempotency_key
            and cutoff <= float(r.applied_at) <= now_f
        ),
        key=lambda r: float(r.applied_at),
    )
    if not active:
        return []
    if not _is_number(change.before) or not _is_number(change.after):
        return []
    if any(not _is_number(r.before) or not _is_number(r.after) for r in active):
        return [f"{where}: valor no numerico en historial de ventana"]
    baseline = float(active[0].before)
    net_drift = abs(float(change.after) - baseline)
    total_variation = sum(abs(float(r.after) - float(r.before)) for r in active) + abs(
        float(change.after) - float(change.before)
    )
    worst_delta = max(net_drift, total_variation)
    breaches: list[str] = []
    if band.max_abs_change is not None and worst_delta > band.max_abs_change:
        breaches.append(
            f"{where}: deriva acumulada {worst_delta:g} en {band.window_seconds:g}s supera el tope absoluto {band.max_abs_change:g}"
        )
    if band.max_pct_change is not None:
        if baseline == 0:
            breaches.append(f"{where}: sin base distinta de cero en ventana para medir variacion acumulada")
        elif worst_delta / abs(baseline) > band.max_pct_change:
            breaches.append(
                f"{where}: variacion acumulada {worst_delta / abs(baseline):.0%} en {band.window_seconds:g}s supera el tope {band.max_pct_change:.0%}"
            )
    return breaches


def _authority(charter: Charter, touched: Mapping[str, Envelope]) -> str:
    parts = [f"carta {charter.charter_id}@v{charter.version} (firma {charter.signed_by})"]
    parts += [f"banda {b.field}@v{b.version} (dueno {b.owner})" for _, b in sorted(touched.items())]
    return "; ".join(parts)


def _strictest_review(policy: EdgePolicy) -> float:
    """El tiempo minimo mas exigente que la politica declara, contando solo numeros validos: lo que
    espera una politica invalida, que no puede elegir banda."""
    declared = [policy.charter.min_review_seconds, *(b.min_review_seconds for b in policy.envelopes.values())]
    return float(max((v for v in declared if _is_number(v) and v >= 0), default=0.0))


def _is_noop(change: writeback.Change) -> bool:
    # ``Change.is_noop`` usa ==, y 0 == False: un cambio de 0 a False no es "nada".
    return type(change.before) is type(change.after) and change.before == change.after


def evaluate(
    changeset: writeback.Changeset,
    policy: EdgePolicy,
    *,
    exposure: float | None,
    history: Sequence[AppliedChangeRecord] | None = None,
    now: float | None = None,
    verifier: CharterVerifier | None = None,
    require_signature: bool = False,
    sod_verifier: SoDVerifier | None = None,
    source_taint: str | None = None,
    initiator_id: str | None = None,
    approver_id: str | None = None,
    sod_override_reason: str | None = None,
    intervention_locks: Sequence[InterventionLock] | None = None,
) -> Verdict:
    """Pasa directo si y solo si: la politica es valida, el riesgo es reversible, cada cambio cae en
    la banda de su campo, y la exposicion informada no supera el menor de los topes de la carta y de
    las bandas tocadas. Si no, ``breaches`` dice cada motivo -- lo que la cola le muestra a quien
    revisa.

    ``evaluate`` mide contra el ``before`` del changeset. Que ese ``before`` siga siendo lo que dice el
    sistema lo verifica quien aplica (``scm_agent.autonomy``), justo antes de escribir.
    """
    errors = validate_policy(policy, verifier=verifier, require_signature=require_signature)
    if errors:
        return Verdict(False, tuple(f"politica invalida: {e}" for e in errors), None, _strictest_review(policy))

    breaches: list[str] = []
    if changeset.risk_tier != writeback.TIER_REVERSIBLE:
        breaches.append(f"riesgo {changeset.risk_tier}: siempre firma humana")
    touched: dict[str, Envelope] = {}
    seen: set[tuple[str, str]] = set()
    for change in changeset.changes:
        where = f"{change.entity_id}.{change.field}"
        # Tres cambios encadenados de 15% sobre la misma celda son uno de 52%.
        if (change.entity_id, change.field) in seen:
            breaches.append(f"{where}: mas de un cambio sobre el mismo dato en un paquete")
            continue
        seen.add((change.entity_id, change.field))
        if _is_noop(change):
            continue
        band = policy.envelopes.get(change.field)
        if band is None:
            breaches.append(f"{where}: sin banda para el campo")
            continue
        touched[band.field] = band
        breaches.extend(_change_breaches(where, change.before, change.after, band))
        breaches.extend(_window_breaches(where, change, band, changeset.idempotency_key, history, now))

    limit = min([policy.charter.max_loss] + [b.max_loss for b in touched.values() if b.max_loss is not None])
    if exposure is None:
        breaches.append("exposicion no informada: no puede pasar directo")
    elif not _is_number(exposure) or exposure < 0:
        breaches.append(f"exposicion invalida: {exposure!r}")
    elif exposure > limit:
        breaches.append(f"exposicion {exposure:g} supera el limite {limit:g}")

    if sod_verifier is not None:
        sod_fields = sorted({c.field for c in changeset.changes if not _is_noop(c)}) or [""]
        for fld in sod_fields:
            sod_err = sod_verifier.check_sod(
                charter=policy.charter,
                field=fld,
                source_taint=source_taint or "",
                initiator_id=initiator_id,
                approver_id=approver_id or "",
                override_reason=sod_override_reason,
            )
            if sod_err and sod_err not in breaches:
                breaches.append(sod_err)
    elif policy.charter.require_sod_for_untrusted_ai and str(source_taint or "").strip().upper() == "UNTRUSTED_AI":
        breaches.append("SOD_REQUIRED: UNTRUSTED_AI requiere verificacion SoD y aprobacion independiente")

    _append_intervention_lock_breaches(breaches, changeset, intervention_locks, now)

    floor = policy.charter.min_review_seconds
    min_review = float(max([floor, *(b.min_review_seconds for b in touched.values())]))
    if breaches:
        return Verdict(False, tuple(breaches), None, min_review)
    return Verdict(True, (), _authority(policy.charter, touched), min_review)


def _append_intervention_lock_breaches(
    breaches: list[str],
    changeset: writeback.Changeset,
    intervention_locks: Sequence[InterventionLock] | None,
    now: float | None,
) -> None:
    if not intervention_locks:
        return
    lock_now = int(now) if (now is not None and _is_number(now) and now >= 0) else None
    for change in changeset.changes:
        if _is_noop(change):
            continue
        where = f"{change.entity_id}.{change.field}"
        for lock in intervention_locks:
            if lock.is_active(lock_now) and lock.matches(changeset.target, change.entity_id, change.field):
                msg = f"INTERVENTION_LOCK_ACTIVE: {where} bloqueado por {lock.lock_id} ({lock.reason_code})"
                if msg not in breaches:
                    breaches.append(msg)


def tightens(current: Envelope, proposed: Envelope) -> bool:
    """Si ``proposed`` no afloja nada de ``current``: ningun tope mas alto, ninguno quitado (``None``
    es sin tope, lo mas flojo posible), y el tiempo minimo de inspeccion no baja. Cambiar de dueno o
    de campo no es un ajuste: es otra banda."""
    if (proposed.field, proposed.owner) != (current.field, current.owner):
        return False
    if proposed.min_review_seconds < current.min_review_seconds:
        return False
    for limit in _UPPER_LIMITS:
        now_value, new_value = getattr(current, limit), getattr(proposed, limit)
        if new_value is None:
            if now_value is not None:
                return False
        elif now_value is not None and new_value > now_value:
            return False
    for limit in _LOWER_LIMITS:
        now_value, new_value = getattr(current, limit), getattr(proposed, limit)
        if new_value is None:
            if now_value is not None:
                return False
        elif now_value is not None and new_value < now_value:
            return False
    return True


# ---- persistencia: un JSON que se lee, se calibra y se deshace ---------------------


def _number_or_none(value: object, where: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{where}: se esperaba un numero, llego {value!r}")
    return float(value)


def _integer(value: object, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{where}: se esperaba un entero, llego {value!r}")
    return value


def _text(value: object, where: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{where}: se esperaba texto, llego {value!r}")
    return value


def _policy_from_doc(doc: dict[str, Any]) -> EdgePolicy:
    c = doc["charter"]
    max_loss = _number_or_none(c["max_loss"], "charter.max_loss")
    min_review = _number_or_none(c["min_review_seconds"], "charter.min_review_seconds")
    if max_loss is None or min_review is None:
        raise ValueError("charter.max_loss y charter.min_review_seconds son obligatorios")
    sig_raw = c.get("signature_ed25519")
    signature_ed25519 = _text(sig_raw, "charter.signature_ed25519") if sig_raw is not None else None
    sod_raw = c.get("require_sod_for_untrusted_ai", False)
    if not isinstance(sod_raw, bool):
        raise TypeError(f"charter.require_sod_for_untrusted_ai: se esperaba booleano, llego {sod_raw!r}")
    charter = Charter(
        charter_id=_text(c["charter_id"], "charter_id"),
        signed_by=_text(c["signed_by"], "signed_by"),
        version=_integer(c["version"], "charter.version"),
        max_loss=max_loss,
        fields=frozenset(_text(f, "charter.fields") for f in c["fields"]),
        # Obligatorio: el piso de inspeccion lo declara el ejecutivo, aunque sea 0.
        min_review_seconds=min_review,
        signers=frozenset(_text(s, "charter.signers") for s in c.get("signers", ())),
        signature_ed25519=signature_ed25519,
        require_sod_for_untrusted_ai=sod_raw,
    )
    envelopes = {}
    for name, band in doc["envelopes"].items():
        band_review = _number_or_none(band["min_review_seconds"], f"{name}.min_review_seconds")
        if band_review is None:
            raise ValueError(f"{name}.min_review_seconds es obligatorio")
        envelopes[name] = Envelope(
            field=_text(name, "banda"),
            owner=_text(band["owner"], f"{name}.owner"),
            version=_integer(band["version"], f"{name}.version"),
            min_review_seconds=band_review,
            **{fld: _number_or_none(band.get(fld), f"{name}.{fld}") for fld in (*_LIMITS, *_BOUNDS)},
        )
    return EdgePolicy(charter=charter, envelopes=envelopes)


def load_policy(path: str | Path, *, required: bool = False) -> EdgePolicy | None:
    """La politica guardada en ``path``. Archivo ausente = ``None`` (sin gobierno, como un
    ``PolicyEngine`` sin reglas), salvo con ``required=True``: ahi es ``FileNotFoundError``, para que
    una ruta mal configurada no apague las bandas en silencio. Archivo roto o incompleto =
    ``ValueError``: una politica que no se puede leer no es una politica vacia."""
    p = Path(path)
    if not p.exists():
        if required:
            raise FileNotFoundError(f"no hay politica de borde en {p}")
        return None
    try:
        return _policy_from_doc(json.loads(p.read_text(encoding="utf-8")))
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"politica de borde invalida en {p}: {exc}") from exc


class EdgePolicyStore:
    """Las bandas de un archivo de politica como sistema de registro de ``writeback``: la misma
    superficie read/applied_keys/claim/release/commit/rollback que ``writeback.InMemoryStore``.

    ``entity_id`` es el campo de la banda (``"reorder_point"``) y ``field`` el atributo que cambia
    (``"max_pct_change"``). La carta no se toca desde aca. Cada escritura es atomica: archivo
    temporal en la misma carpeta y ``os.replace``.
    """

    def __init__(self, path: str | Path, *, ledger: object | None = None) -> None:
        self._path = Path(path)
        self._audit = writeback.AuditBookkeeping(ledger)
        self._lock = threading.RLock()

    def _file_sha256(self) -> str:
        return hashlib.sha256(self._path.read_bytes()).hexdigest()

    def policy(self) -> EdgePolicy | None:
        return load_policy(self._path)

    def _doc(self) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads(self._path.read_text(encoding="utf-8"))
        return loaded

    def read(self, entity_id: str) -> dict[str, Any]:
        with self._lock:
            if not self._path.exists():
                return {}
            return dict(self._doc().get("envelopes", {}).get(entity_id) or {})

    def applied_keys(self) -> set[str]:
        return self._audit.applied_keys()

    def claim_fenced(self, idempotency_key: str, *, now: float | None = None) -> int | None:
        return self._audit.claim_fenced(idempotency_key, now=now)

    def claim(self, idempotency_key: str, *, now: float | None = None) -> bool:
        return self._audit.claim(idempotency_key, now=now)

    def claim_token(self, idempotency_key: str) -> int | None:
        return self._audit.claim_token(idempotency_key)

    def release_fenced(self, idempotency_key: str, fencing_token: int) -> bool:
        return self._audit.release_fenced(idempotency_key, fencing_token)

    def release(self, idempotency_key: str) -> None:
        self._audit.release(idempotency_key)

    def nonce_used(self, nonce: str) -> bool:
        return self._audit.nonce_used(nonce)

    def audit_entry(self, idempotency_key: str) -> writeback.AuditEntry | None:
        return self._audit.get(idempotency_key)

    def commit(
        self,
        changeset: writeback.Changeset,
        approved_by: str,
        *,
        fencing_token: int | None = None,
        consume_nonce: tuple[str, float] | None = None,
    ) -> writeback.AuditEntry:
        # Defensa propia: este store solo escribe lo que una calibracion mueve. El dueno, el campo
        # o la carta no se cambian con un changeset, venga de donde venga.
        foreign = sorted({c.field for c in changeset.changes} - {*_CALIBRATABLE, "version"})
        if foreign:
            raise ValueError(f"eso no se calibra: {foreign}")
        with self._lock:
            self._audit.preflight_commit(
                changeset.idempotency_key,
                fencing_token=fencing_token,
                consume_nonce=consume_nonce,
            )
            expected_sha = self._file_sha256()
            doc = self._doc()
            envelopes = doc.setdefault("envelopes", {})
            restore = writeback.assert_cas_before(
                changeset,
                lambda eid: dict(envelopes.get(eid) or {}),
                none_is_absent=True,
            )
            applied_vals = tuple((c.entity_id, c.field, c.after) for c in changeset.changes)
            for c in changeset.changes:
                band = envelopes.setdefault(c.entity_id, {})
                band[c.field] = c.after
            self._write(doc, expected_sha256=expected_sha, stale_exc=writeback.StaleChangeset)
            entry = writeback.AuditEntry(
                changeset.idempotency_key,
                changeset.target,
                approved_by,
                restore,
                applied=applied_vals,
            )
            self._audit.finalize_commit(entry, fencing_token=fencing_token, consume_nonce=consume_nonce)
            return entry

    def rollback(self, idempotency_key: str, *, force: bool = False) -> None:
        with self._lock:
            entry = self._audit.get(idempotency_key)
            if entry is None:
                raise KeyError(idempotency_key)
            expected_sha = self._file_sha256()
            doc = self._doc()
            envelopes = doc.setdefault("envelopes", {})
            writeback.assert_cas_rollback(
                entry,
                lambda eid: dict(envelopes.get(eid) or {}),
                force=force,
                none_is_absent=True,
            )
            for entity_id, fld, original in entry.restore:
                band = envelopes.setdefault(entity_id, {})
                if original is writeback.ABSENT:
                    band.pop(fld, None)
                else:
                    band[fld] = original
                if not band:
                    envelopes.pop(entity_id, None)
            self._write(doc, expected_sha256=expected_sha, stale_exc=writeback.RollbackConflict)
            self._audit.forget(idempotency_key)

    def _write(
        self,
        doc: dict[str, Any],
        *,
        expected_sha256: str | None = None,
        stale_exc: type[writeback.WritebackRefused] = writeback.StaleChangeset,
    ) -> None:
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=f".{self._path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
            if expected_sha256 is not None and self._file_sha256() != expected_sha256:
                raise stale_exc(f"{self._path.name} modified concurrently before atomic replace")
            os.replace(tmp, self._path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def _current_band(store: EdgePolicyStore, field_name: str) -> tuple[EdgePolicy, Envelope]:
    policy = store.policy()
    if policy is None:
        raise ValueError("no hay politica de borde: primero hacen falta la carta y sus bandas")
    band = policy.envelopes.get(field_name)
    if band is None:
        raise ValueError(f"no hay banda para el campo {field_name}: crearla es parte de la carta")
    return policy, band


def propose_calibration(
    store: EdgePolicyStore, field_name: str, new_values: Mapping[str, Any], *, requested_by: str
) -> writeback.Changeset:
    """El changeset que mueve la banda de ``field_name`` a ``new_values`` y sube su version.

    ``ValueError`` si quien pide no es el dueno, si toca algo que no se calibra, o si la banda
    resultante no cabe en la carta. No escribe: es un ``writeback.stage``.
    """
    policy, current = _current_band(store, field_name)
    if requested_by != current.owner:
        raise ValueError(f"solo el dueno de la banda ({current.owner}) la calibra; lo pidio {requested_by!r}")
    unknown = sorted(set(new_values) - set(_CALIBRATABLE))
    if unknown:
        raise ValueError(f"eso no se calibra: {unknown} (se calibran {list(_CALIBRATABLE)})")
    kwargs: dict[str, Any] = dict(new_values)
    kwargs["version"] = current.version + 1
    proposed = replace(current, **kwargs)
    errors = validate_policy(replace(policy, envelopes={**policy.envelopes, field_name: proposed}))
    if errors:
        raise ValueError(f"la calibracion no cabe en la carta {policy.charter.charter_id}: " + "; ".join(errors))
    edits = {field_name: {**dict(new_values), "version": proposed.version}}
    return writeback.stage(
        store, TARGET, edits, risk_tier=writeback.TIER_REVERSIBLE,
        idempotency_key=writeback.derive_idempotency_key(f"{TARGET}-{field_name}", edits),
    )


def apply_calibration(
    store: EdgePolicyStore,
    changeset: writeback.Changeset,
    *,
    requested_by: str,
    approval: writeback.Approval | None = None,
    now: float | None = None,
) -> writeback.ApplyResult:
    """Aplica una calibracion de ``propose_calibration``.

    Ajuste a la baja: se aplica solo y el audit dice ``"ajuste a la baja por <dueno>"``. Cualquier
    otra cosa necesita ``approval`` firmada por el dueno; sin ella ``writeback.apply`` la rechaza.
    Una banda que cambio desde la propuesta tambien se rechaza: se vuelve a proponer.
    """
    if changeset.target != TARGET:
        raise ValueError(f"no es una calibracion de politica de borde (target={changeset.target!r})")
    # Con riesgo "read", writeback.apply no pide aprobacion: una calibracion armada a mano con ese
    # riesgo aflojaria la banda sin firma.
    if changeset.risk_tier != writeback.TIER_REVERSIBLE:
        raise ValueError(f"una calibracion es reversible, no {changeset.risk_tier!r}")
    names = {c.entity_id for c in changeset.changes}
    if len(names) != 1:
        raise ValueError(f"una calibracion toca una sola banda; esta toca {sorted(names)}")
    (field_name,) = names
    _, current = _current_band(store, field_name)
    if requested_by != current.owner:
        raise ValueError(f"solo el dueno de la banda ({current.owner}) la calibra; lo pidio {requested_by!r}")
    for c in changeset.changes:
        if c.field not in (*_CALIBRATABLE, "version"):
            raise ValueError(f"eso no se calibra: {c.field!r}")
        if c.before != getattr(current, c.field):
            raise ValueError(f"la banda {field_name} cambio desde la propuesta ({c.field}); hay que volver a proponer")
    patch: dict[str, Any] = {c.field: c.after for c in changeset.changes}
    proposed = replace(current, **patch)
    # Se vuelve a validar aca, no solo al proponer: un changeset armado a mano (o con NaN, que
    # ``tightens`` no ve como aflojar) no pasa por propose_calibration.
    policy = store.policy()
    if policy is None:
        raise ValueError("no hay politica de borde: primero hacen falta la carta y sus bandas")
    errors = validate_policy(replace(policy, envelopes={**policy.envelopes, field_name: proposed}))
    if errors:
        raise ValueError(f"la calibracion no cabe en la carta {policy.charter.charter_id}: " + "; ".join(errors))

    if tightens(current, proposed):
        return writeback.apply(
            store, changeset, now=now, auto_apply_reversible=True, authorized_by=f"ajuste a la baja por {requested_by}"
        )
    if approval is None:
        raise writeback.WritebackRefused(
            f"aflojar la banda {field_name} exige la firma de su dueno ({current.owner})"
        )
    if approval.approved_by != current.owner:
        raise ValueError(
            f"aflojar la banda {field_name}: la firma tiene que ser del dueno ({current.owner}), "
            f"no de {approval.approved_by!r}"
        )
    return writeback.apply(store, changeset, approval=approval, now=now)
