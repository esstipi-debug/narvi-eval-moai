"""Arnés ejecutable de validación ciega contra DIN Chile (0 fuga de DIN, 0 LLM en el cálculo).

Toma un legajo de entrada SIN la DIN (solo factura(s), packing list, B/L o AWB,
aviso de llegada, certificado de origen en JSON o PDF), ejecuta la tubería real
de Kern (``_import_case_prepare`` -> ``import_case_job.run`` -> ``verify`` ->
``shipment_from_import_case`` -> ``valuate_shipment``), y contrasta la salida
contra un archivo oráculo de la DIN oficial emitida.

Reglas duras:
  - Si detecta una DIN / ``customs_entry`` en el legajo de entrada, aborta con
    ``BlindLeakError`` (``BLIND_LEAK_DETECTED``).
  - Criterios de falsificación:
      |Δ FOB| <= 0.01 USD, |Δ Flete| <= 1.00 USD, |Δ Seguro| <= 1.00 USD,
      |Δ CIF| <= 1.00 USD, |Δ Ad Valorem| <= 1.00 USD, |Δ IVA| <= 1.00 USD,
      |Δ Peso Bruto| == 0, |Δ Bultos| == 0, 0 conflictos esperados ocultos,
      verify(case) == [] y proration_conservation_delta_e6 == 0.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from jobs import import_case_job as icj  # noqa: E402
from nosilo_core.llm import LLMProvider, RulesFallback  # noqa: E402
from nosilo_core.types import JobRequest  # noqa: E402
from scm_agent.tools import _import_case_prepare  # noqa: E402
from src.import_case import ImportCase, _parse_decimal  # noqa: E402
from src.physical import (  # noqa: E402
    CL_LEY_21713_RULE,
    CustomsThresholdRule,
    FreightMode,
    FxSnapshot,
    ImportShipment,
    ImportShipmentValuation,
    ShipmentLine,
    shipment_from_import_case,
    valuate_shipment,
)
from src.physical.units import decimal_to_e6, e6_to_decimal  # noqa: E402

_DIN_FILENAME_RE = re.compile(r"(^|[^a-z0-9])(din|customs[_\- ]?entry|declaracion[_\- ]?ingreso)([^a-z0-9]|$)", re.IGNORECASE)
_FORBIDDEN_DIN_COLUMNS: frozenset[str] = frozenset({
    "CIF",
    "CIF-ITEM",
    "VALAD",
    "MON_OTRO",
    "MON_178",
    "MON_191",
    "AD_VALOREM",
    "IVA_ADUANERO",
    "DERECHOS_TGR",
})
_FORBIDDEN_DIN_NORM: frozenset[str] = frozenset(c.replace("-", "_") for c in _FORBIDDEN_DIN_COLUMNS)
_FORBIDDEN_SLICE_KEYS: frozenset[str] = _FORBIDDEN_DIN_NORM | frozenset({
    "CIF_USD",
    "AD_VALOREM_USD",
    "IVA_USD",
    "CIF_E6",
    "CIF_TOTAL_E6",
    "AD_VALOREM_E6",
    "AD_VALOREM_TOTAL_E6",
    "CUSTOMS_VAT_CASH_OUTFLOW_E6",
    "TGR_TOTAL_CASH_E6",
})


class BlindLeakError(ValueError):
    """Raised when the blind input folder/bundle contains the target DIN itself."""


@dataclass(frozen=True)
class DinOracle:
    """Target values from an issued official DIN (kept strictly separate from inputs)."""

    case_id: str
    fob_usd: Decimal
    freight_usd: Decimal
    insurance_usd: Decimal
    cif_usd: Decimal
    ad_valorem_usd: Decimal
    iva_usd: Decimal
    mode: FreightMode = "FCL"
    uninsured: bool = False
    expect_theoretical_insurance_2pct: bool | None = None
    dolar_aduanero_clp: Decimal | None = None
    gross_weight_kg: Decimal | None = None
    carton_count: int | None = None
    expected_conflict_fields: tuple[str, ...] = ()
    fuente_grado: str = "[R]"
    notes: str = ""

    @classmethod
    def from_dict(cls, data: dict) -> DinOracle:
        def _req_dec(key: str) -> Decimal:
            if key not in data or data[key] is None:
                raise ValueError(f"oracle missing required key {key!r}")
            return Decimal(str(data[key]))

        def _opt_dec(key: str) -> Decimal | None:
            val = data.get(key)
            return None if val in (None, "") else Decimal(str(val))

        cartons_raw = data.get("carton_count")
        cartons = None if cartons_raw in (None, "") else int(cartons_raw)
        exp_conf = tuple(str(x) for x in (data.get("expected_conflict_fields") or ()))
        return cls(
            case_id=str(data.get("case_id") or "DIN-ORACLE"),
            fob_usd=_req_dec("fob_usd"),
            freight_usd=_req_dec("freight_usd"),
            insurance_usd=_req_dec("insurance_usd"),
            cif_usd=_req_dec("cif_usd"),
            ad_valorem_usd=_req_dec("ad_valorem_usd"),
            iva_usd=_req_dec("iva_usd"),
            mode=str(data.get("mode") or "FCL"),  # type: ignore[arg-type]
            uninsured=bool(data.get("uninsured", False)),
            expect_theoretical_insurance_2pct=(
                None
                if data.get("expect_theoretical_insurance_2pct") is None
                else bool(data["expect_theoretical_insurance_2pct"])
            ),
            dolar_aduanero_clp=_opt_dec("dolar_aduanero_clp"),
            gross_weight_kg=_opt_dec("gross_weight_kg"),
            carton_count=cartons,
            expected_conflict_fields=exp_conf,
            fuente_grado=str(data.get("fuente_grado") or "[R]"),
            notes=str(data.get("notes") or ""),
        )


@dataclass(frozen=True)
class FieldComparison:
    metric: str
    unit: str
    oracle: str
    model: str
    delta: str
    tolerance: str
    passed: bool


@dataclass(frozen=True)
class BlindValidationResult:
    case_id: str
    verdict: str  # "PASS" | "FAIL"
    fuente_grado: str
    taint_status: str
    broker_handoff_required: bool
    regime: str
    comparisons: tuple[FieldComparison, ...]
    failures: tuple[str, ...]
    detected_conflicts: tuple[str, ...]
    missing_items: tuple[str, ...]
    clp_summary: dict[str, str]


def _norm_din_key(raw_key: object) -> str:
    return str(raw_key).lstrip("\ufeff").strip().upper().replace("-", "_")


def _check_json_leak(path: Path) -> None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return
    if not isinstance(raw, dict):
        return
    if str(raw.get("doc_type") or "").strip().lower() == "customs_entry":
        raise BlindLeakError(
            f"BLIND_LEAK_DETECTED: '{path.name}' contiene doc_type='customs_entry'."
        )
    for idx, doc in enumerate(raw.get("documents") or ()):
        if isinstance(doc, dict) and str(doc.get("doc_type") or "").strip().lower() == "customs_entry":
            raise BlindLeakError(
                f"BLIND_LEAK_DETECTED: '{path.name}' documents[{idx}] tiene doc_type='customs_entry'."
            )


def _decode_first_line(path: Path) -> str:
    with path.open("rb") as fh:
        raw_line = fh.readline(65536)
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw_line.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_line.decode("latin-1", errors="replace")


def _check_tabular_header_leak(path: Path) -> None:
    header_line = _decode_first_line(path).strip()
    if not header_line:
        return
    delims = (",", ";", "\t", "|")
    sep = max(delims, key=header_line.count) if any(d in header_line for d in delims) else ","
    cols = next(csv.reader([header_line], delimiter=sep), ())
    for col in cols:
        if _norm_din_key(col) in _FORBIDDEN_DIN_NORM:
            raise BlindLeakError(
                f"BLIND_LEAK_DETECTED: '{path.name}' contiene columna prohibida de DIN ({col!r})."
            )


def assert_no_blind_leak(legajo_path: Path) -> None:
    """Abort if any input file, JSON slice, or tabular header leaks a DIN / customs_entry."""
    if not legajo_path.exists():
        raise FileNotFoundError(str(legajo_path))

    candidates = [legajo_path] if legajo_path.is_file() else sorted(p for p in legajo_path.rglob("*") if p.is_file())
    for p in candidates:
        if _DIN_FILENAME_RE.search(p.stem):
            raise BlindLeakError(
                f"BLIND_LEAK_DETECTED: el archivo de entrada '{p.name}' parece una DIN/customs_entry; "
                "excluyelo del legajo ciego antes de validar."
            )
        suffix = p.suffix.lower()
        if suffix == ".json":
            _check_json_leak(p)
        elif suffix in (".csv", ".tsv", ".txt"):
            _check_tabular_header_leak(p)


def _round2(dec: Decimal) -> Decimal:
    return dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)


def _round0(dec: Decimal) -> Decimal:
    return dec.quantize(Decimal("1"), rounding=ROUND_HALF_EVEN)


def _compare_money_metrics(
    oracle: DinOracle,
    val: ImportShipmentValuation,
    *,
    fob_tolerance_usd: Decimal = Decimal("0.01"),
    tolerance_usd: Decimal = Decimal("1.00"),
) -> tuple[list[FieldComparison], list[str], tuple[Decimal, Decimal, Decimal]]:
    assert val.fob_total_e6 is not None
    assert val.freight_total_e6 is not None
    assert val.cif_insurance_total_e6 is not None
    assert val.cif_total_e6 is not None
    assert val.ad_valorem_total_e6 is not None
    assert val.customs_vat_cash_outflow_e6 is not None

    failures: list[str] = []
    if val.proration_conservation_delta_e6 != 0:
        failures.append(f"proration_conservation_delta_e6={val.proration_conservation_delta_e6} != 0")

    fob_m = _round2(e6_to_decimal(val.fob_total_e6))
    fr_m = _round2(e6_to_decimal(val.freight_total_e6))
    ins_m = _round2(e6_to_decimal(val.cif_insurance_total_e6))
    cif_m = _round2(e6_to_decimal(val.cif_total_e6))
    av_m = _round2(e6_to_decimal(val.ad_valorem_total_e6))
    iva_m = _round2(e6_to_decimal(val.customs_vat_cash_outflow_e6))

    money_checks = [
        ("fob_usd", "USD", oracle.fob_usd, fob_m, fob_tolerance_usd),
        ("freight_usd", "USD", oracle.freight_usd, fr_m, tolerance_usd),
        ("insurance_usd", "USD", oracle.insurance_usd, ins_m, tolerance_usd),
        ("cif_usd", "USD", oracle.cif_usd, cif_m, tolerance_usd),
        ("ad_valorem_usd", "USD", oracle.ad_valorem_usd, av_m, tolerance_usd),
        ("iva_usd", "USD", oracle.iva_usd, iva_m, tolerance_usd),
    ]
    comparisons: list[FieldComparison] = []
    for name, unit, exp, obs, tol in money_checks:
        delta = abs(obs - exp)
        ok = delta <= tol
        if not ok:
            failures.append(f"{name}: modelo={obs} vs oraculo={exp} (delta={delta} > {tol})")
        comparisons.append(
            FieldComparison(name, unit, f"{exp:.2f}", f"{obs:.2f}", f"{delta:.2f}", f"<= {tol:.2f}", ok)
        )
    return comparisons, failures, (cif_m, av_m, iva_m)


def _compare_physical_and_flags(
    oracle: DinOracle,
    case: ImportCase,
    val: ImportShipmentValuation,
) -> tuple[list[FieldComparison], list[str]]:
    comparisons: list[FieldComparison] = []
    failures: list[str] = []

    if oracle.expect_theoretical_insurance_2pct is not None:
        ok_th = val.theoretical_insurance_applied == oracle.expect_theoretical_insurance_2pct
        if not ok_th:
            failures.append(
                f"theoretical_insurance_applied={val.theoretical_insurance_applied} != "
                f"{oracle.expect_theoretical_insurance_2pct}"
            )
        comparisons.append(
            FieldComparison(
                "theoretical_insurance_2pct",
                "bool",
                str(oracle.expect_theoretical_insurance_2pct),
                str(val.theoretical_insurance_applied),
                "0" if ok_th else "1",
                "exact",
                ok_th,
            )
        )

    exact_checks = (
        ("gross_weight_kg", "kg", "gross_weight", oracle.gross_weight_kg),
        ("carton_count", "bultos", "carton_count", None if oracle.carton_count is None else Decimal(oracle.carton_count)),
    )
    for metric, unit, case_key, exp_val in exact_checks:
        if exp_val is None:
            continue
        obs_val = _parse_decimal(case.unified.get(case_key))
        if obs_val is None:
            failures.append(f"{metric} ausente en ImportCase")
            comparisons.append(FieldComparison(metric, unit, str(exp_val), "MISSING", "MISSING", "== 0", False))
            continue
        diff = abs(obs_val - exp_val)
        ok_eq = diff == Decimal("0")
        if not ok_eq:
            failures.append(f"{metric}: modelo={obs_val} vs oraculo={exp_val}")
        comparisons.append(FieldComparison(metric, unit, str(exp_val), str(obs_val), str(diff), "== 0", ok_eq))

    detected_set = {c.field for c in case.conflicts} | {m.name for m in case.missing}
    for exp_field in oracle.expected_conflict_fields:
        if exp_field not in detected_set:
            failures.append(f"conflicto/faltante esperado no detectado: {exp_field!r}")
    return comparisons, failures


def _build_clp_summary(
    oracle: DinOracle,
    cif_m: Decimal,
    av_m: Decimal,
    iva_m: Decimal,
) -> dict[str, str]:
    if oracle.dolar_aduanero_clp is None:
        return {}
    tc = oracle.dolar_aduanero_clp
    cif_clp = _round0(cif_m * tc)
    av_clp = _round0(av_m * tc)
    iva_clp = _round0(iva_m * tc)
    return {
        "dolar_aduanero_clp": str(tc),
        "cif_clp": str(cif_clp),
        "ad_valorem_cod223_clp": str(av_clp),
        "iva_cod178_clp": str(iva_clp),
        "total_giro_tgr_clp": str(av_clp + iva_clp),
    }


def run_blind_validation(
    legajo_path: Path | str,
    oracle: DinOracle,
    *,
    provider: LLMProvider | None = None,
    params: dict | None = None,
    threshold_rule: CustomsThresholdRule = CL_LEY_21713_RULE,
) -> BlindValidationResult:
    """Execute Kern end-to-end on blind Comex inputs and score against ``oracle``."""
    path = Path(legajo_path)
    assert_no_blind_leak(path)

    prov = provider if provider is not None else RulesFallback()
    prep = _import_case_prepare(
        JobRequest(brief="validacion ciega din", data_path=str(path), params=dict(params or {})),
        prov,
    )
    if prep.status != "ok" or not isinstance(prep.payload, dict):
        raise ValueError(f"No se pudo preparar el legajo ciego: {prep.messages}")

    for row in prep.payload.get("slices") or ():
        if str(row.get("doc_type") or "").strip().lower() == "customs_entry":
            raise BlindLeakError("BLIND_LEAK_DETECTED: slice con doc_type='customs_entry' en payload.")

    case: ImportCase = icj.run(prep.payload, params)
    qa_issues = icj.verify(case)

    fx = (
        FxSnapshot("USD", "CLP", customs_rate=oracle.dolar_aduanero_clp, spot_rate=oracle.dolar_aduanero_clp)
        if oracle.dolar_aduanero_clp is not None
        else None
    )
    sh = shipment_from_import_case(
        case,
        shipment_id=oracle.case_id,
        mode=oracle.mode,
        uninsured=oracle.uninsured,
        fx=fx,
        threshold_rule=threshold_rule,
    )
    val = valuate_shipment(sh, reporting_currency="USD")

    failures: list[str] = []
    if qa_issues:
        failures.append(f"import_case_job.verify fallo: {qa_issues}")
    if val.status != "PASSED":
        failures.append(f"valuate_shipment status={val.status}, missing={val.missing_columns}")
        return BlindValidationResult(
            case_id=oracle.case_id,
            verdict="FAIL",
            fuente_grado=oracle.fuente_grado,
            taint_status=case.taint_status,
            broker_handoff_required=True,
            regime=val.regime,
            comparisons=(),
            failures=tuple(failures),
            detected_conflicts=tuple(f"{c.field}:{c.code or c.reason}" for c in case.conflicts),
            missing_items=tuple(f"{m.kind}:{m.name}" for m in case.missing),
            clp_summary={},
        )

    money_cmp, money_fail, (cif_m, av_m, iva_m) = _compare_money_metrics(oracle, val)
    phys_cmp, phys_fail = _compare_physical_and_flags(oracle, case, val)
    failures.extend(money_fail)
    failures.extend(phys_fail)
    clp_summary = _build_clp_summary(oracle, cif_m, av_m, iva_m)

    return BlindValidationResult(
        case_id=oracle.case_id,
        verdict="PASS" if not failures else "FAIL",
        fuente_grado=oracle.fuente_grado,
        taint_status=case.taint_status,
        broker_handoff_required=bool(val.broker_handoff and val.broker_handoff.required),
        regime=val.regime,
        comparisons=tuple([*money_cmp, *phys_cmp]),
        failures=tuple(failures),
        detected_conflicts=tuple(f"{c.field}:{c.code or c.reason}" for c in case.conflicts),
        missing_items=tuple(f"{m.kind}:{m.name}" for m in case.missing),
        clp_summary=clp_summary,
    )


def _assert_no_forbidden_slice_keys(data: Mapping[str, object], context: str) -> None:
    if str(data.get("doc_type") or "").strip().lower() == "customs_entry":
        raise BlindLeakError(f"BLIND_LEAK_DETECTED: {context} contiene doc_type='customs_entry'.")
    for key in data:
        if _norm_din_key(key) in _FORBIDDEN_SLICE_KEYS:
            raise BlindLeakError(
                f"BLIND_LEAK_DETECTED: {context} contiene campo prohibido de DIN ({key!r})."
            )
    for seq_key in ("lines", "items"):
        raw_seq = data.get(seq_key)
        if isinstance(raw_seq, (list, tuple)):
            for idx, item in enumerate(raw_seq):
                if isinstance(item, Mapping):
                    _assert_no_forbidden_slice_keys(item, f"{context}.{seq_key}[{idx}]")


def _pick_slice_decimal(data: Mapping[str, object], keys: tuple[str, ...]) -> Decimal | None:
    for key in keys:
        if key in data and data[key] not in (None, ""):
            return Decimal(str(data[key]).strip())
    return None


def _pick_slice_e6(
    data: Mapping[str, object],
    e6_keys: tuple[str, ...],
    dec_keys: tuple[str, ...],
) -> int | None:
    for key in e6_keys:
        if key in data and data[key] is not None:
            return int(data[key])  # type: ignore[arg-type]
    dec = _pick_slice_decimal(data, dec_keys)
    return None if dec is None else decimal_to_e6(dec)


def _normalize_slice_mode(raw: object) -> FreightMode:
    u = str(raw or "FCL").strip().upper()
    if u in ("FCL", "LCL", "AIR", "COURIER"):
        return u  # type: ignore[return-value]
    if "AIR" in u or "AER" in u:
        return "AIR"
    if "COUR" in u or "PARCEL" in u:
        return "COURIER"
    if "LCL" in u or "CONSOL" in u:
        return "LCL"
    return "FCL"


def _pick_slice_duty_rate(item: Mapping[str, object]) -> Decimal | None:
    for key in ("duty_rate", "ad_valorem_rate", "ADVAL-ALA", "ADVAL_ALA"):
        if key in item and item[key] not in (None, ""):
            raw_str = str(item[key]).strip()
            if raw_str.endswith("%"):
                return Decimal(raw_str[:-1].strip()) / Decimal("100")
            return Decimal(raw_str)
    return None


def _build_slice_line(
    item: Mapping[str, object],
    idx: int,
    sid: str,
    fb_gross: Decimal | None,
    fb_vol: Decimal | None,
    fb_tlc: bool,
) -> ShipmentLine:
    sku_id = str(item.get("sku_id") or item.get("sku") or item.get("DNOMBRE") or f"{sid}-L{idx + 1}").strip()
    qty = _pick_slice_decimal(item, ("qty", "quantity", "total_qty", "CANT-MERC", "CANT_MERC")) or Decimal("1")
    up_e6 = _pick_slice_e6(
        item,
        ("invoice_unit_price_e6",),
        ("unit_price", "invoice_unit_price", "price", "PRE-UNIT", "PRE_UNIT"),
    )
    if up_e6 is None:
        tot = _pick_slice_decimal(item, ("line_total", "fob_usd", "fob", "FOB", "total_value"))
        if tot is None:
            raise ValueError(f"commercial_slice linea {idx} sin unit_price ni fob")
        up_e6 = decimal_to_e6(tot / qty)
    gross = _pick_slice_decimal(item, ("gross_weight_kg", "gross_weight", "peso_bruto_kg", "TOT_PESO")) or fb_gross
    vol = _pick_slice_decimal(item, ("volume_m3", "cbm", "total_cbm")) or fb_vol
    cw = _pick_slice_decimal(item, ("chargeable_weight_kg", "chargeable_weight"))
    hs_raw = item.get("hs_code") or item.get("hts_code") or item.get("ARANC-NAC") or item.get("ARANC_NAC")
    hs = str(hs_raw).strip() if hs_raw not in (None, "") else None
    return ShipmentLine(
        sku_id=sku_id,
        qty=qty,
        invoice_unit_price_e6=up_e6,
        gross_weight_kg=gross,
        volume_m3=vol,
        chargeable_weight_kg=cw,
        hs_code=hs,
        duty_rate=_pick_slice_duty_rate(item),
        tlc_origin_certified=bool(item.get("tlc_origin_certified", fb_tlc)),
        requires_sanitary_clearance=bool(item.get("requires_sanitary_clearance", False)),
        sanitary_authority=str(item.get("sanitary_authority") or "").strip().upper(),
        is_hazmat=bool(item.get("is_hazmat", False)),
    )


def _shipment_from_commercial_slice(
    commercial_slice: Mapping[str, object],
    oracle: DinOracle,
    threshold_rule: CustomsThresholdRule,
) -> ImportShipment:
    sid = str(commercial_slice.get("shipment_id") or commercial_slice.get("case_id") or oracle.case_id)
    mode = _normalize_slice_mode(commercial_slice.get("mode") or oracle.mode)
    incoterm = str(commercial_slice.get("incoterm") or "FOB").strip().upper()
    currency = str(commercial_slice.get("currency") or "USD").strip().upper()
    freight_e6 = _pick_slice_e6(
        commercial_slice,
        ("international_freight_e6",),
        ("international_freight", "freight_usd", "freight", "flete", "FLETE"),
    )
    ins_e6 = _pick_slice_e6(
        commercial_slice,
        ("international_insurance_e6",),
        ("international_insurance", "insurance_usd", "insurance", "seguro", "SEGURO"),
    )
    uninsured = bool(commercial_slice.get("uninsured", oracle.uninsured))
    pre_e6 = _pick_slice_e6(commercial_slice, ("origin_precarriage_e6",), ("origin_precarriage",)) or 0
    inland_e6 = _pick_slice_e6(commercial_slice, ("post_import_inland_deduction_e6",), ("post_import_inland",)) or 0
    ddp_e6 = _pick_slice_e6(commercial_slice, ("post_import_duties_included_e6",), ("post_import_duties",)) or 0
    fx = (
        FxSnapshot("USD", "CLP", customs_rate=oracle.dolar_aduanero_clp, spot_rate=oracle.dolar_aduanero_clp)
        if oracle.dolar_aduanero_clp is not None
        else None
    )

    hdr_gross = _pick_slice_decimal(commercial_slice, ("gross_weight_kg", "gross_weight", "peso_bruto_kg", "TOT_PESO"))
    hdr_vol = _pick_slice_decimal(commercial_slice, ("volume_m3", "cbm", "total_cbm"))
    hdr_tlc = bool(commercial_slice.get("tlc_origin_certified", False))

    raw_lines = commercial_slice.get("lines") or commercial_slice.get("items")
    if isinstance(raw_lines, (list, tuple)) and raw_lines:
        only_one = len(raw_lines) == 1
        built_lines = tuple(
            _build_slice_line(
                ln,
                idx,
                sid,
                hdr_gross if only_one else None,
                hdr_vol if only_one else None,
                hdr_tlc,
            )
            for idx, ln in enumerate(raw_lines)
        )
    else:
        built_lines = (_build_slice_line(commercial_slice, 0, sid, hdr_gross, hdr_vol, hdr_tlc),)

    return ImportShipment(
        shipment_id=sid,
        mode=mode,
        incoterm=incoterm,
        currency=currency,
        lines=built_lines,
        international_freight_e6=freight_e6,
        international_insurance_e6=ins_e6,
        uninsured=uninsured,
        origin_precarriage_e6=pre_e6,
        post_import_inland_deduction_e6=inland_e6,
        post_import_duties_included_e6=ddp_e6,
        fx=fx,
        threshold_rule=threshold_rule,
    )


def validate_blind_din_commercial_slice(
    commercial_slice: Mapping[str, object],
    oracle: DinOracle,
    *,
    threshold_rule: CustomsThresholdRule = CL_LEY_21713_RULE,
    tolerance_usd: Decimal = Decimal("1.00"),
) -> BlindValidationResult:
    """Validate a commercial-only slice against ``oracle``, blocking any DIN target leak."""
    _assert_no_forbidden_slice_keys(commercial_slice, "commercial_slice")
    sh = _shipment_from_commercial_slice(commercial_slice, oracle, threshold_rule)
    val = valuate_shipment(sh, reporting_currency="USD")
    if val.status != "PASSED":
        return BlindValidationResult(
            case_id=oracle.case_id,
            verdict="FAIL",
            fuente_grado=oracle.fuente_grado,
            taint_status="CLEAN_COMMERCIAL_SLICE",
            broker_handoff_required=True,
            regime=val.regime,
            comparisons=(),
            failures=(f"valuate_shipment status={val.status}, missing={val.missing_columns}",),
            detected_conflicts=(),
            missing_items=tuple(f"field:{m}" for m in val.missing_columns),
            clp_summary={},
        )

    money_cmp, failures, (cif_m, av_m, iva_m) = _compare_money_metrics(
        oracle,
        val,
        fob_tolerance_usd=tolerance_usd,
        tolerance_usd=tolerance_usd,
    )
    if oracle.expect_theoretical_insurance_2pct is not None:
        ok_th = val.theoretical_insurance_applied == oracle.expect_theoretical_insurance_2pct
        if not ok_th:
            failures.append(
                f"theoretical_insurance_applied={val.theoretical_insurance_applied} != "
                f"{oracle.expect_theoretical_insurance_2pct}"
            )
        money_cmp.append(
            FieldComparison(
                "theoretical_insurance_2pct",
                "bool",
                str(oracle.expect_theoretical_insurance_2pct),
                str(val.theoretical_insurance_applied),
                "0" if ok_th else "1",
                "exact",
                ok_th,
            )
        )
    clp_summary = _build_clp_summary(oracle, cif_m, av_m, iva_m)
    return BlindValidationResult(
        case_id=oracle.case_id,
        verdict="PASS" if not failures else "FAIL",
        fuente_grado=oracle.fuente_grado,
        taint_status="CLEAN_COMMERCIAL_SLICE",
        broker_handoff_required=bool(val.broker_handoff and val.broker_handoff.required),
        regime=val.regime,
        comparisons=tuple(money_cmp),
        failures=tuple(failures),
        detected_conflicts=(),
        missing_items=(),
        clp_summary=clp_summary,
    )


def render_markdown(res: BlindValidationResult) -> str:
    lines = [
        f"# Acta de Validación Ciega DIN — {res.case_id}",
        "",
        f"* **Veredicto:** **{res.verdict}**",
        f"* **Grado de fuente del oráculo:** `{res.fuente_grado}`",
        f"* **Estado taint:** `{res.taint_status}` · **Régimen:** `{res.regime}` · **BrokerHandoff:** `{res.broker_handoff_required}`",
        "",
        "## Cuadratura contra oráculo DIN (sin fuga de entrada)",
        "",
        "| Métrica | Unidad | Oráculo DIN | Salida Kern | |Δ| | Tolerancia | Estado |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in res.comparisons:
        lines.append(
            f"| `{c.metric}` | {c.unit} | {c.oracle} | {c.model} | {c.delta} | {c.tolerance} | {'PASS' if c.passed else 'FAIL'} |"
        )
    if res.clp_summary:
        lines.extend([
            "",
            "## Equivalente en CLP (Dólar Aduanero)",
            "",
            f"* **Dólar Aduanero:** `{res.clp_summary['dolar_aduanero_clp']}` CLP/USD",
            f"* **CIF CLP:** `${int(res.clp_summary['cif_clp']):,}` CLP",
            f"* **Ad Valorem (Cód. 223):** `${int(res.clp_summary['ad_valorem_cod223_clp']):,}` CLP",
            f"* **IVA Aduanero (Cód. 178):** `${int(res.clp_summary['iva_cod178_clp']):,}` CLP",
            f"* **Total Giro TGR:** `${int(res.clp_summary['total_giro_tgr_clp']):,}` CLP",
        ])
    if res.detected_conflicts:
        lines.extend(["", "## Conflictos detectados", *[f"- `{x}`" for x in res.detected_conflicts]])
    if res.missing_items:
        lines.extend(["", "## Faltantes detectados", *[f"- `{x}`" for x in res.missing_items]])
    if res.failures:
        lines.extend(["", "## Fallas", *[f"- {f}" for f in res.failures]])
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validación ciega de legajo Comex contra oráculo DIN Chile.")
    parser.add_argument("--legajo", required=True, help="Archivo JSON/PDF o carpeta con el legajo SIN la DIN.")
    parser.add_argument("--din-oracle", required=True, help="JSON con los totales oficiales de la DIN de contraste.")
    parser.add_argument("--out-json", help="Ruta opcional para guardar el resultado JSON.")
    parser.add_argument("--out-md", help="Ruta opcional para guardar el acta Markdown.")
    args = parser.parse_args(argv)

    oracle_data = json.loads(Path(args.din_oracle).read_text(encoding="utf-8"))
    oracle = DinOracle.from_dict(oracle_data)
    try:
        res = run_blind_validation(args.legajo, oracle)
    except BlindLeakError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.out_json:
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_json).write_text(json.dumps(asdict(res), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if args.out_md:
        Path(args.out_md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_md).write_text(render_markdown(res), encoding="utf-8")

    print(f"[{res.verdict}] {res.case_id} ({res.fuente_grado}) | conflicts={len(res.detected_conflicts)} | failures={len(res.failures)}")
    for f in res.failures:
        print(f"  FAIL: {f}", file=sys.stderr)
    return 0 if res.verdict == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
