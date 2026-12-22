"""Pruebas de marca blanca para el libro gemelo (``src/excel_twin.py``)."""

from __future__ import annotations

import pytest
from openpyxl import load_workbook

from jobs import excel_replenishment_job as job
from src import excel_twin as twin
from src import planilla_mirror as pm
from src.deliverable import DEFAULT_BRANDING, Branding
from webapp import cockpit_samples as samples

BRAND = twin.TwinBrand(
    prefix="AcmeFDD",
    file_suffix="acmefdd",
    engine_label="Acme Advisory",
    column_label="campo_modelo",
    tab_color="0F766E",
)


def _branded_twin(tmp_path, sample_id="trampas", *, decision=None, **run_kwargs):
    src = samples.build_sample(sample_id, tmp_path)
    payload = job.prepare(str(src), {})
    report = job.run(payload, **run_kwargs)
    dest = tmp_path / twin.twin_name(src.name, brand=BRAND)
    result = twin.build_twin(
        src,
        dest,
        payload=payload,
        report=report,
        mirror=pm.build_mirror(src, payload),
        decision=decision,
        brand=BRAND,
    )
    return src, report, result


def test_twin_name_y_validacion_brand() -> None:
    assert twin.twin_name("planilla.xlsx", brand=BRAND) == "planilla.acmefdd.xlsx"
    assert twin.twin_name("planilla.acmefdd.xlsx", brand=BRAND) == "planilla.acmefdd.xlsx"
    assert twin.twin_name("planilla.xlsx") == "planilla.narvi.xlsx"

    with pytest.raises(ValueError):
        twin.TwinBrand(prefix="1BadPrefix")
    with pytest.raises(ValueError):
        twin.TwinBrand(prefix="TooLongSheetPrefixNameForExcel")
    with pytest.raises(ValueError):
        twin.TwinBrand(file_suffix="BAD_SUFFIX")
    with pytest.raises(ValueError):
        twin.TwinBrand(tab_color="ZZZZZZ")
    with pytest.raises(ValueError):
        twin.TwinBrand(engine_label="   ")
    with pytest.raises(ValueError):
        twin.TwinBrand(column_label="")


@pytest.mark.parametrize("sample_id", ["trampas", "cobertura", "repuestos"])
def test_gemelo_marca_blanca_hojas_formulas_y_cero_fuga_interna(tmp_path, sample_id: str) -> None:
    _src, report, result = _branded_twin(tmp_path, sample_id)
    wb = load_workbook(result.path)

    assert result.sheets == ("AcmeFDD_Datos", "AcmeFDD_Propuesta", "AcmeFDD_Calidad", "AcmeFDD_Mapa")
    assert wb.sheetnames[-4:] == list(result.sheets)
    assert "AcmeFDDDatos" in wb["AcmeFDD_Datos"].tables

    propuesta = wb["AcmeFDD_Propuesta"]
    for row in range(2, propuesta.max_row + 1):
        formula = propuesta[f"L{row}"].value
        if formula is not None:
            assert "AcmeFDD_Mapa!$B$" in formula
            assert "Narvi_Mapa" not in formula

    calidad = wb["AcmeFDD_Calidad"]
    assert calidad["D1"].value == "que_hizo_acme_advisory"
    calidad_keys = {calidad[f"A{r}"].value for r in range(1, calidad.max_row + 1) if calidad[f"A{r}"].value}
    assert "hojas_acmefdd_reemplazadas" in calidad_keys

    mapa = wb["AcmeFDD_Mapa"]
    mapa_headers = [cell.value for cell in mapa[10]]
    assert mapa_headers[0] == "campo_modelo"

    for sheet_name in result.sheets:
        ws = wb[sheet_name]
        assert ws.sheet_properties.tabColor.rgb.endswith("0F766E")
        assert "narvi" not in sheet_name.lower() and "kern" not in sheet_name.lower()
        for tname in ws.tables:
            assert "narvi" not in tname.lower() and "kern" not in tname.lower()
        for row in ws.iter_rows(values_only=True):
            for val in row:
                if val is not None:
                    text = str(val)
                    assert "narvi" not in text.lower(), f"Leak en {sheet_name}: {text}"
                    assert "kern" not in text.lower(), f"Leak en {sheet_name}: {text}"

    # Verifica también line_evidence con origen optimizado y marca blanca.
    sample_line = next(
        (ln for ln in report.lines if ln.trigger is not None and ln.position < ln.trigger),
        next(ln for ln in report.lines),
    )
    fake_opt = type(sample_line)(**{**sample_line.__dict__, "source": "kern_optimized"})
    ev = twin.line_evidence(
        fake_opt,
        mode=report.mode,
        cover_periods=report.cover_periods,
        order_up_to_factor=report.order_up_to_factor,
        brand=BRAND,
    )
    assert "narvi" not in ev["rule"].lower() and "kern" not in ev["rule"].lower()
    assert "kern" not in ev["steps"].lower()
    if fake_opt.trigger is not None and fake_opt.position < fake_opt.trigger:
        assert ev["rule"] == "politica-acme_advisory"
        assert "Acme Advisory" in ev["steps"]


def test_reemplazo_idempotente_de_hojas_marca_blanca(tmp_path) -> None:
    _src, _report, primero = _branded_twin(tmp_path, "trampas")
    payload = job.prepare(str(primero.path), {})
    segundo = twin.build_twin(
        primero.path,
        tmp_path / "segundo" / "out.acmefdd.xlsx",
        payload=payload,
        report=job.run(payload),
        mirror=pm.build_mirror(primero.path, payload),
        brand=BRAND,
    )
    assert segundo.replaced_sheets == 4
    assert load_workbook(segundo.path).sheetnames[-4:] == list(BRAND.sheet_names)


def test_twin_brand_from_branding_bridge_y_fail_closed() -> None:
    assert twin.TwinBrand.from_branding(DEFAULT_BRANDING) is twin.DEFAULT_TWIN_BRAND

    kern_teal = twin.TwinBrand.from_branding(Branding(name="Kern", primary_color="#0F766E"))
    assert kern_teal == twin.TwinBrand(
        prefix="Kern",
        file_suffix="kern",
        engine_label="kern",
        column_label="campo_kern",
        tab_color="0F766E",
    )

    cafe = twin.TwinBrand.from_branding(Branding(name="Café & Logistics", primary_color="#1D4ED8"))
    assert cafe.prefix == "CafeLogistics"
    assert cafe.file_suffix == "cafe-logistics"
    assert cafe.engine_label == "Café & Logistics"
    assert cafe.engine_slug == "cafe_logistics"
    assert cafe.column_label == "campo_modelo"
    assert cafe.tab_color == "1D4ED8"

    no_color = twin.TwinBrand.from_branding(Branding(name="Summit\u200b Partners", primary_color=None))
    assert no_color.prefix == "SummitPartners"
    assert no_color.file_suffix == "summit-partners"
    assert no_color.tab_color == twin.DEFAULT_TWIN_BRAND.tab_color

    for bad_name in ("123 Corp", "A", "Δ"):
        with pytest.raises(ValueError):
            twin.TwinBrand.from_branding(Branding(name=bad_name))


def test_aud004_regex_backslash_formula_defuse_y_limpieza_narvi(tmp_path) -> None:
    backslash_formula_brand = twin.TwinBrand(
        prefix="SafeBrand",
        file_suffix="safebrand",
        engine_label=r"Acme\1 Advisory",
        column_label="=CMD|calc",
        tab_color="1D4ED8",
    )
    src = samples.build_sample("trampas", tmp_path)
    payload = job.prepare(str(src), {})
    report = job.run(payload)
    mirror = pm.build_mirror(src, payload)
    first_check = mirror.checks[0]
    custom_check = type(first_check)(**{**first_check.__dict__, "detail": "Calculo ejecutado por Kern"})
    custom_mirror = type(mirror)(**{**mirror.__dict__, "checks": (custom_check, *mirror.checks)})

    # 1) engine_label con '\1' no levanta re.error y column_label '=CMD|calc' queda neutralizado.
    safe_dest = tmp_path / twin.twin_name(src.name, brand=backslash_formula_brand)
    twin.build_twin(
        src,
        safe_dest,
        payload=payload,
        report=report,
        mirror=custom_mirror,
        brand=backslash_formula_brand,
    )
    wb_safe = load_workbook(safe_dest)
    assert wb_safe["SafeBrand_Calidad"]["D2"].value == r"Calculo ejecutado por Acme\1 Advisory"
    assert wb_safe["SafeBrand_Mapa"]["A10"].value == "'=CMD|calc"

    # 2) Re-gemelar un .narvi.xlsx bajo marca blanca elimina las hojas Narvi_* previas.
    narvi_dest = tmp_path / twin.twin_name(src.name)
    twin.build_twin(src, narvi_dest, payload=payload, report=report, mirror=mirror)
    assert any(s.startswith("Narvi_") for s in load_workbook(narvi_dest).sheetnames)

    rebranded_dest = tmp_path / twin.twin_name(narvi_dest.name, brand=BRAND)
    rebranded = twin.build_twin(
        narvi_dest,
        rebranded_dest,
        payload=job.prepare(str(narvi_dest), {}),
        report=report,
        mirror=pm.build_mirror(narvi_dest, payload),
        brand=BRAND,
    )
    wb_rebranded = load_workbook(rebranded_dest)
    assert rebranded.replaced_sheets == 4
    assert not any(s.startswith("Narvi_") for s in wb_rebranded.sheetnames)
    assert wb_rebranded.sheetnames[-4:] == list(BRAND.sheet_names)
