"""Import-case engine: one shipment graph, many document projections (capability wedge).

Unifies fields extracted from logistics documents (invoice, packing list, B/L, ...)
into a single ``ImportCase``. Conflicts stay first-class — the engine never silently
picks a winner on quantity, weight, value, Incoterm, or origin. Deterministic
intra- and cross-document checks enforce:
  - physical conservation (net_weight <= gross_weight, carton dims vs CBM scale);
  - vertical invoice/packing-list line-item reconciliation;
  - N:1 cardinality (multiple commercial invoices under one B/L);
  - HS 6-digit FTA/TLC semantics vs. 8-digit Chilean tariff;
  - Chile DIN Anexo 18 SNA 2% theoretical insurance rule & CIF/AV/IVA projection;
  - OCR placeholder rejection + check digits (ISO 6346, IATA AWB, Chilean RUT Mod-11);
  - ``UNTRUSTED_AI`` taint promotion gate (requires independent cross-doc or check-digit proof).

Pure functions. No I/O, no LLM. Reference: ICC Incoterms 2020; Ellram TCO; WCO
idea of one data set, many views; SNA Chile Compendio de Normas Aduaneras Anexo 18.
Filing remains a licensed-broker HANDOFF.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Iterable

from src.doc_identifiers import identifier_fault, is_placeholder_garbage
from src.voice.doc_schemas import DOC_TYPES, get_doc_schema, required_fields

# Canonical keys that should agree across documents. Values are source-field names
# looked up on each extraction (first hit wins as the candidate for that doc).
_CROSSWALK: dict[str, tuple[str, ...]] = {
    "incoterm": ("incoterm",),
    "gross_weight": ("gross_weight",),
    "net_weight": ("net_weight",),
    "total_cbm": ("total_cbm", "cbm", "volume_m3"),
    "country_of_origin": ("country_of_origin",),
    "hs_code": ("hs_code", "hts_code"),
    "bl_no": ("bl_no", "bl_or_awb_no"),
    "awb_no": ("awb_no",),
    "container_no": ("container_no",),
    "total_qty": ("total_qty", "qty"),
    "total_value": ("total_value", "entered_value"),
    "currency": ("currency",),
    "freight": ("freight",),
    "insurance": ("insurance",),
    "shipper": ("shipper", "seller", "exporter"),
    "consignee": ("consignee", "buyer", "importer_of_record"),
    "rut_importador": ("rut_importador", "importer_rut", "tax_id"),
    "invoice_no": ("invoice_no",),
    "carton_count": ("carton_count", "packages"),
    "pol": ("pol", "origin_airport", "origin"),
    "pod": ("pod", "destination_airport", "destination", "port_of_entry"),
    "eta": ("eta",),
    "discharge_date": ("discharge_date",),
    "last_free_day": ("last_free_day", "lfd"),
    "chargeable_weight": ("chargeable_weight",),
    "origin_criterion": ("origin_criterion",),
    "dolar_aduanero": ("dolar_aduanero", "customs_fx_rate"),
}

# Chile import pack: canonical key -> official-ish label (not a live SICEX form).
CHILE_DIN_PACK: tuple[tuple[str, str], ...] = (
    ("consignee", "importador"),
    ("shipper", "exportador"),
    ("incoterm", "incoterm"),
    ("country_of_origin", "pais_origen"),
    ("hs_code", "partida_arancelaria_propuesta"),
    ("total_value", "valor"),
    ("currency", "moneda"),
    ("total_qty", "cantidad"),
    ("carton_count", "bultos"),
    ("gross_weight", "peso_bruto"),
    ("bl_no", "conocimiento_embarque"),
    ("awb_no", "guia_aerea"),
    ("container_no", "contenedor"),
    ("invoice_no", "factura_comercial"),
    ("pol", "puerto_embarque"),
    ("pod", "puerto_destino"),
    ("rut_importador", "rut_importador"),
    ("net_weight", "peso_neto"),
    ("total_cbm", "volumen_cbm"),
    ("freight", "flete_internacional"),
    ("insurance", "seguro"),
    ("cif_value", "valor_cif"),
    ("ad_valorem_est", "ad_valorem_estimado"),
    ("iva_aduanero_est", "iva_aduanero_estimado"),
    ("last_free_day", "last_free_day"),
    ("dolar_aduanero", "dolar_aduanero"),
)

_CHILE_CORE_DOCS = frozenset({"commercial_invoice", "packing_list"})
_TRANSPORT_DOCS = frozenset({"bill_of_lading", "air_waybill"})
_CIF_NEEDS_INSURANCE_INCOTERMS = frozenset({"EXW", "FCA", "FOB", "FAS"})

REGIME_CHILE_IMPORT = "chile_import"

# A number whose decimal convention cannot be recovered from the text alone gets
# this token prefix. The comparison token is the only thing that decides whether
# documents conflict, so an unreadable number must never produce a silent tie.
_AMBIGUOUS = "~ambiguous~"
_NUMERIC = re.compile(r"^([+-]?)(\d[\d.,]*)$")
_NON_FINITE = re.compile(r"^[+-]?(nan|inf(inity)?)$", re.IGNORECASE)
_PLAIN_NUM = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_DIMS_RE = re.compile(
    r"^\s*(\d+(?:[.,]\d+)?)\s*[xX×*]\s*(\d+(?:[.,]\d+)?)\s*[xX×*]\s*(\d+(?:[.,]\d+)?)\s*(mm|cm|m|in|inch|inches)?\s*$",
    re.IGNORECASE,
)

REASON_MISMATCH = "documents state different values for the same fact"
REASON_AMBIGUOUS = (
    "number format is ambiguous: a decimal comma cannot be told from a thousands "
    "separator ('1.234' is 1234 in Chile, 1.234 in the US) - confirm with the issuer"
)
REASON_BAD_IDENTIFIER = "identifier fails its own standard:"
REASON_PLACEHOLDER = "OCR/extraction placeholder value rejected"

_SCALE_RATIOS = (
    Decimal("100"),
    Decimal("1000"),
    Decimal("1000000"),
    Decimal("16.387064"),
    Decimal("0.01"),
    Decimal("0.001"),
    Decimal("0.000001"),
    Decimal("0.0610237"),
)


@dataclass(frozen=True)
class DocumentSlice:
    """One document's extracted fields (already schema-cleaned by the caller)."""

    doc_type: str
    fields: dict
    source: str = ""
    taint: str = "MANUAL"
    source_sha256: str = ""
    citations: dict[str, str] = field(default_factory=dict)
    extraction_mode: str = "manual_json"


@dataclass(frozen=True)
class Conflict:
    """The same canonical fact cannot be settled from the documents alone."""

    field: str
    values: tuple[tuple[str, str], ...]  # (doc_type_or_source, raw_value)
    reason: str = ""
    code: str = ""


@dataclass(frozen=True)
class MissingItem:
    kind: str  # "document" | "field"
    name: str
    detail: str


@dataclass(frozen=True)
class PackRow:
    canonical: str
    label: str
    value: str
    sources: tuple[str, ...]
    contested: bool
    taint: str = "MANUAL"
    citation: str = ""


@dataclass(frozen=True)
class ImportCase:
    regime: str
    documents: tuple[DocumentSlice, ...]
    unified: dict[str, str]
    sources: dict[str, tuple[str, ...]]
    conflicts: tuple[Conflict, ...]
    missing: tuple[MissingItem, ...]
    pack: tuple[PackRow, ...]
    n_documents: int
    n_conflicts: int
    n_missing: int
    copy_reduction_pct: float  # 5 of 6 docs projected => ~83 when core set present
    summary: str
    taint_status: str = "MANUAL"
    advisories: tuple[str, ...] = ()
    line_items: tuple[dict, ...] = ()
    verified_by_field: dict[str, str] = field(default_factory=dict)

    @property
    def complete_enough(self) -> bool:
        return not any(m.kind == "document" for m in self.missing)


def _grouped(parts: list[str]) -> bool:
    """True when parts read as thousands groups: 1-3 digits, then blocks of 3."""
    return (
        len(parts) > 1
        and all(p.isdigit() for p in parts)
        and 1 <= len(parts[0]) <= 3
        and all(len(p) == 3 for p in parts[1:])
    )


def _decimal_token(text: str) -> str | None:
    """Token for a plain ``123.45`` string, or None when it is not usable."""
    number = float(text)
    if not math.isfinite(number):  # NaN/overflow is not a fact
        return None
    return f"{number:.6f}".rstrip("0").rstrip(".")


def _number_token(text: str) -> str | None:
    """Comparison token for a numeric string, or None when it is not a number.

    Both conventions are read, never assumed. With both separators present the
    LAST one is the decimal mark under either convention; a repeated separator
    can only be thousands grouping. What neither convention settles ('1.234' is
    1234 in Chile and 1.234 in the US) returns an ``_AMBIGUOUS`` token rather
    than a number, so it can never tie with a value that IS determined.
    """
    match = _NUMERIC.match(text.replace(" ", ""))
    if match is None:
        return None
    sign, body = match.groups()
    dots, commas = body.count("."), body.count(",")
    if not dots and not commas:
        return _decimal_token(sign + body)
    if dots and commas:
        decimal = "." if body.rfind(".") > body.rfind(",") else ","
        thousands = "," if decimal == "." else "."
        head, _, tail = body.rpartition(decimal)
        if not tail.isdigit() or not _grouped(head.split(thousands)):
            return None  # a grouping neither convention writes: compare as text
        return _decimal_token(sign + head.replace(thousands, "") + "." + tail)
    separator = "." if dots else ","
    parts = body.split(separator)
    if len(parts) > 2:
        return _decimal_token(sign + body.replace(separator, "")) if _grouped(parts) else None
    head, tail = parts
    if len(tail) == 3 and len(head) <= 3 and not head.startswith("0"):
        return _AMBIGUOUS + sign + body  # '1.234' / '12,500': both readings legal
    return _decimal_token(sign + head + "." + tail)


def _norm_token(raw: object) -> str | None:
    """Token that decides whether two documents state the same fact."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if _NON_FINITE.match(text.replace(" ", "")):
        return None
    token = _number_token(text)
    if token is not None:
        return token
    return " ".join(text.casefold().split())


def _parse_decimal(raw: object) -> Decimal | None:
    """Parse ``raw`` as an exact Decimal only when its numeric convention is unambiguous."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, float):
        return Decimal(str(raw)) if math.isfinite(raw) else None
    text = str(raw).strip()
    if not text or is_placeholder_garbage(text) or _NON_FINITE.match(text.replace(" ", "")):
        return None
    token = _number_token(text)
    if token is None or token.startswith(_AMBIGUOUS) or not _PLAIN_NUM.match(token):
        return None
    return Decimal(token)


def _format_decimal(dec: Decimal) -> str:
    norm = dec.normalize()
    s = format(norm, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _truthy_flag(val: object) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, Decimal)):
        return val != 0
    if isinstance(val, str):
        return val.strip().casefold() in {"true", "1", "yes", "si", "sí"}
    return False


def _pick_with_key(fields: dict, aliases: tuple[str, ...]) -> tuple[str | None, str | None]:
    for name in aliases:
        if name in fields and fields[name] not in (None, ""):
            raw_val = fields[name]
            text = str(raw_val).strip()
            if not text:
                continue
            if is_placeholder_garbage(text):
                return text, name
            if _norm_token(text) is not None:
                return text, name
    return None, None


def _pick(fields: dict, aliases: tuple[str, ...]) -> str | None:
    val, _ = _pick_with_key(fields, aliases)
    return val


def _required_gaps(slice_: DocumentSlice) -> list[MissingItem]:
    if slice_.doc_type not in DOC_TYPES:
        return [MissingItem("document", slice_.doc_type, "unknown document type")]
    schema = get_doc_schema(slice_.doc_type)
    missing = []
    for name in required_fields(schema):
        value = slice_.fields.get(name)
        if value is None or (isinstance(value, str) and is_placeholder_garbage(value)):
            missing.append(MissingItem(
                "field", name, f"{slice_.doc_type} required field empty",
            ))
    return missing


def _chile_document_gaps(types_present: set[str]) -> list[MissingItem]:
    gaps = []
    for name in sorted(_CHILE_CORE_DOCS):
        if name not in types_present:
            gaps.append(MissingItem("document", name, "required for chile_import pack"))
    if not (types_present & _TRANSPORT_DOCS):
        gaps.append(MissingItem(
            "document", "bill_of_lading|air_waybill",
            "need an ocean B/L or air waybill for chile_import",
        ))
    return gaps


def _copy_reduction(types_present: set[str]) -> float:
    """Share of the six-doc set that can be projected once a master exists."""
    six = (
        "commercial_invoice" in types_present,
        "packing_list" in types_present,
        bool(types_present & _TRANSPORT_DOCS),
        "certificate_of_origin" in types_present,
        True,  # customs pack is always projected from the case
        "booking_confirmation" in types_present,
    )
    filled = sum(1 for x in six if x)
    return round(100.0 * filled / 6.0, 1)


def _add_conflict_entry(
    conflicts_map: dict[str, dict],
    field_name: str,
    values: Iterable[tuple[str, str]],
    reason: str,
    code: str = "",
) -> None:
    entry = conflicts_map.setdefault(field_name, {"values": [], "reasons": [], "codes": []})
    for pair in values:
        if pair not in entry["values"]:
            entry["values"].append(pair)
    if reason and reason not in entry["reasons"]:
        entry["reasons"].append(reason)
    if code and code not in entry["codes"]:
        entry["codes"].append(code)


def _hs_digits(raw: str) -> str:
    return re.sub(r"[^0-9]", "", raw)


def _parse_carton_dims_m(raw: object) -> tuple[Decimal, Decimal, Decimal] | None:
    if isinstance(raw, dict):
        unit = str(raw.get("unit") or "").strip().lower()
        if not unit:
            return None
        l_val = _parse_decimal(raw.get("length"))
        w_val = _parse_decimal(raw.get("width"))
        h_val = _parse_decimal(raw.get("height"))
        if l_val is None or w_val is None or h_val is None:
            return None
    elif isinstance(raw, str):
        m = _DIMS_RE.match(raw)
        if not m:
            return None
        l_raw, w_raw, h_raw, unit_raw = m.groups()
        if not unit_raw:
            return None
        unit = unit_raw.lower()
        l_val = _parse_decimal(l_raw)
        w_val = _parse_decimal(w_raw)
        h_val = _parse_decimal(h_raw)
        if l_val is None or w_val is None or h_val is None:
            return None
    else:
        return None

    factors = {
        "mm": Decimal("0.001"),
        "cm": Decimal("0.01"),
        "m": Decimal("1"),
        "in": Decimal("0.0254"),
        "inch": Decimal("0.0254"),
        "inches": Decimal("0.0254"),
    }
    factor = factors.get(unit)
    if factor is None or l_val <= 0 or w_val <= 0 or h_val <= 0:
        return None
    return (l_val * factor, w_val * factor, h_val * factor)


def _near_scale_ratio(ratio: Decimal) -> bool:
    for ref in _SCALE_RATIOS:
        if ref > 0 and abs(ratio - ref) / ref <= Decimal("0.25"):
            return True
    return False


def _extract_line_amount(row: dict) -> Decimal | None:
    for key in ("line_total", "amount", "total", "total_value"):
        if key in row:
            amt = _parse_decimal(row[key])
            if amt is not None:
                return amt
    qty = _parse_decimal(row.get("qty", row.get("quantity")))
    price = _parse_decimal(row.get("unit_price", row.get("price")))
    if qty is not None and price is not None:
        return qty * price
    return None


def _check_slice_mass_conservation(sl: DocumentSlice, conflicts_map: dict[str, dict]) -> None:
    """Enforce 0 < net_weight <= gross_weight on a single slice."""
    net_raw = _pick(sl.fields, ("net_weight",))
    gross_raw = _pick(sl.fields, ("gross_weight",))
    net_d = _parse_decimal(net_raw)
    gross_d = _parse_decimal(gross_raw)
    if net_d is not None and net_d <= 0:
        _add_conflict_entry(
            conflicts_map,
            "net_weight",
            ((sl.doc_type, str(net_raw)),),
            f"physical impossibility: net_weight ({net_raw}) must be positive",
            "NON_POSITIVE_WEIGHT",
        )
    if gross_d is not None and gross_d <= 0:
        _add_conflict_entry(
            conflicts_map,
            "gross_weight",
            ((sl.doc_type, str(gross_raw)),),
            f"physical impossibility: gross_weight ({gross_raw}) must be positive",
            "NON_POSITIVE_WEIGHT",
        )
    if net_d is not None and gross_d is not None and net_d > gross_d:
        _add_conflict_entry(
            conflicts_map,
            "net_weight",
            ((sl.doc_type, f"net={net_raw}"), (sl.doc_type, f"gross={gross_raw}")),
            f"physical impossibility: net_weight ({net_raw}) exceeds gross_weight ({gross_raw})",
            "NET_EXCEEDS_GROSS",
        )


def _check_slice_cbm_dims(sl: DocumentSlice, conflicts_map: dict[str, dict]) -> None:
    """Check carton_dims * carton_count against total_cbm and detect mm/cm/in scale faults."""
    dims_m = _parse_carton_dims_m(sl.fields.get("carton_dims"))
    cartons_d = _parse_decimal(_pick(sl.fields, ("carton_count", "packages")))
    cbm_raw = _pick(sl.fields, ("total_cbm", "cbm", "volume_m3"))
    cbm_d = _parse_decimal(cbm_raw)
    if dims_m is None or cartons_d is None or cartons_d <= 0 or cbm_d is None or cbm_d <= 0:
        return
    unit_cbm = dims_m[0] * dims_m[1] * dims_m[2]
    expected_cbm = unit_cbm * cartons_d
    rel_diff = abs(cbm_d - expected_cbm) / expected_cbm if expected_cbm > 0 else Decimal("1")
    if rel_diff > Decimal("0.15"):
        ratio = cbm_d / expected_cbm
        code = "UNIT_SCALE_FAULT_MM_CM_IN" if _near_scale_ratio(ratio) else "CBM_DIMS_MISMATCH"
        _add_conflict_entry(
            conflicts_map,
            "total_cbm",
            ((sl.doc_type, f"cbm={cbm_raw}"), (sl.doc_type, f"dims_expected={expected_cbm:.3f}")),
            f"total_cbm ({cbm_raw}) disagrees with carton_dims * carton_count ({expected_cbm:.3f} m3)",
            code,
        )
    elif unit_cbm > Decimal("10"):
        _add_conflict_entry(
            conflicts_map,
            "total_cbm",
            ((sl.doc_type, str(cbm_raw)), (sl.doc_type, f"dims={sl.fields.get('carton_dims')}")),
            f"unit carton volume ({unit_cbm:.2f} m3/carton) indicates mm/cm/in scale error",
            "UNIT_SCALE_FAULT_MM_CM_IN",
        )


def _complete_decimal_sum(values: list[Decimal | None]) -> Decimal | None:
    if not values or any(v is None for v in values):
        return None
    total = Decimal("0")
    for v in values:
        assert v is not None
        total += v
    return total


def _check_invoice_vertical_lines(
    sl: DocumentSlice,
    dict_lines: list[dict],
    conflicts_map: dict[str, dict],
    all_line_items: list[dict],
) -> None:
    all_line_items.extend(dict_lines)
    total_raw = _pick(sl.fields, ("total_value", "entered_value"))
    total_d = _parse_decimal(total_raw)
    lines_sum = _complete_decimal_sum([_extract_line_amount(row) for row in dict_lines])
    if total_d is not None and lines_sum is not None:
        tol = max(Decimal("0.05"), total_d * Decimal("0.002"))
        fr_d = _parse_decimal(sl.fields.get("freight")) or Decimal("0")
        ins_d = _parse_decimal(sl.fields.get("insurance")) or Decimal("0")
        inc = str(sl.fields.get("incoterm") or "").strip().upper()
        matches_plain = abs(lines_sum - total_d) <= tol
        matches_cif = inc in {"CFR", "CPT", "CIF", "CIP", "DAP", "DPU", "DDP"} and (
            abs((lines_sum + fr_d + ins_d) - total_d) <= tol
        )
        if not matches_plain and not matches_cif:
            _add_conflict_entry(
                conflicts_map,
                "total_value",
                ((sl.doc_type, f"lines_sum={_format_decimal(lines_sum)}"), (sl.doc_type, str(total_raw))),
                f"vertical line-item sum ({_format_decimal(lines_sum)}) != invoice total_value ({total_raw})",
                "VERTICAL_SUM_MISMATCH",
            )

    inv_qty_raw = _pick(sl.fields, ("total_qty", "qty"))
    inv_qty_d = _parse_decimal(inv_qty_raw)
    qty_sum = _complete_decimal_sum([_parse_decimal(row.get("qty", row.get("quantity"))) for row in dict_lines])
    if inv_qty_d is not None and qty_sum is not None and abs(qty_sum - inv_qty_d) > Decimal("0.001"):
        _add_conflict_entry(
            conflicts_map,
            "total_qty",
            ((sl.doc_type, f"lines_qty={_format_decimal(qty_sum)}"), (sl.doc_type, str(inv_qty_raw))),
            f"vertical line-item qty ({_format_decimal(qty_sum)}) != invoice total_qty ({inv_qty_raw})",
            "VERTICAL_QTY_MISMATCH",
        )


def _check_packing_list_vertical_lines(
    sl: DocumentSlice,
    dict_lines: list[dict],
    conflicts_map: dict[str, dict],
) -> None:
    pl_carton_d = _parse_decimal(_pick(sl.fields, ("carton_count", "packages")))
    csum = _complete_decimal_sum([_parse_decimal(row.get("cartons", row.get("carton_count"))) for row in dict_lines])
    if pl_carton_d is not None and csum is not None and abs(csum - pl_carton_d) > Decimal("0.001"):
        _add_conflict_entry(
            conflicts_map,
            "carton_count",
            ((sl.doc_type, f"lines_cartons={_format_decimal(csum)}"), (sl.doc_type, str(_pick(sl.fields, ("carton_count",))))),
            f"packing_list line cartons ({_format_decimal(csum)}) != carton_count",
            "VERTICAL_CARTON_MISMATCH",
        )


def _check_slice_vertical_lines(
    sl: DocumentSlice,
    conflicts_map: dict[str, dict],
    all_line_items: list[dict],
) -> None:
    """Enforce vertical line-item conservation on commercial_invoice and packing_list."""
    raw_lines = sl.fields.get("line_items")
    if not isinstance(raw_lines, list) or not raw_lines:
        return
    dict_lines = [row for row in raw_lines if isinstance(row, dict)]
    if sl.doc_type == "commercial_invoice":
        _check_invoice_vertical_lines(sl, dict_lines, conflicts_map, all_line_items)
    elif sl.doc_type == "packing_list":
        _check_packing_list_vertical_lines(sl, dict_lines, conflicts_map)


def _aggregate_multi_invoices(
    inv_slices: list[DocumentSlice],
    conflicts_map: dict[str, dict],
) -> dict:
    """Aggregate N:1 commercial invoices under a single shipment."""
    if len(inv_slices) < 2:
        return {}
    meta: dict = {}
    inv_nos = [_pick(sl.fields, ("invoice_no",)) for sl in inv_slices]
    currencies = {str(_pick(sl.fields, ("currency",)) or "").upper() for sl in inv_slices if _pick(sl.fields, ("currency",))}
    if all(inv_nos) and len(set(inv_nos)) == len(inv_slices):
        meta["invoice_no"] = " + ".join(str(x) for x in inv_nos)
    elif any(inv_nos):
        _add_conflict_entry(
            conflicts_map,
            "invoice_no",
            tuple(("commercial_invoice", str(x or "<missing>")) for x in inv_nos),
            "multiple commercial invoices have duplicate or missing invoice_no",
            "DUPLICATE_OR_MISSING_INVOICE_NO",
        )

    sum_q = _complete_decimal_sum([_parse_decimal(_pick(sl.fields, ("total_qty", "qty"))) for sl in inv_slices])
    if sum_q is not None:
        meta["total_qty"] = _format_decimal(sum_q)

    if len(currencies) <= 1:
        sum_v = _complete_decimal_sum([_parse_decimal(_pick(sl.fields, ("total_value", "entered_value"))) for sl in inv_slices])
        if sum_v is not None:
            meta["total_value"] = _format_decimal(sum_v)
        for opt_key in ("freight", "insurance"):
            opt_sum = _complete_decimal_sum([_parse_decimal(_pick(sl.fields, (opt_key,))) for sl in inv_slices])
            if opt_sum is not None:
                meta[opt_key] = _format_decimal(opt_sum)

    return meta


def _check_intra_document_conservation(
    docs: tuple[DocumentSlice, ...],
    conflicts_map: dict[str, dict],
) -> tuple[dict, list[dict]]:
    """Run deterministic conservation checks within each slice and collect invoice line items."""
    inv_slices = [d for d in docs if d.doc_type == "commercial_invoice"]
    all_line_items: list[dict] = []
    for sl in docs:
        _check_slice_mass_conservation(sl, conflicts_map)
        _check_slice_cbm_dims(sl, conflicts_map)
        _check_slice_vertical_lines(sl, conflicts_map, all_line_items)
    return _aggregate_multi_invoices(inv_slices, conflicts_map), all_line_items


def _collect_crosswalk_values(
    key: str,
    aliases: tuple[str, ...],
    docs: tuple[DocumentSlice, ...],
    multi_invoice_meta: dict,
) -> tuple[set[str], list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]]]:
    tokens: set[str] = set()
    raw_by_doc: list[tuple[str, str]] = []
    placeholders: list[tuple[str, str]] = []
    non_placeholder: list[tuple[str, str]] = []
    inv_handled = False

    for sl in docs:
        if sl.doc_type == "commercial_invoice" and key in multi_invoice_meta:
            if not inv_handled:
                inv_handled = True
                agg_raw = multi_invoice_meta[key]
                tok = _norm_token(agg_raw)
                if tok is not None:
                    tokens.add(tok)
                raw_by_doc.append(("commercial_invoice", agg_raw))
                non_placeholder.append(("commercial_invoice", agg_raw))
            continue

        raw = _pick(sl.fields, aliases)
        if raw is None:
            continue
        if is_placeholder_garbage(raw):
            placeholders.append((sl.doc_type, raw))
            raw_by_doc.append((sl.doc_type, raw))
            continue
        token = _norm_token(raw)
        if token is None:
            continue
        tokens.add(token)
        raw_by_doc.append((sl.doc_type, raw))
        non_placeholder.append((sl.doc_type, raw))

    return tokens, raw_by_doc, placeholders, non_placeholder


def _hs_prefix_set(vals: list[str]) -> set[str]:
    out: set[str] = set()
    for val in vals:
        digits = _hs_digits(val)
        if len(digits) >= 6:
            out.add(digits[:6])
    return out


def _resolve_hs_code_mismatch(
    key: str,
    raw_by_doc: list[tuple[str, str]],
    non_placeholder: list[tuple[str, str]],
    chosen_val: str,
    conflicts_map: dict[str, dict],
    advisories: list[str],
) -> str:
    """Specialize HS code checks when certificate_of_origin is present (M4 / M4b)."""
    co_vals = [v for d, v in non_placeholder if d == "certificate_of_origin"]
    non_co_vals = [(d, v) for d, v in non_placeholder if d != "certificate_of_origin"]
    if not co_vals or not non_co_vals:
        _add_conflict_entry(conflicts_map, key, raw_by_doc, REASON_MISMATCH)
        return chosen_val

    inv_vals = [v for d, v in non_co_vals if d == "commercial_invoice"] or [v for _, v in non_co_vals]
    co_p6 = _hs_prefix_set(co_vals)
    inv_p6 = _hs_prefix_set(inv_vals)
    non_co_tokens = {_norm_token(v) for _, v in non_co_vals}

    if co_p6 and inv_p6 and co_p6 != inv_p6:
        _add_conflict_entry(
            conflicts_map,
            key,
            raw_by_doc,
            f"{REASON_MISMATCH} | FTA/TLC origin invalidated (6-digit HS mismatch -> 6% Ad Valorem risk)",
            "FTA_ORIGIN_INVALIDATED_6PCT_RISK",
        )
    elif len(non_co_tokens) == 1 and len(co_p6) == 1 and co_p6 == inv_p6 and all(len(_hs_digits(v)) == 6 for v in co_vals):
        # M4b: 6-digit SA code on CO matches 8+ digit Chilean tariff -> valid alignment, keep 8-digit
        chosen_val = inv_vals[0]
        advisories.append(
            f"HS 6-digit subheading on certificate_of_origin ({co_vals[0]}) aligns with 8-digit tariff ({chosen_val})."
        )
    else:
        _add_conflict_entry(conflicts_map, key, raw_by_doc, REASON_MISMATCH)
    return chosen_val


def _check_identifier_faults(
    key: str,
    raw_by_doc: list[tuple[str, str]],
    conflicts_map: dict[str, dict],
) -> None:
    faults: dict[str, list[str]] = {}
    for doc_type, raw in raw_by_doc:
        fault = identifier_fault(key, raw)
        if fault is not None:
            faults.setdefault(fault, []).append(doc_type)
    if faults:
        reason_id = REASON_BAD_IDENTIFIER + " " + "; ".join(
            f"{fault} [{', '.join(dlist)}]" for fault, dlist in faults.items()
        )
        _add_conflict_entry(conflicts_map, key, raw_by_doc, reason_id, "BAD_IDENTIFIER")


def _crosswalk_key(
    key: str,
    aliases: tuple[str, ...],
    docs: tuple[DocumentSlice, ...],
    multi_invoice_meta: dict,
    conflicts_map: dict[str, dict],
    advisories: list[str],
) -> tuple[str | None, tuple[str, ...]]:
    """Crosswalk one canonical key across all slices, honoring N:1 invoices & 6-digit FTA HS."""
    tokens, raw_by_doc, placeholders, non_placeholder = _collect_crosswalk_values(
        key, aliases, docs, multi_invoice_meta
    )
    if not raw_by_doc:
        return None, ()

    chosen_val = non_placeholder[0][1] if non_placeholder else raw_by_doc[0][1]
    sources_tuple = tuple(d for d, _ in raw_by_doc)

    if placeholders:
        _add_conflict_entry(conflicts_map, key, raw_by_doc, REASON_PLACEHOLDER, "OCR_PLACEHOLDER_GARBAGE")

    if key == "hs_code" and len(tokens) > 1:
        chosen_val = _resolve_hs_code_mismatch(
            key, raw_by_doc, non_placeholder, chosen_val, conflicts_map, advisories
        )
    elif len(tokens) > 1:
        _add_conflict_entry(conflicts_map, key, raw_by_doc, REASON_MISMATCH)
    elif any(t.startswith(_AMBIGUOUS) for t in tokens):
        _add_conflict_entry(conflicts_map, key, raw_by_doc, REASON_AMBIGUOUS, "AMBIGUOUS_NUMBER")

    _check_identifier_faults(key, raw_by_doc, conflicts_map)
    return chosen_val, sources_tuple


def _post_crosswalk_checks(
    docs: tuple[DocumentSlice, ...],
    unified: dict[str, str],
    sources: dict[str, tuple[str, ...]],
    conflicts_map: dict[str, dict],
    missing: list[MissingItem],
    advisories: list[str],
    regime: str,
) -> dict[str, tuple[str, tuple[str, ...], str]]:
    """Run cross-doc mass conservation, CBM container ceiling, and Chile DIN projections."""
    extra_pack_rows: dict[str, tuple[str, tuple[str, ...], str]] = {}

    # Cross-doc net_weight <= gross_weight (e.g. packing_list net_weight vs B/L gross_weight)
    net_d = _parse_decimal(unified.get("net_weight"))
    gross_d = _parse_decimal(unified.get("gross_weight"))
    if net_d is not None and gross_d is not None and net_d > gross_d and "net_weight" not in conflicts_map:
        _add_conflict_entry(
            conflicts_map,
            "net_weight",
            (("net_weight", unified["net_weight"]), ("gross_weight", unified["gross_weight"])),
            f"physical impossibility: net_weight ({unified['net_weight']}) exceeds gross_weight ({unified['gross_weight']})",
            "NET_EXCEEDS_GROSS",
        )

    # Single-container CBM physical ceiling (> 86 m3 on 1 container -> likely mm/cm/in scale fault)
    cbm_d = _parse_decimal(unified.get("total_cbm"))
    has_single_container = bool(unified.get("container_no")) and not any(
        d.doc_type == "packing_list" and isinstance(d.fields.get("container_no"), list) for d in docs
    )
    if cbm_d is not None and has_single_container and cbm_d > Decimal("86") and "total_cbm" not in conflicts_map:
        _add_conflict_entry(
            conflicts_map,
            "total_cbm",
            (("packing_list", unified["total_cbm"]), ("container_no", unified["container_no"])),
            f"total_cbm ({unified['total_cbm']} m3) exceeds single-container capacity (~76-86 m3): likely mm/cm/in scale error",
            "UNIT_SCALE_FAULT_MM_CM_IN",
        )

    if regime != REGIME_CHILE_IMPORT:
        return extra_pack_rows

    incoterm = str(unified.get("incoterm") or "").strip().upper()
    fob_d = _parse_decimal(unified.get("total_value"))
    freight_d = _parse_decimal(unified.get("freight"))
    ins_d = _parse_decimal(unified.get("insurance"))
    uninsured_flag = any(_truthy_flag(sl.fields.get("uninsured")) for sl in docs)

    ins_for_cif = ins_d
    ins_sources: tuple[str, ...] = sources.get("insurance", ())
    if incoterm in _CIF_NEEDS_INSURANCE_INCOTERMS and freight_d is not None and ins_d is None:
        theo_str = f" (~${(fob_d * Decimal('0.02')).quantize(Decimal('0.01'))})" if fob_d is not None else ""
        if uninsured_flag and fob_d is not None:
            theo_ins = (fob_d * Decimal("0.02")).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
            ins_for_cif = theo_ins
            ins_sources = ("norma_sna_2pct",)
            extra_pack_rows["insurance"] = (
                f"{theo_ins:.2f} (teorico 2% SNA)",
                ins_sources,
                "DECLARED_STATUTORY_2PCT",
            )
            advisories.append(
                f"Seguro teorico 2% FOB aplicado conforme CNA Chile ({theo_ins:.2f})."
            )
        else:
            missing.append(MissingItem(
                "field",
                "insurance",
                f"{incoterm} shipment with freight lacks insurance policy; provide policy or set uninsured=True "
                f"(Chile SNA applies 2% theoretical insurance{theo_str})",
            ))
            advisories.append(
                f"Falta poliza de seguro en embarque {incoterm}: CNA Chile aplica 2% teorico sobre FOB{theo_str}."
            )
    elif incoterm in _CIF_NEEDS_INSURANCE_INCOTERMS and freight_d is None:
        advisories.append(
            f"Embarque {incoterm} sin flete declarado en los documentos; valor CIF/Ad Valorem/IVA no proyectado."
        )

    # Project CIF / Ad Valorem / IVA only when component fields exist and are uncontested
    inputs_clean = (
        "total_value" not in conflicts_map
        and "freight" not in conflicts_map
        and "insurance" not in conflicts_map
        and "hs_code" not in conflicts_map
        and "currency" not in conflicts_map
    )
    if inputs_clean and fob_d is not None and (
        (incoterm in {"CIF", "CIP"})
        or (incoterm in _CIF_NEEDS_INSURANCE_INCOTERMS and freight_d is not None and ins_for_cif is not None)
        or (incoterm in {"CFR", "CPT"} and ins_for_cif is not None)
    ):
        if incoterm in {"CIF", "CIP"}:
            cif_d = fob_d
        elif incoterm in {"CFR", "CPT"}:
            assert ins_for_cif is not None
            cif_d = fob_d + ins_for_cif
        else:
            assert freight_d is not None and ins_for_cif is not None
            cif_d = fob_d + freight_d + ins_for_cif

        has_co = any(sl.doc_type == "certificate_of_origin" for sl in docs)
        av_rate = Decimal("0") if has_co else Decimal("0.06")
        av_d = (cif_d * av_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        iva_d = ((cif_d + av_d) * Decimal("0.19")).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
        union_srcs = tuple(dict.fromkeys([
            *sources.get("total_value", ()),
            *sources.get("freight", ()),
            *ins_sources,
        ])) or ("commercial_invoice",)
        extra_pack_rows["cif_value"] = (f"{cif_d:.2f}", union_srcs, "DERIVED_FROM_CASE")
        extra_pack_rows["ad_valorem_est"] = (f"{av_d:.2f}", union_srcs, "DERIVED_FROM_CASE")
        extra_pack_rows["iva_aduanero_est"] = (f"{iva_d:.2f}", union_srcs, "DERIVED_FROM_CASE")

    return extra_pack_rows


def _field_taint_and_citation(
    key: str,
    docs: tuple[DocumentSlice, ...],
    contested: bool,
    extra_taint: str | None = None,
) -> tuple[str, str]:
    citations: list[str] = []
    contributing_types: set[str] = set()
    any_ai = False
    raw_vals: list[str] = []

    aliases = _CROSSWALK.get(key, (key,))
    for sl in docs:
        raw, src_key = _pick_with_key(sl.fields, aliases)
        if raw is None or src_key is None:
            continue
        contributing_types.add(sl.doc_type)
        raw_vals.append(raw)
        if sl.taint == "UNTRUSTED_AI":
            any_ai = True
        cite = sl.citations.get(src_key) or sl.citations.get(key)
        if cite:
            citations.append(f"{sl.doc_type}: {cite}")

    cite_str = "; ".join(citations)
    if contested:
        return "CONTESTED", cite_str
    if extra_taint is not None and not any_ai:
        return extra_taint, cite_str
    if not any_ai:
        return "MANUAL", cite_str

    # Taint promotion gate for AI-extracted fields:
    # must agree across >= 2 distinct document types OR pass an independent check digit.
    has_clean_check = bool(raw_vals) and key in {"container_no", "awb_no", "rut_importador"} and all(
        identifier_fault(key, rv) is None for rv in raw_vals
    )
    if len(contributing_types) >= 2 or has_clean_check:
        return "VERIFIED_CROSS_DOC", cite_str
    return "UNTRUSTED_AI", cite_str


def merge_case(
    slices: list[DocumentSlice] | tuple[DocumentSlice, ...],
    *,
    regime: str = REGIME_CHILE_IMPORT,
) -> ImportCase:
    """Merge document slices into one case. Conflicts are listed, never auto-resolved."""
    docs = tuple(slices)
    types_present = {d.doc_type for d in docs}
    advisories: list[str] = []

    missing: list[MissingItem] = []
    for sl in docs:
        missing.extend(_required_gaps(sl))
    if regime == REGIME_CHILE_IMPORT:
        missing.extend(_chile_document_gaps(types_present))

    conflicts_map: dict[str, dict] = {}
    multi_invoice_meta, all_line_items = _check_intra_document_conservation(docs, conflicts_map)

    unified: dict[str, str] = {}
    sources: dict[str, tuple[str, ...]] = {}
    for key, aliases in _CROSSWALK.items():
        val, srcs = _crosswalk_key(key, aliases, docs, multi_invoice_meta, conflicts_map, advisories)
        if val is not None:
            unified[key] = val
            sources[key] = srcs

    extra_pack = _post_crosswalk_checks(docs, unified, sources, conflicts_map, missing, advisories, regime)

    conflicts: list[Conflict] = []
    for field_name, entry in conflicts_map.items():
        codes = entry["codes"]
        code_str = "|".join(codes) if codes else ""
        conflicts.append(
            Conflict(
                field=field_name,
                values=tuple(entry["values"]),
                reason=" | ".join(entry["reasons"]),
                code=code_str,
            )
        )

    conflicted_fields = {c.field for c in conflicts}
    pack_list: list[PackRow] = []
    verified_by_field: dict[str, str] = {}

    for canon, label in CHILE_DIN_PACK:
        is_contested = canon in conflicted_fields
        if canon in extra_pack:
            val, srcs, ex_taint = extra_pack[canon]
            row_taint, row_cite = _field_taint_and_citation(canon, docs, is_contested, ex_taint)
            if is_contested:
                row_taint = "CONTESTED"
        else:
            val = unified.get(canon, "")
            srcs = sources.get(canon, ())
            row_taint, row_cite = _field_taint_and_citation(canon, docs, is_contested)
        if val:
            verified_by_field[canon] = row_taint
        pack_list.append(
            PackRow(
                canonical=canon,
                label=label,
                value=val,
                sources=srcs,
                contested=is_contested,
                taint=row_taint if val or is_contested else "MANUAL",
                citation=row_cite,
            )
        )

    pack = tuple(pack_list)
    any_ai_slice = any(sl.taint == "UNTRUSTED_AI" for sl in docs)
    if conflicts:
        taint_status = "CONTESTED"
    elif any_ai_slice:
        populated_taints = [r.taint for r in pack if r.value]
        taint_status = "UNTRUSTED_AI" if any(t == "UNTRUSTED_AI" for t in populated_taints) else "VERIFIED_CROSS_DOC"
    else:
        taint_status = "MANUAL"

    n_conf = len(conflicts)
    n_miss = len(missing)
    copy_pct = _copy_reduction(types_present)
    summary = (
        f"Import case ({regime}): {len(docs)} document(s), {n_conf} conflict(s), "
        f"{n_miss} missing item(s); estimated copy-reduction {copy_pct:.0f}% "
        f"(projections, not a filed declaration)."
    )
    return ImportCase(
        regime=regime,
        documents=docs,
        unified=unified,
        sources=sources,
        conflicts=tuple(conflicts),
        missing=tuple(missing),
        pack=pack,
        n_documents=len(docs),
        n_conflicts=n_conf,
        n_missing=n_miss,
        copy_reduction_pct=copy_pct,
        summary=summary,
        taint_status=taint_status,
        advisories=tuple(advisories),
        line_items=tuple(all_line_items),
        verified_by_field=verified_by_field,
    )
