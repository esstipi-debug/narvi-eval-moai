"""Compuerta determinista de salida (egress) para Cerebro en narvi-plataforma (stdlib).

Espejo autónomo del contrato ``nosilo_core.egress_gate`` y los vectores compartidos
``egress_vectors_v1.json`` para garantizar cero fugas de precios, credenciales, bóveda
privada o datos personales antes de llamar a la API externa de Anthropic.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CONTRATO_SOBRE = "event-envelope/1"
GENESIS = "GENESIS"

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_REDACT_MARKER_RE = re.compile(r"^\[REDACTED:[a-z_]+:[A-Z0-9_]+\]$")
_REDACT_INLINE_RE = re.compile(r"\[REDACTED:[a-z_]+:[A-Z0-9_]+\]")
_DIGIT_RE = re.compile(r"\d")
_BASE64_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9+/_-])([A-Za-z0-9+/]{16,}={0,2})(?![A-Za-z0-9+/=_-])")

_CREDENTIAL_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "x-api-key",
        "anthropic_api_key",
        "narvi_anthropic_api_key",
        "authorization",
        "auth_token",
        "secret",
        "password",
        "passwd",
        "private_key",
        "signing_key",
        "webhook_secret",
        "access_token",
        "refresh_token",
    }
)

_VAULT_KEYS: frozenset[str] = frozenset(
    {
        "walk_away_tco_e6",
        "walk_away_tco",
        "batna_supplier_key",
        "batna",
        "switching_cost_e6",
        "switching_cost",
        "minimum_dpo_days",
        "audit_salt_hash",
        "margin_floor_bps",
        "private_vault",
        "reservation_price",
        "precio_reserva",
    }
)

_PRICING_KEYS: frozenset[str] = frozenset(
    {
        "unit_cost",
        "costo_unitario",
        "cost_per_unit",
        "supplier_price",
        "precio_proveedor",
        "landed_per_unit_e6",
        "unit_price",
        "unit_price_e6",
        "negotiated_unit_price_e6",
        "baseline_unit_price_e6",
        "unit_margin_e6",
        "margin",
        "margen",
        "gross_margin",
        "freight_minor",
        "lot_penalty_usd",
    }
)

_PII_KEYS: frozenset[str] = frozenset(
    {
        "rut",
        "dni",
        "tax_id",
        "email",
        "correo",
        "phone",
        "telefono",
        "celular",
        "mobile",
        "bank_account",
        "iban",
        "cuenta_bancaria",
    }
)

_DOLLAR = chr(36)
_CUR = rf"(?:USD|CLP|EUR|UF|\{_DOLLAR})"

_CRED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("CRED_API_KEY_PREFIX", re.compile(r"\b(?:sk-ant-|sk-proj-|sk-live-)[A-Za-z0-9_-]{8,}")),
    ("CRED_GH_TOKEN", re.compile(r"\bghp_[A-Za-z0-9]{16,}")),
    ("CRED_AWS_ACCESS_KEY", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("CRED_BEARER", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("CRED_JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
)

_PRICING_COST_RE = re.compile(
    rf"(?i)\b(?:unit\s+cost|costo\s+unitario|precio\s+unitario|"
    rf"precio\s+(?:de\s+|del\s+)?proveedor|supplier\s+price)\b"
    rf"(?:\s+(?:de|del|proveedor|unitario)){{0,3}}\s*[:=]?\s*"
    rf"(?:{_CUR}\s*\d[\d.,]*|\d[\d.,]*\s*(?:%|USD|CLP|EUR|UF|\{_DOLLAR})|\d[\d.,]*)"
)

_PRICING_MARGIN_RE = re.compile(
    rf"(?i)\b(?:margen(?:\s+(?:bruto|neto|de\s+proveedor))?|gross\s+margin|margin)\b"
    rf"\s*[:=]?\s*"
    rf"(?:{_CUR}\s*\d[\d.,]*|\d[\d.,]*\s*(?:%|USD|CLP|EUR|UF|\{_DOLLAR}))"
)

_CURRENCY_AMOUNT_RE = re.compile(
    rf"(?i)(?:{_CUR}\s*\d[\d.,]*|\b\d[\d.,]*\s*(?:USD|CLP|EUR|UF|pesos|d[oó]lares)\b)"
)

_RUT_LABELED_RE = re.compile(r"(?i)\bRUT\s*[:#]?\s*(\d{1,2}\.?\d{3}\.?\d{3}-[\dkK])(?![A-Za-z0-9])")
_RUT_UNLABELED_RE = re.compile(r"(?<![A-Za-z0-9-])(\d{1,2}\.?\d{3}\.?\d{3}-[\dkK])(?![A-Za-z0-9-])")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_CL_RE = re.compile(r"(?<!\d)\+56\s*9[\s.-]?\d{4}[\s.-]?\d{4}(?!\d)")
_PHONE_LABELED_RE = re.compile(
    r"(?i)\b(?:tel[eé]fono|fono|cel(?:ular)?|whatsapp|phone|mobile)\s*[:#]?\s*\+?[\d\s().-]{8,16}\d"
)

_POLITICAS: dict[str, dict[str, Any]] = {
    "STRICT_DEFAULT": {
        "id": "strict-default",
        "actions": {
            "credentials": "BLOCK",
            "private_vault": "BLOCK",
            "unverified_attachment": "BLOCK",
            "supplier_pricing": "BLOCK",
            "pii": "REDACT",
        },
        "block_currency": False,
    },
    "NO_MONEY_TEXT": {
        "id": "no-money-text",
        "actions": {
            "credentials": "BLOCK",
            "private_vault": "BLOCK",
            "unverified_attachment": "BLOCK",
            "supplier_pricing": "BLOCK",
            "pii": "BLOCK",
        },
        "block_currency": True,
    },
    "PII_REDACT": {
        "id": "pii-redact",
        "actions": {
            "credentials": "BLOCK",
            "private_vault": "BLOCK",
            "unverified_attachment": "BLOCK",
            "supplier_pricing": "BLOCK",
            "pii": "REDACT",
        },
        "block_currency": False,
    },
    "DELIVERABLE_STRICT": {
        "id": "deliverable-strict",
        "actions": {
            "credentials": "BLOCK",
            "private_vault": "BLOCK",
            "unverified_attachment": "BLOCK",
            "supplier_pricing": "BLOCK",
            "pii": "BLOCK",
        },
        "block_currency": False,
    },
}

_ALLOWED_NUM_KEYS: frozenset[str] = frozenset(
    {"sku", "product_id", "quantity", "qty", "lead_time_days", "days_since_last_sale", "max_tokens"}
)
_ACTION_RANK = {"ALLOW": 0, "REDACT": 1, "BLOCK": 2}
_EVENT_SLUG = {"ALLOW": "allowed", "REDACT": "redacted", "BLOCK": "blocked"}


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slug(value: str, fallback: str = "narvi") -> str:
    cleaned = "".join(c if c.isascii() and (c.isalnum() or c == "-") else "-" for c in value.strip().lower())
    cleaned = "-".join(p for p in cleaned.split("-") if p)
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"{fallback}-{cleaned}" if cleaned else fallback
    if len(cleaned) < 2:
        cleaned = f"{cleaned}-0"
    return cleaned[:40].rstrip("-") or fallback


def es_rut_chileno_valido(candidato: str) -> bool:
    """Valida RUT chileno mediante Módulo 11 (serie 2..7)."""
    limpio = re.sub(r"[.\-\s]", "", str(candidato or "")).upper()
    if len(limpio) < 8 or len(limpio) > 9:
        return False
    cuerpo, dv = limpio[:-1], limpio[-1]
    if not cuerpo.isdigit() or cuerpo.strip("0") == "" or dv not in "0123456789K":
        return False
    suma = 0
    mult = 2
    for ch in reversed(cuerpo):
        suma += int(ch) * mult
        mult = 2 if mult == 7 else mult + 1
    resto = 11 - (suma % 11)
    esperado = "0" if resto == 11 else ("K" if resto == 10 else str(resto))
    return dv == esperado


@dataclass(frozen=True)
class HallazgoEgreso:
    regla: str
    clase: str
    accion: str
    ruta: str
    valor_sha256: str
    profundidad: int = 0
    token_redaccion: str | None = None


@dataclass(frozen=True)
class VeredictoEgreso:
    accion: str
    politica_id: str
    proveedor: str
    hallazgos: tuple[HallazgoEgreso, ...]
    payload_sanitizado: Any
    input_sha256: str
    output_sha256: str | None
    clases_bloqueadas: tuple[str, ...]
    clases_redactadas: tuple[str, ...]
    motivos: tuple[str, ...]


class BloqueoEgresoError(PermissionError):
    """Se dispara fail-closed si un pedido hacia Claude viola la compuerta de salida."""

    def __init__(self, veredicto: VeredictoEgreso) -> None:
        self.veredicto = veredicto
        detalle = ", ".join(f"{h.regla}@{h.ruta}[{h.valor_sha256[:12]}]" for h in veredicto.hallazgos[:5])
        super().__init__(
            f"LLM egress blocked by policy={veredicto.politica_id!r} "
            f"target={veredicto.proveedor!r} findings=[{detalle}]"
        )


def _hash_obj(valor: Any) -> str:
    texto = json.dumps(valor, default=lambda o: f"<{type(o).__name__}>", sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return _sha256(texto)


def _es_marcador_redaccion(valor: Any) -> bool:
    return isinstance(valor, str) and bool(_REDACT_MARKER_RE.match(valor))


def _tiene_numero(valor: Any) -> bool:
    if valor is None or isinstance(valor, bool):
        return False
    if isinstance(valor, int):
        return True
    if isinstance(valor, float):
        return math.isfinite(valor)
    if isinstance(valor, str):
        return bool(_DIGIT_RE.search(valor)) and not _es_marcador_redaccion(valor)
    return False


def _crear_hallazgo(
    *,
    regla: str,
    clase: str,
    pol: dict[str, Any],
    ruta: str,
    crudo: str,
    profundidad: int,
    forzar_bloqueo: bool = False,
) -> HallazgoEgreso:
    accion = "BLOCK" if forzar_bloqueo else pol["actions"].get(clase, "BLOCK")
    token = f"[REDACTED:{clase}:{regla}]" if accion == "REDACT" else None
    return HallazgoEgreso(
        regla=regla,
        clase=clase,
        accion=accion,
        ruta=ruta,
        valor_sha256=_sha256(crudo),
        profundidad=profundidad,
        token_redaccion=token,
    )


def _aplicar_redacciones(texto: str, reemplazos: Sequence[tuple[tuple[int, int], str]]) -> str:
    if not reemplazos:
        return texto
    ordenados = sorted(reemplazos, key=lambda x: (x[0][0], -(x[0][1] - x[0][0])))
    out: list[str] = []
    cursor = 0
    for (ini, fin), token in ordenados:
        if ini < cursor:
            continue
        out.append(texto[cursor:ini])
        out.append(token)
        cursor = fin
    out.append(texto[cursor:])
    return "".join(out)


def _decodificar_b64_utf8(token: str) -> str | None:
    if len(token) < 16 or len(token) % 4 != 0:
        return None
    try:
        decodificado = base64.b64decode(token, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError, binascii.Error):
        return None
    if len(decodificado.strip()) < 4 or not all(c.isprintable() or c in "\t\r\n" for c in decodificado):
        return None
    return decodificado


def _coincidencias_texto(
    texto: str,
    *,
    pol: dict[str, Any],
    marcadores: tuple[str, ...],
    solo_esquema: bool,
) -> list[tuple[str, str, str, tuple[int, int]]]:
    hits: list[tuple[str, str, str, tuple[int, int]]] = []
    for regla, pat in _CRED_PATTERNS:
        for m in pat.finditer(texto):
            hits.append((regla, "credentials", m.group(0), m.span()))
    lower = texto.casefold()
    for mk in marcadores:
        if mk and mk.casefold() in lower:
            idx = lower.find(mk.casefold())
            hits.append(("VAULT_FORBIDDEN_MARKER", "private_vault", mk, (idx, idx + len(mk))))
    if solo_esquema:
        return hits
    for m in _PRICING_COST_RE.finditer(texto):
        hits.append(("PRICING_COST_CONTEXT", "supplier_pricing", m.group(0), m.span()))
    for m in _PRICING_MARGIN_RE.finditer(texto):
        hits.append(("PRICING_MARGIN_CONTEXT", "supplier_pricing", m.group(0), m.span()))
    if pol["block_currency"]:
        for m in _CURRENCY_AMOUNT_RE.finditer(texto):
            hits.append(("PRICING_CURRENCY_AMOUNT", "supplier_pricing", m.group(0), m.span()))
    vistas: set[tuple[int, int]] = set()
    for m in _RUT_LABELED_RE.finditer(texto):
        vistas.add(m.span(1))
        hits.append(("PII_CL_RUT_LABELED", "pii", m.group(1), m.span(1)))
    for m in _RUT_UNLABELED_RE.finditer(texto):
        if m.span(1) not in vistas and es_rut_chileno_valido(m.group(1)):
            hits.append(("PII_CL_RUT_MOD11", "pii", m.group(1), m.span(1)))
    for m in _EMAIL_RE.finditer(texto):
        hits.append(("PII_EMAIL", "pii", m.group(0), m.span()))
    for m in _PHONE_CL_RE.finditer(texto):
        hits.append(("PII_PHONE", "pii", m.group(0), m.span()))
    for m in _PHONE_LABELED_RE.finditer(texto):
        hits.append(("PII_PHONE", "pii", m.group(0), m.span()))
    return hits


@dataclass
class _CtxEscaneo:
    pol: dict[str, Any]
    marcadores: tuple[str, ...]
    rutas_esquema: frozenset[str]
    hallazgos: list[HallazgoEgreso]
    pasada2: bool = False
    profundidad_max: int = 3


def _en_esquema(ruta: str, rutas_esquema: frozenset[str]) -> bool:
    return any(ruta == f"$.{r}" or ruta.startswith((f"$.{r}.", f"$.{r}[")) for r in rutas_esquema)


def _escanear_b64(texto: str, *, ruta: str, prof: int, solo_esq: bool, ctx: _CtxEscaneo) -> None:
    for idx, m in enumerate(_BASE64_TOKEN_RE.finditer(texto)):
        dec = _decodificar_b64_utf8(m.group(1))
        if dec is None:
            continue
        if prof >= ctx.profundidad_max:
            if dec.lstrip().startswith(("{", "[")) or _BASE64_TOKEN_RE.search(dec):
                ctx.hallazgos.append(
                    _crear_hallazgo(
                        regla="MAX_DECODE_DEPTH_EXCEEDED",
                        clase="unverified_attachment",
                        pol=ctx.pol,
                        ruta=f"{ruta}#b64[{idx}]",
                        crudo=m.group(1),
                        profundidad=prof,
                        forzar_bloqueo=True,
                    )
                )
            continue
        antes = len(ctx.hallazgos)
        _escanear_nodo(dec, ruta=f"{ruta}#b64[{idx}]", prof=prof + 1, solo_esq=solo_esq, ctx=ctx)
        for pos in range(antes, len(ctx.hallazgos)):
            h = ctx.hallazgos[pos]
            if h.accion != "BLOCK":
                ctx.hallazgos[pos] = HallazgoEgreso(
                    regla=h.regla,
                    clase=h.clase,
                    accion="BLOCK",
                    ruta=h.ruta,
                    valor_sha256=h.valor_sha256,
                    profundidad=h.profundidad,
                )


def _escanear_json_anidado(texto: str, *, ruta: str, prof: int, solo_esq: bool, ctx: _CtxEscaneo) -> tuple[bool, Any]:
    s = texto.strip()
    if not s.startswith(("{", "[")):
        return False, texto
    try:
        parsed = json.loads(s)
    except ValueError:
        return False, texto
    if not isinstance(parsed, (dict, list)):
        return False, texto
    if prof >= ctx.profundidad_max:
        ctx.hallazgos.append(
            _crear_hallazgo(
                regla="MAX_DECODE_DEPTH_EXCEEDED",
                clase="unverified_attachment",
                pol=ctx.pol,
                ruta=f"{ruta}#json",
                crudo=s,
                profundidad=prof,
                forzar_bloqueo=True,
            )
        )
        return True, None
    antes = len(ctx.hallazgos)
    san = _escanear_nodo(parsed, ruta=f"{ruta}#json", prof=prof + 1, solo_esq=solo_esq, ctx=ctx)
    if len(ctx.hallazgos) == antes:
        return True, texto
    return True, json.dumps(san, ensure_ascii=False)


def _escanear_cadena(texto: str, *, ruta: str, prof: int, solo_esq: bool, ctx: _CtxEscaneo) -> str:
    txt_scan = _REDACT_INLINE_RE.sub(" ", texto) if ctx.pasada2 else texto
    matches = _coincidencias_texto(txt_scan, pol=ctx.pol, marcadores=ctx.marcadores, solo_esquema=solo_esq)
    reemplazos: list[tuple[tuple[int, int], str]] = []
    for regla, clase, crudo, span in matches:
        h = _crear_hallazgo(
            regla=regla,
            clase=clase,
            pol=ctx.pol,
            ruta=ruta,
            crudo=crudo,
            profundidad=prof,
            forzar_bloqueo=ctx.pasada2,
        )
        ctx.hallazgos.append(h)
        if h.accion == "REDACT" and h.token_redaccion is not None:
            reemplazos.append((span, h.token_redaccion))
    actual = texto if ctx.pasada2 else _aplicar_redacciones(texto, reemplazos)
    if not ctx.pasada2:
        es_json, json_san = _escanear_json_anidado(actual, ruta=ruta, prof=prof, solo_esq=solo_esq, ctx=ctx)
        if es_json and json_san is not None:
            actual = json_san
        _escanear_b64(txt_scan, ruta=ruta, prof=prof, solo_esq=solo_esq, ctx=ctx)
    return actual


def _clasificar_clave(clave: str, val: Any, *, solo_esq: bool) -> tuple[str, str] | None:
    if clave in _CREDENTIAL_KEYS and val is not None and not _es_marcador_redaccion(val) and str(val).strip():
        return "CRED_KEY", "credentials"
    if clave in _VAULT_KEYS and val is not None and not _es_marcador_redaccion(val):
        return "VAULT_KEY", "private_vault"
    if solo_esq:
        return None
    if clave in _PRICING_KEYS and clave not in _ALLOWED_NUM_KEYS and _tiene_numero(val):
        return "PRICING_KEY", "supplier_pricing"
    if clave in _PII_KEYS and val is not None and not _es_marcador_redaccion(val) and str(val).strip():
        return "PII_KEY", "pii"
    return None


def _escanear_nodo(nodo: Any, *, ruta: str, prof: int, solo_esq: bool, ctx: _CtxEscaneo) -> Any:
    if nodo is None or isinstance(nodo, bool):
        return nodo
    if isinstance(nodo, str):
        return _escanear_cadena(nodo, ruta=ruta, prof=prof, solo_esq=solo_esq, ctx=ctx)
    if isinstance(nodo, (int, float)):
        s = str(nodo)
        for mk in ctx.marcadores:
            if len(mk) >= 4 and mk == s:
                ctx.hallazgos.append(
                    _crear_hallazgo(
                        regla="VAULT_NUMERIC_MARKER",
                        clase="private_vault",
                        pol=ctx.pol,
                        ruta=ruta,
                        crudo=s,
                        profundidad=prof,
                        forzar_bloqueo=True,
                    )
                )
        return nodo
    if isinstance(nodo, Mapping):
        out: dict[Any, Any] = {}
        for k, v in nodo.items():
            sub_ruta = f"{ruta}.{k}"
            sub_esq = solo_esq or _en_esquema(sub_ruta, ctx.rutas_esquema)
            hit = _clasificar_clave(str(k).strip().lower(), v, solo_esq=sub_esq)
            if hit is not None:
                regla, clase = hit
                h = _crear_hallazgo(
                    regla=regla,
                    clase=clase,
                    pol=ctx.pol,
                    ruta=sub_ruta,
                    crudo=repr(v),
                    profundidad=prof,
                    forzar_bloqueo=ctx.pasada2,
                )
                ctx.hallazgos.append(h)
                if h.accion == "REDACT" and h.token_redaccion is not None and not isinstance(v, (Mapping, list, tuple)):
                    out[k] = h.token_redaccion
                    continue
            out[k] = _escanear_nodo(v, ruta=sub_ruta, prof=prof, solo_esq=sub_esq, ctx=ctx)
        return out
    if isinstance(nodo, (list, tuple)):
        return [_escanear_nodo(item, ruta=f"{ruta}[{i}]", prof=prof, solo_esq=solo_esq, ctx=ctx) for i, item in enumerate(nodo)]
    return nodo


def evaluar_egreso(
    payload: Any,
    *,
    politica: str = "NO_MONEY_TEXT",
    marcadores_prohibidos: Iterable[str] = (),
    rutas_esquema: frozenset[str] = frozenset({"output_config", "tools"}),
    proveedor: str = "anthropic",
) -> VeredictoEgreso:
    """Inspecciona, redacta o bloquea una carga saliente sin mutar el objeto original."""
    pol = _POLITICAS.get(politica)
    if pol is None:
        raise ValueError(f"Política de egreso desconocida: {politica!r}")
    marcadores = tuple(str(m).strip() for m in marcadores_prohibidos if str(m).strip())
    in_hash = _hash_obj({"payload": payload})
    hallazgos: list[HallazgoEgreso] = []
    ctx = _CtxEscaneo(pol=pol, marcadores=marcadores, rutas_esquema=rutas_esquema, hallazgos=hallazgos)
    sanitizado = _escanear_nodo(payload, ruta="$", prof=0, solo_esq=False, ctx=ctx)

    accion = "ALLOW"
    for h in hallazgos:
        if _ACTION_RANK[h.accion] > _ACTION_RANK[accion]:
            accion = h.accion

    if accion == "REDACT":
        pasada2: list[HallazgoEgreso] = []
        ctx2 = _CtxEscaneo(pol=pol, marcadores=marcadores, rutas_esquema=rutas_esquema, hallazgos=pasada2, pasada2=True)
        _escanear_nodo(sanitizado, ruta="$", prof=0, solo_esq=False, ctx=ctx2)
        if pasada2:
            hallazgos.append(
                _crear_hallazgo(
                    regla="REDACT_RESIDUAL_DETECTED",
                    clase=pasada2[0].clase,
                    pol=pol,
                    ruta=pasada2[0].ruta,
                    crudo=pasada2[0].valor_sha256,
                    profundidad=0,
                    forzar_bloqueo=True,
                )
            )
            accion = "BLOCK"

    final_payload = None if accion == "BLOCK" else sanitizado
    out_hash = None if accion == "BLOCK" else _hash_obj(final_payload)
    return VeredictoEgreso(
        accion=accion,
        politica_id=pol["id"],
        proveedor=proveedor,
        hallazgos=tuple(hallazgos),
        payload_sanitizado=final_payload,
        input_sha256=in_hash,
        output_sha256=out_hash,
        clases_bloqueadas=tuple(dict.fromkeys(h.clase for h in hallazgos if h.accion == "BLOCK")),
        clases_redactadas=tuple(dict.fromkeys(h.clase for h in hallazgos if h.accion == "REDACT")),
        motivos=tuple(dict.fromkeys(h.regla for h in hallazgos)),
    )


def evaluar_egreso_pedido(pedido: Mapping[str, Any], *, proveedor: str = "anthropic") -> VeredictoEgreso:
    """Evalúa un pedido completo de Cerebro bajo política estricta sin dinero ni PII."""
    return evaluar_egreso(
        pedido,
        politica="NO_MONEY_TEXT",
        rutas_esquema=frozenset({"output_config", "tools"}),
        proveedor=proveedor,
    )


def _canonico(valor: Any) -> bytes:
    return json.dumps(valor, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _ultimo_sobre(archivo: Path) -> dict[str, Any] | None:
    if not archivo.exists():
        return None
    lineas = [ln.strip() for ln in archivo.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lineas:
        return None
    return json.loads(lineas[-1])


def registrar_alerta_egreso(archivo_jsonl: Path, veredicto: VeredictoEgreso) -> dict[str, Any]:
    """Sella y agrega un sobre ``event-envelope/1`` sin flotantes ni secretos crudos."""
    anterior = _ultimo_sobre(archivo_jsonl)
    seq = 1 if anterior is None else int(anterior["seq"]) + 1
    prev_hash = GENESIS if anterior is None else str(anterior["hash"])
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    accion_slug = _EVENT_SLUG[veredicto.accion]

    payload = {
        "policy_id": veredicto.politica_id,
        "provider_target": veredicto.proveedor,
        "action": veredicto.accion,
        "input_sha256": veredicto.input_sha256,
        "output_sha256": veredicto.output_sha256,
        "finding_count": len(veredicto.hallazgos),
        "blocked_classes": list(veredicto.clases_bloqueadas),
        "redacted_classes": list(veredicto.clases_redactadas),
        "reason_codes": list(veredicto.motivos),
        "findings": [
            {
                "rule_id": h.regla,
                "sensitivity_class": h.clase,
                "action": h.accion,
                "field_path": h.ruta,
                "value_sha256": h.valor_sha256,
                "encoding_depth": h.profundidad,
            }
            for h in veredicto.hallazgos
        ],
    }
    sobre: dict[str, Any] = {
        "contract": CONTRATO_SOBRE,
        "producer": "narvi-plataforma",
        "stream": "llm-egress",
        "seq": seq,
        "event_id": (
            f"egress:{_slug(veredicto.politica_id, 'pol')}:{accion_slug}:{seq}:{veredicto.input_sha256[:12]}"
        )[:128],
        "event_type": f"governance.llm_egress.{accion_slug}",
        "kind": "record" if veredicto.accion == "ALLOW" else "alert",
        "actor": {"type": "system", "role": "llm-egress-gate", "seal": None},
        "objects": [
            {"type": "llm_target", "id": veredicto.proveedor},
            {"type": "egress_policy", "id": veredicto.politica_id},
        ],
        "summary": (
            f"LLM egress {veredicto.accion} ({veredicto.politica_id}) -> "
            f"{veredicto.proveedor}: {len(veredicto.hallazgos)} hallazgo(s)"
        )[:280],
        "occurred_at": ts,
        "recorded_at": ts,
        "signature_ref": None,
        "payload": payload,
        "payload_sha256": hashlib.sha256(_canonico(payload)).hexdigest(),
        "prev_hash": prev_hash,
    }
    sobre["hash"] = hashlib.sha256(_canonico({k: v for k, v in sobre.items() if k != "hash"})).hexdigest()

    archivo_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with archivo_jsonl.open("a", encoding="utf-8", newline="\n") as f:
        f.write(_canonico(sobre).decode("utf-8") + "\n")
    return sobre
