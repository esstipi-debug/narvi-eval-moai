"""Pruebas del arnés de validación ciega contra DIN Chile y guardia anti-fuga."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from scripts.validacion_ciega_din import (
    BlindLeakError,
    DinOracle,
    main,
    run_blind_validation,
)


def _write_bundle(path: Path, docs: list[dict], *, regime: str = "chile_import") -> Path:
    path.write_text(json.dumps({"regime": regime, "documents": docs}, indent=2), encoding="utf-8")
    return path


def _public_din_docs() -> list[dict]:
    return [
        {
            "doc_type": "commercial_invoice",
            "source": "public-inv",
            "fields": {
                "invoice_no": "INV-PUB-01",
                "invoice_date": "2026-10-15",
                "seller": "Shenzhen Technology Ltd",
                "buyer": "Ejemplo Importadora SpA",
                "rut_importador": "76.123.456-0",
                "incoterm": "FOB",
                "currency": "USD",
                "total_value": "1876.92",
                "total_qty": "100",
                "freight": "828.00",
                "insurance": "1.06",
                "hs_code": "8517.62.00",
                "country_of_origin": "CN",
            },
        },
        {
            "doc_type": "packing_list",
            "source": "public-pl",
            "fields": {
                "total_qty": "100",
                "carton_count": "12",
                "gross_weight": "450",
                "net_weight": "410",
                "total_cbm": "2.40",
                "country_of_origin": "CN",
            },
        },
        {
            "doc_type": "bill_of_lading",
            "source": "public-bl",
            "fields": {
                "bl_no": "COSU6391827450",
                "container_no": "MSCU5285725",
                "vessel_voyage": "COSCO PACIFIC 10E",
                "pol": "CNSZX",
                "pod": "CLSAI",
                "incoterm": "FOB",
                "shipper": "Shenzhen Technology Ltd",
                "consignee": "Ejemplo Importadora SpA",
                "gross_weight": "450",
            },
        },
    ]


def test_blind_leak_guard_rejects_din_in_input_folder(tmp_path: Path) -> None:
    folder = tmp_path / "legajo"
    folder.mkdir()
    _write_bundle(folder / "documents.json", _public_din_docs())
    (folder / "din_real.pdf").write_bytes(b"%PDF-1.4 dummy")

    oracle = DinOracle(
        case_id="LEAK-1",
        fob_usd=Decimal("1876.92"),
        freight_usd=Decimal("828.00"),
        insurance_usd=Decimal("1.06"),
        cif_usd=Decimal("2705.98"),
        ad_valorem_usd=Decimal("162.36"),
        iva_usd=Decimal("544.98"),
    )
    with pytest.raises(BlindLeakError, match="BLIND_LEAK_DETECTED"):
        run_blind_validation(folder, oracle)

    # Also reject a JSON slice carrying doc_type='customs_entry'
    bundle_leak = tmp_path / "leak.json"
    _write_bundle(bundle_leak, [*_public_din_docs(), {"doc_type": "customs_entry", "fields": {"entry_no": "123", "hts_code": "8517.62"}}])
    with pytest.raises(BlindLeakError, match="BLIND_LEAK_DETECTED"):
        run_blind_validation(bundle_leak, oracle)


def test_blind_validation_public_chile_din_oracle_passes(tmp_path: Path) -> None:
    legajo = _write_bundle(tmp_path / "documents.json", _public_din_docs())
    oracle = DinOracle(
        case_id="DIN-CL-PUBLICA-CTRL",
        fob_usd=Decimal("1876.92"),
        freight_usd=Decimal("828.00"),
        insurance_usd=Decimal("1.06"),
        cif_usd=Decimal("2705.98"),
        ad_valorem_usd=Decimal("162.36"),
        iva_usd=Decimal("544.98"),
        mode="FCL",
        dolar_aduanero_clp=Decimal("857.59"),
        gross_weight_kg=Decimal("450"),
        carton_count=12,
        fuente_grado="[R]",
    )
    res = run_blind_validation(legajo, oracle)
    assert res.verdict == "PASS"
    assert res.failures == ()
    by_m = {c.metric: c for c in res.comparisons}
    assert by_m["fob_usd"].delta == "0.00"
    assert by_m["cif_usd"].delta == "0.00"
    assert by_m["ad_valorem_usd"].delta == "0.00"
    assert by_m["iva_usd"].delta == "0.00"
    assert res.clp_summary["ad_valorem_cod223_clp"] in {"139237", "139238"}
    assert res.clp_summary["iva_cod178_clp"] in {"467369", "467370"}


def test_blind_validation_theoretical_2pct_insurance_and_tlc_zero_av(tmp_path: Path) -> None:
    # 1. FOB sin seguro con uninsured=True -> 2% teórico CNA ($1,440 sobre $72,000)
    docs_unins = _public_din_docs()
    docs_unins[0]["fields"]["total_value"] = "72000.00"
    docs_unins[0]["fields"]["freight"] = "3800.00"
    docs_unins[0]["fields"].pop("insurance")
    docs_unins[0]["fields"]["uninsured"] = True
    legajo_u = _write_bundle(tmp_path / "unins.json", docs_unins)
    # CIF = 72000 + 3800 + 1440 = 77240; AV 6% = 4634.40; IVA 19%*(77240+4634.40) = 15556.14
    oracle_u = DinOracle(
        case_id="DIN-THEO-2PCT",
        fob_usd=Decimal("72000.00"),
        freight_usd=Decimal("3800.00"),
        insurance_usd=Decimal("1440.00"),
        cif_usd=Decimal("77240.00"),
        ad_valorem_usd=Decimal("4634.40"),
        iva_usd=Decimal("15556.14"),
        uninsured=True,
        expect_theoretical_insurance_2pct=True,
    )
    res_u = run_blind_validation(legajo_u, oracle_u)
    assert res_u.verdict == "PASS"

    # 2. Certificado de Origen válido -> Ad Valorem 0%, IVA 19% sobre CIF
    docs_tlc = _public_din_docs()
    docs_tlc.append({
        "doc_type": "certificate_of_origin",
        "source": "public-co",
        "fields": {
            "country_of_origin": "CN",
            "hs_code": "8517.62",
            "exporter": "Shenzhen Technology Ltd",
            "consignee": "Ejemplo Importadora SpA",
        },
    })
    legajo_t = _write_bundle(tmp_path / "tlc.json", docs_tlc)
    oracle_t = DinOracle(
        case_id="DIN-TLC-ZERO",
        fob_usd=Decimal("1876.92"),
        freight_usd=Decimal("828.00"),
        insurance_usd=Decimal("1.06"),
        cif_usd=Decimal("2705.98"),
        ad_valorem_usd=Decimal("0.00"),
        iva_usd=Decimal("514.14"),  # 19% * 2705.98
    )
    res_t = run_blind_validation(legajo_t, oracle_t)
    assert res_t.verdict == "PASS"


def test_blind_validation_captures_expected_real_conflicts(tmp_path: Path) -> None:
    docs = _public_din_docs()
    docs[2]["fields"]["gross_weight"] = "495"  # B/L discrepa con Packing List (450 kg)
    legajo = _write_bundle(tmp_path / "conflict.json", docs)
    oracle = DinOracle(
        case_id="DIN-CONF-1",
        fob_usd=Decimal("1876.92"),
        freight_usd=Decimal("828.00"),
        insurance_usd=Decimal("1.06"),
        cif_usd=Decimal("2705.98"),
        ad_valorem_usd=Decimal("162.36"),
        iva_usd=Decimal("544.98"),
        gross_weight_kg=Decimal("450"),
        expected_conflict_fields=("gross_weight",),
    )
    res = run_blind_validation(legajo, oracle)
    assert res.verdict == "PASS"
    assert any("gross_weight" in c for c in res.detected_conflicts)


def test_blind_validation_fails_when_cif_or_weight_drifts_past_tolerance(tmp_path: Path) -> None:
    legajo = _write_bundle(tmp_path / "documents.json", _public_din_docs())
    oracle_bad = {
        "case_id": "DIN-FAIL-DRIFT",
        "fob_usd": "1876.92",
        "freight_usd": "828.00",
        "insurance_usd": "1.06",
        "cif_usd": "2710.98",  # +$5 drift -> fails <= $1.00 tolerance
        "ad_valorem_usd": "162.36",
        "iva_usd": "544.98",
        "gross_weight_kg": "451",  # +1 kg drift -> fails == 0 tolerance
    }
    oracle_file = tmp_path / "oracle.json"
    oracle_file.write_text(json.dumps(oracle_bad), encoding="utf-8")
    rc = main(["--legajo", str(legajo), "--din-oracle", str(oracle_file)])
    assert rc == 1
