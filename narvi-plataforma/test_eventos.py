"""La Plataforma lee los flujos de eventos de los modulos: verificados con el contrato, en orden y sin sellos."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

import recolectar_eventos

AQUI = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("leer_eventos", AQUI / "leer_eventos.py")
lector = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = lector
_spec.loader.exec_module(lector)

FLUJOS = sorted((AQUI / "eventos").glob("*.jsonl"))
pytestmark = pytest.mark.skipif(
    not lector.CONTRATO_POR_DEFECTO.exists(), reason="sin el contrato de Mellon en este equipo"
)


PRODUCTORES_ESPERADOS = {"kern", "costura-de-compras", "mesa-de-negociacion", "mellon"}


def _leer(tmp_path, *flujos: Path) -> tuple[int, Path]:
    salida = tmp_path / "eventos.json"
    codigo = lector.main([*map(str, flujos), "--salida", str(salida)])
    return codigo, salida


def test_las_muestras_de_los_cuatro_productores_verifican(tmp_path):
    codigo, salida = _leer(tmp_path, *FLUJOS)
    assert codigo == 0
    datos = json.loads(salida.read_text(encoding="utf-8"))
    assert datos["contrato"] == "event-envelope/1"
    productores = {flujo["productor"] for flujo in datos["flujos"]}
    assert productores == PRODUCTORES_ESPERADOS
    total = sum(len(ruta.read_text(encoding="utf-8").splitlines()) for ruta in FLUJOS)
    assert len(datos["sobres"]) == total == sum(flujo["sobres"] for flujo in datos["flujos"])


def test_los_sobres_van_en_orden_de_tiempo_y_sin_sellos(tmp_path):
    _, salida = _leer(tmp_path, *FLUJOS)
    texto = salida.read_text(encoding="utf-8")
    sobres = json.loads(texto)["sobres"]
    assert [s["cuando"] for s in sobres] == sorted(s["cuando"] for s in sobres)
    assert all("sello" not in s and s["rol"] for s in sobres)
    assert '"seal"' not in texto


def test_una_cadena_rota_no_se_escribe(tmp_path):
    lineas = FLUJOS[0].read_text(encoding="utf-8").splitlines()
    roto = tmp_path / "roto.jsonl"
    roto.write_text("\n".join([lineas[0], *lineas[2:]]) + "\n", encoding="utf-8")
    codigo, salida = _leer(tmp_path, roto)
    assert codigo == 1
    assert not salida.exists()


def test_un_sobre_editado_no_se_escribe(tmp_path):
    lineas = FLUJOS[0].read_text(encoding="utf-8").splitlines()
    primero = json.loads(lineas[0])
    primero["summary"] = "Editado despues de sellar."
    editado = tmp_path / "editado.jsonl"
    editado.write_text("\n".join([json.dumps(primero), *lineas[1:]]) + "\n", encoding="utf-8")
    codigo, salida = _leer(tmp_path, editado)
    assert codigo == 1
    assert not salida.exists()


def test_eventos_json_es_el_que_sale_de_las_muestras(tmp_path):
    # Como corrida.json y modulos.json: el archivo del repo no se edita a mano, sale de las muestras.
    _, salida = _leer(tmp_path, *FLUJOS)
    nuevo, guardado = json.loads(salida.read_text(encoding="utf-8")), json.loads(
        (AQUI / "eventos.json").read_text(encoding="utf-8")
    )
    nuevo["verificador"].pop("commit"), guardado["verificador"].pop("commit")
    assert nuevo == guardado, "eventos.json quedo viejo: correr `python leer_eventos.py`"


def _productor_copia(nombre: str, esperado: str, archivo: str, lineas: list[str]) -> recolectar_eventos.Productor:
    def _ejecutar(_repo: Path, _stage: Path, salida: Path, _exe: str) -> None:
        salida.write_text("\n".join(lineas) + ("\n" if lineas else ""), encoding="utf-8")

    return recolectar_eventos.Productor(nombre, esperado, archivo, AQUI, _ejecutar)


def test_recolector_falla_cerrado_si_un_productor_rompe_cadena_y_no_pisa_salida(tmp_path):
    kern_lineas = (AQUI / "eventos" / "kern.jsonl").read_text(encoding="utf-8").splitlines()
    costura_lineas = (AQUI / "eventos" / "costura.jsonl").read_text(encoding="utf-8").splitlines()
    tampered = json.loads(costura_lineas[0])
    tampered["summary"] = "Resumen alterado fuera del contrato."
    costura_rota = [json.dumps(tampered), *costura_lineas[1:]]

    salida = tmp_path / "eventos.json"
    salida.write_text('{"marca": "buena"}\n', encoding="utf-8")
    carpeta = tmp_path / "eventos"
    carpeta.mkdir()
    (carpeta / "kern.jsonl").write_text("previo-kern\n", encoding="utf-8")

    prods = [
        _productor_copia("Kern", "kern", "kern.jsonl", kern_lineas),
        _productor_copia("Costura", "costura-de-compras", "costura.jsonl", costura_rota),
    ]
    with pytest.raises(ValueError, match="cadena inválida"):
        recolectar_eventos.recolectar(productores=prods, salida=salida, carpeta_flujos=carpeta)

    assert salida.read_text(encoding="utf-8") == '{"marca": "buena"}\n'
    assert (carpeta / "kern.jsonl").read_text(encoding="utf-8") == "previo-kern\n"
    assert not (carpeta / "costura.jsonl").exists()


def test_recolector_rechaza_flujo_vacio_flotante_productor_incorrecto_y_falla(tmp_path):
    kern_lineas = (AQUI / "eventos" / "kern.jsonl").read_text(encoding="utf-8").splitlines()
    salida = tmp_path / "eventos.json"
    salida.write_text('{"marca": "intacta"}\n', encoding="utf-8")

    # Flujo vacío
    with pytest.raises(ValueError, match="quedó vacío"):
        recolectar_eventos.recolectar(
            productores=[_productor_copia("Kern", "kern", "kern.jsonl", [])],
            salida=salida,
        )

    # Flotante en el JSONL (prohibido por event-envelope/1)
    con_float = kern_lineas[0].replace('"seq":1', '"seq":1.0')
    with pytest.raises(ValueError, match="floating-point"):
        recolectar_eventos.recolectar(
            productores=[_productor_copia("Kern", "kern", "kern.jsonl", [con_float])],
            salida=salida,
        )

    # Productor distinto al declarado
    with pytest.raises(ValueError, match="se esperaba 'mellon'"):
        recolectar_eventos.recolectar(
            productores=[_productor_copia("Mellon", "mellon", "mellon.jsonl", kern_lineas)],
            salida=salida,
        )

    # Falla de subproceso / excepción
    def _falla(_repo: Path, _stage: Path, _salida: Path, _exe: str) -> None:
        raise RuntimeError("productor caido")

    with pytest.raises(RuntimeError, match="productor caido"):
        recolectar_eventos.recolectar(
            productores=[recolectar_eventos.Productor("Kern", "kern", "kern.jsonl", AQUI, _falla)],
            salida=salida,
        )

    assert salida.read_text(encoding="utf-8") == '{"marca": "intacta"}\n'


def test_recolector_genera_y_verifica_los_cuatro_productores_en_vivo(tmp_path):
    repos = (
        recolectar_eventos.KERN_POR_DEFECTO,
        recolectar_eventos.SEAM_POR_DEFECTO,
        recolectar_eventos.MELLON_POR_DEFECTO,
    )
    if not all(r.exists() for r in repos):
        pytest.skip("faltan repositorios productores en este equipo")

    estados_antes = {r: recolectar_eventos._git_status(r) for r in repos}
    salida = tmp_path / "eventos.json"
    carpeta = tmp_path / "flujos"
    codigo = recolectar_eventos.main(["--salida", str(salida), "--carpeta-flujos", str(carpeta)])

    assert codigo == 0
    datos = json.loads(salida.read_text(encoding="utf-8"))
    assert datos["contrato"] == "event-envelope/1"
    assert {f["productor"] for f in datos["flujos"]} == PRODUCTORES_ESPERADOS

    verificador = lector.cargar_verificador(lector.CONTRATO_POR_DEFECTO)
    archivos = sorted(carpeta.glob("*.jsonl"))
    assert {a.name for a in archivos} == {"kern.jsonl", "costura.jsonl", "mesa.jsonl", "mellon.jsonl"}
    for archivo in archivos:
        sobres = verificador.read_jsonl(archivo)
        assert sobres and verificador.verify_stream(sobres) == []
        assert verificador.main(["verify", str(archivo)]) == 0
    for r in repos:
        assert recolectar_eventos._git_status(r) == estados_antes[r]


def _sellar_muestra_gobernanza(verificador) -> list[str]:
    base = {
        "producer": "kern",
        "stream": "operacion",
        "occurred_at": "2026-11-22T13:10:00Z",
        "recorded_at": "2026-11-22T13:10:00Z",
    }
    crudos = [
        {
            **base,
            "event_id": "dep:wf-repo:capped:1",
            "event_type": "governance.deployment_level.capped",
            "kind": "record",
            "actor": {"type": "system", "role": "governance-engine", "seal": None},
            "objects": [{"type": "workflow", "id": "wf-repo"}],
            "summary": "Workflow wf-repo capped at L2 (max L3): deployment_level_capped_to_t2",
            "signature_ref": None,
            "payload": {
                "workflow_id": "wf-repo",
                "action": "capped",
                "level": 2,
                "max_allowed_level": 3,
                "reason_code": "deployment_level_capped_to_t2",
            },
        },
        {
            **base,
            "event_id": "dep:wf-compras:demoted:2",
            "event_type": "governance.deployment_level.demoted",
            "kind": "alert",
            "actor": {"type": "system", "role": "governance-engine", "seal": None},
            "objects": [{"type": "workflow", "id": "wf-compras"}],
            "summary": "Workflow wf-compras demoted at L1 (max L3): unwind_spike",
            "signature_ref": None,
            "payload": {
                "workflow_id": "wf-compras",
                "action": "demoted",
                "level": 1,
                "max_allowed_level": 3,
                "reason_code": "unwind_spike",
            },
        },
        {
            **base,
            "event_id": "shift:compras:dia:1",
            "event_type": "governance.shift_load.throttled",
            "kind": "alert",
            "actor": {"type": "system", "role": "shift-load-breaker", "seal": None},
            "objects": [{"type": "shift", "id": "compras:dia"}],
            "summary": "Shift compras:dia THROTTLED_DIGEST: pending=14, expiry=2400bps, after_hours=1200bps",
            "signature_ref": None,
            "payload": {
                "workflow_class": "compras",
                "shift_id": "dia",
                "state": "THROTTLED_DIGEST",
                "trigger_reasons": ["pending_t2_above_budget", "after_hours_share_above_budget"],
                "pending_t2_count": 14,
                "reviews_last_hour": 12,
                "ttl_expiry_rate_bps": 2400,
                "after_hours_share_bps": 1200,
                "materiality_floor_minor": 50000,
            },
        },
        {
            **base,
            "event_id": "shift:recepcion:noche:2",
            "event_type": "governance.shift_load.saturated",
            "kind": "alert",
            "actor": {"type": "system", "role": "shift-load-breaker", "seal": None},
            "objects": [{"type": "shift", "id": "recepcion:noche"}],
            "summary": "Shift recepcion:noche SATURATED_PAUSE: pending=28, expiry=5500bps, after_hours=1800bps",
            "signature_ref": None,
            "payload": {
                "workflow_class": "recepcion",
                "shift_id": "noche",
                "state": "SATURATED_PAUSE",
                "trigger_reasons": ["pending_t2_saturation_threshold", "ttl_expiry_saturation_threshold"],
                "pending_t2_count": 28,
                "reviews_last_hour": 24,
                "ttl_expiry_rate_bps": 5500,
                "after_hours_share_bps": 1800,
                "materiality_floor_minor": 50000,
            },
        },
        {
            **base,
            "event_id": "lock:lk-104:acquired:1",
            "event_type": "governance.intervention_lock.acquired",
            "kind": "signature",
            "actor": {"type": "person", "role": "operator-assure", "seal": "a" * 64},
            "objects": [{"type": "entity", "id": "erp:SKU-104"}],
            "summary": "Intervention lock lk-104 acquired on erp:SKU-104.punto_de_pedido",
            "signature_ref": "sig:lk-104",
            "payload": {
                "lock_id": "lk-104",
                "target": "erp",
                "entity_id": "SKU-104",
                "field": "punto_de_pedido",
                "duty_class": "assure",
                "reason_code": "manual_override",
                "created_at_epoch": 1795353000,
                "expires_at_epoch": 1795612200,
            },
        },
        {
            **base,
            "event_id": "lock:lk-104:blocked_overwrite:2",
            "event_type": "governance.intervention_lock.blocked_overwrite",
            "kind": "alert",
            "actor": {"type": "system", "role": "governance-engine", "seal": None},
            "objects": [{"type": "entity", "id": "erp:SKU-104"}],
            "summary": "Blocked automated overwrite against active lock lk-104 (manual_override)",
            "signature_ref": None,
            "payload": {
                "lock_id": "lk-104",
                "target": "erp",
                "entity_id": "SKU-104",
                "field": "punto_de_pedido",
                "duty_class": "assure",
                "reason_code": "manual_override",
                "created_at_epoch": 1795353000,
                "expires_at_epoch": 1795612200,
            },
        },
        {
            **base,
            "event_id": "lock:lk-207:acquired:3",
            "event_type": "governance.intervention_lock.acquired",
            "kind": "signature",
            "actor": {"type": "person", "role": "operator-shape", "seal": "b" * 64},
            "objects": [{"type": "entity", "id": "erp:SKU-207"}],
            "summary": "Intervention lock lk-207 acquired on erp:SKU-207.stock_seguridad",
            "signature_ref": "sig:lk-207",
            "payload": {
                "lock_id": "lk-207",
                "target": "erp",
                "entity_id": "SKU-207",
                "field": "stock_seguridad",
                "duty_class": "shape",
                "reason_code": "supplier_exception",
                "created_at_epoch": 1795353000,
                "expires_at_epoch": 1795612200,
            },
        },
        {
            **base,
            "event_id": "lock:lk-207:released:4",
            "event_type": "governance.intervention_lock.released",
            "kind": "signature",
            "actor": {"type": "person", "role": "operator-shape", "seal": "b" * 64},
            "objects": [{"type": "entity", "id": "erp:SKU-207"}],
            "summary": "Intervention lock lk-207 released on erp:SKU-207.stock_seguridad",
            "signature_ref": "sig:lk-207-rel",
            "payload": {
                "lock_id": "lk-207",
                "target": "erp",
                "entity_id": "SKU-207",
                "field": "stock_seguridad",
                "duty_class": "shape",
                "reason_code": "supplier_exception",
                "created_at_epoch": 1795353000,
                "expires_at_epoch": 1795612200,
            },
        },
    ]
    previo = None
    sellados = []
    for ev in crudos:
        previo = verificador.seal(ev, previo)
        sellados.append(verificador.canonical(previo).decode("utf-8"))
    return sellados


def test_lector_ingiere_limites_gobernanza_y_omite_sellos(tmp_path):
    verificador = lector.cargar_verificador(lector.CONTRATO_POR_DEFECTO)
    lineas = _sellar_muestra_gobernanza(verificador)
    flujo = tmp_path / "kern_gov.jsonl"
    flujo.write_text("\n".join(lineas) + "\n", encoding="utf-8")
    assert verificador.verify_stream(verificador.read_jsonl(flujo)) == []

    codigo, salida = _leer(tmp_path, flujo)
    assert codigo == 0
    texto = salida.read_text(encoding="utf-8")
    assert '"seal"' not in texto
    datos = json.loads(texto)
    lim = datos["limites_gobernanza"]
    res = lim["resumen"]

    assert res["total_eventos"] == 8
    assert res["workflows_total"] == 2
    assert res["workflows_degradados"] == 1
    assert res["workflows_topados"] == 1
    assert res["turnos_total"] == 2
    assert res["turnos_frenados"] == 1
    assert res["turnos_saturados"] == 1
    assert res["candados_total"] == 2
    assert res["candados_activos"] == 1
    assert res["candados_liberados"] == 1
    assert res["sobrescrituras_bloqueadas"] == 1
    assert res["alertas_activas"] == 4

    def _sin_floats(v):
        assert not isinstance(v, float)
        if isinstance(v, dict):
            for x in v.values():
                _sin_floats(x)
        elif isinstance(v, list):
            for x in v:
                _sin_floats(x)

    _sin_floats(lim)


def test_lector_y_recolector_fallan_cerrado_con_identificador_personal_en_turno(tmp_path):
    verificador = lector.cargar_verificador(lector.CONTRATO_POR_DEFECTO)
    malo = verificador.seal(
        {
            "producer": "kern",
            "stream": "operacion",
            "event_id": "shift:bad:1",
            "event_type": "governance.shift_load.throttled",
            "kind": "alert",
            "actor": {"type": "system", "role": "shift-load-breaker", "seal": None},
            "objects": [{"type": "shift", "id": "compras:dia"}],
            "summary": "Shift compras:dia THROTTLED_DIGEST",
            "occurred_at": "2026-11-22T13:10:00Z",
            "recorded_at": "2026-11-22T13:10:00Z",
            "signature_ref": None,
            "payload": {
                "workflow_class": "compras",
                "shift_id": "dia",
                "state": "THROTTLED_DIGEST",
                "trigger_reasons": ["pending_t2_above_budget"],
                "pending_t2_count": 14,
                "reviews_last_hour": 12,
                "ttl_expiry_rate_bps": 2400,
                "after_hours_share_bps": 1200,
                "materiality_floor_minor": 0,
                "operator_id": "persona-123",
            },
        }
    )
    linea_mala = verificador.canonical(malo).decode("utf-8")
    ruta_mala = tmp_path / "turno_con_persona.jsonl"
    ruta_mala.write_text(linea_mala + "\n", encoding="utf-8")

    codigo, salida_lector = _leer(tmp_path, ruta_mala)
    assert codigo == 1
    assert not salida_lector.exists()

    salida_rec = tmp_path / "eventos.json"
    salida_rec.write_text('{"marca": "intacta"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="BetrVG"):
        recolectar_eventos.recolectar(
            productores=[_productor_copia("Kern", "kern", "kern.jsonl", [linea_mala])],
            salida=salida_rec,
        )
    assert salida_rec.read_text(encoding="utf-8") == '{"marca": "intacta"}\n'

    # Objeto personal en carga por turno tambien falla cerrado (BetrVG)
    obj_persona = verificador.seal(
        {
            "producer": "kern",
            "stream": "operacion",
            "event_id": "shift:bad-obj:1",
            "event_type": "governance.shift_load.throttled",
            "kind": "alert",
            "actor": {"type": "system", "role": "shift-load-breaker", "seal": None},
            "objects": [{"type": "person", "id": "shift:dia"}],
            "summary": "Shift compras:dia THROTTLED_DIGEST",
            "occurred_at": "2026-11-22T13:10:00Z",
            "recorded_at": "2026-11-22T13:10:00Z",
            "signature_ref": None,
            "payload": {
                "workflow_class": "compras",
                "shift_id": "dia",
                "state": "THROTTLED_DIGEST",
                "trigger_reasons": ["pending_t2_above_budget"],
                "pending_t2_count": 14,
                "reviews_last_hour": 12,
                "ttl_expiry_rate_bps": 2400,
                "after_hours_share_bps": 1200,
                "materiality_floor_minor": 0,
            },
        }
    )
    ruta_obj = tmp_path / "turno_obj_persona.jsonl"
    ruta_obj.write_text(verificador.canonical(obj_persona).decode("utf-8") + "\n", encoding="utf-8")
    salida_obj = tmp_path / "salida_obj.json"
    assert lector.main([str(ruta_obj), "--salida", str(salida_obj)]) == 1
    assert not salida_obj.exists()

    # Flotante en gobernanza tambien falla cerrado
    con_float = verificador.canonical(obj_persona).decode("utf-8").replace('"type":"person"', '"type":"shift"').replace('"ttl_expiry_rate_bps":2400', '"ttl_expiry_rate_bps":24.5')
    ruta_float = tmp_path / "turno_float.jsonl"
    ruta_float.write_text(con_float + "\n", encoding="utf-8")
    salida_f = tmp_path / "salida_float.json"
    assert lector.main([str(ruta_float), "--salida", str(salida_f)]) == 1
    assert not salida_f.exists()
    assert "entero" in (lector.validar_sobre_gobernanza({"event_type": "governance.deployment_level.capped", "payload": {"workflow_id": "wf", "action": "capped", "level": 2.0, "max_allowed_level": 3, "reason_code": "cap"}}) or "")
