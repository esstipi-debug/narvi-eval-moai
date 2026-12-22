"""La vista del paso 3 del cockpit, armada por intencion de decision (plan ``specs/004-preflight``, Tarea 7).

Orquestacion flexible arriba, invariantes duros abajo. Que bloques arman la vista lo dice un
archivo de datos, ``config/decision_intents.yaml`` (``src/decision_intents.py``). Los numeros los
pone el motor: el informe del Pre-Flight (``webapp/preflight.py``), los insumos de la tarjeta de
compra (``src/decision_inputs.py``) y la tarjeta misma (``src/decision_support.py::aprobar_compra``).
Este modulo solo los ordena. Cuatro pruebas fijan la frontera (``tests/test_webapp_vistas.py``): no
hace cuentas, no escribe, una frase que no coincide o que empata no elige vista, y no hace falta un
modelo de lenguaje.

El plan sale de ``original``, la copia intacta de lo que entro, con los parametros y ajustes
guardados en la sesion: antes de aprobar es el mismo que muestra ``/solve``, y despues sigue siendo
el que se firmo. Leer la vista no escribe nada; solo refresca la fecha de la sesion, como cualquier
pedido sobre ella.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query

from src.decision_inputs import insumos_compra
from src.decision_intents import Intencion, cargar_catalogo, match_intent
from src.decision_support import aprobar_compra
from webapp import cockpit, security
from webapp.preflight import archivo_stock, informe_desde_payload

router = APIRouter(
    prefix="/api/cockpit",
    tags=["cockpit"],
    dependencies=[Depends(security.rate_limit), Depends(security.require_api_key)],
)

#: Los bloques que leen la planilla y planifican. ``enlace`` y ``bandeja_t2`` no la leen.
_LEEN_EL_PLAN = frozenset({"preflight", "tarjeta_compra"})
_SIN_ELEGIR = "Elegí qué decisión querés tomar."

Plan = tuple[dict, object, dict, Path]


@lru_cache(maxsize=1)
def _catalogo() -> tuple[Intencion, ...]:
    return cargar_catalogo()


def _catalogo_o_503() -> tuple[Intencion, ...]:
    try:
        return _catalogo()
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=503, detail=f"El catálogo de intenciones no se pudo leer: {exc}") from exc


def _resumen(intencion: Intencion) -> dict:
    return {"id": intencion.id, "pregunta": intencion.pregunta, "bloques": list(intencion.bloques)}


def _elegir(catalogo: Sequence[Intencion], intencion: str | None,
            texto: str | None) -> tuple[Intencion | None, tuple[Intencion, ...], str]:
    """La intencion pedida por id, la que se lee en la frase, o ninguna. Nunca una por omision."""
    if intencion is not None:
        por_id = {i.id: i for i in catalogo}
        if intencion not in por_id:
            raise HTTPException(status_code=422,
                                detail=f"No existe la intención {intencion!r}. Las que hay: {', '.join(por_id)}.")
        return por_id[intencion], (), ""
    if texto is not None and texto.strip():
        coincidencia = match_intent(texto, catalogo)
        return coincidencia.elegida, coincidencia.candidatas, coincidencia.motivo
    return None, (), _SIN_ELEGIR


def _plan(session: str) -> Plan:
    """El plan vigente de la sesion, sin escribir: ``payload``, ``report``, estado y la copia original."""
    umbral = cockpit._financial_threshold()
    with cockpit._locked(session) as carpeta:
        estado = cockpit._read_state(carpeta)
        payload, report = cockpit._compute(carpeta, estado, umbral, source="original")
    return payload, report, estado, carpeta.joinpath("original", estado["filename"])


def _bloque_preflight(plan: Plan) -> dict:
    payload, _report, estado, original = plan
    parametros = estado["plan"]
    informe = informe_desde_payload(payload, cover_periods=parametros["cover_periods"],
                                    order_up_to_factor=parametros["order_up_to_factor"],
                                    archivo=archivo_stock(original, payload))
    return {"tipo": "preflight", "informe": informe.to_dict()}


def _bloque_tarjeta(plan: Plan, tipeado: dict) -> dict:
    payload, report, _estado, _original = plan
    try:
        insumos = insumos_compra(payload["rows"], report.lines, modo=payload["mode"], **tipeado)
        tarjeta = aprobar_compra(**insumos.valores()).to_dict() if insumos.listo else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"tipo": "tarjeta_compra", "insumos": [asdict(c) for c in insumos.campos],
            "a_tipear": list(insumos.a_tipear), "bloqueos": list(insumos.bloqueos), "tarjeta": tarjeta}


def _bloque(nombre: str, intencion: Intencion, plan: Plan | None, tipeado: dict) -> dict:
    if nombre == "preflight":
        return _bloque_preflight(plan)
    if nombre == "tarjeta_compra":
        return _bloque_tarjeta(plan, tipeado)
    if nombre == "enlace":
        return {"tipo": "enlace", "enlace": intencion.enlace, "calculadora": intencion.calculadora}
    return {"tipo": nombre}  # bandeja_t2: la bandeja y la firma que el paso 3 ya trae de /solve


@router.get("/vista")
def vista(
    session: str = Query(..., max_length=64),
    intencion: str | None = Query(None, max_length=64),
    texto: str | None = Query(None, max_length=300),
    ventas_anual: float | None = Query(None),
    periodos_por_anio: float | None = Query(None),
    cogs_anual: float | None = Query(None),
    monto_compra: float | None = Query(None),
    inventario_actual_valor: float | None = Query(None),
    lead_time_dias: float | None = Query(None),
) -> dict:
    """Paso 3, por intencion: que bloques arman la vista y, de cada uno, lo que devolvio el motor.

    Con ``intencion`` (un id del catalogo) la vista es esa; un id que no existe es 422 con la
    lista de los que hay. Con ``texto`` se lee la frase por reglas: si no coincide o empata,
    ``elegida`` es ``None``, ``bloques`` va vacio y ``candidatas`` dice entre cuales elegir. Las
    cifras tipeadas solo entran a la tarjeta de compra; si alguna no es un numero mayor que cero,
    422. 404 si la sesion no existe o vencio.
    """
    catalogo = _catalogo_o_503()
    elegida, candidatas, motivo = _elegir(catalogo, intencion, texto)
    respuesta = {"intenciones": [_resumen(i) for i in catalogo], "elegida": None,
                 "candidatas": [_resumen(i) for i in candidatas], "motivo": motivo, "bloques": []}
    plan = None if elegida is None or _LEEN_EL_PLAN.isdisjoint(elegida.bloques) else _plan(session)
    if plan is None:
        cockpit._session_dir(session)  # una vista sin plan igual es de una sesion: 404 si no existe
    if elegida is None:
        return respuesta
    tipeado = {"ventas_anual": ventas_anual, "periodos_por_anio": periodos_por_anio, "cogs_anual": cogs_anual,
               "monto_compra": monto_compra, "inventario_actual_valor": inventario_actual_valor,
               "lead_time_dias": lead_time_dias}
    bloques = [_bloque(nombre, elegida, plan, tipeado) for nombre in elegida.bloques]
    return {**respuesta, "elegida": elegida.id, "bloques": bloques}
