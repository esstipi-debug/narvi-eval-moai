"""El informe del Pre-Flight: las siete clases, el contrafactual y el veredicto, en un solo objeto."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date

from src.planilla_mirror import STATE_ALERT
from src.preflight.contrafactual import medir_de_mas, veredicto
from src.preflight.detectores import (
    BrechaPlazo,
    PlazoDeclarado,
    brecha_de_plazo,
    costo_faltante,
    fechas_invertidas,
    huerfanos,
    plazo_repetido,
    plazos_imposibles,
    stock_negativo,
)
from src.preflight.hallazgos import (
    BLOQUEO,
    N1,
    N2,
    N3,
    NOMBRES,
    SIN_MEDIDA,
    ArchivoLeido,
    Hallazgo,
    InformePreflight,
    LineaPar,
    no_evaluado,
)

#: Lo que este informe NO puede ver, dicho en cada informe.
PUNTOS_CIEGOS = (
    "Unidades mezcladas (cajas y unidades en la misma columna): no se detectan desde un solo archivo.",
    "El lado de pedir de menos (el quiebre) no se pone en plata.",
    "El costo de mantener el exceso no se mide: falta cuánto tiempo queda inmovilizado.",
    "Se mide una sola política de referencia: otra puede equivocarse más o menos con el mismo archivo.",
)


def _bloqueo(bloqueos: Sequence[str]) -> Hallazgo:
    return Hallazgo(clase=BLOQUEO, nombre=NOMBRES[BLOQUEO], evaluado=True, estado=STATE_ALERT,
                    conteo=len(bloqueos), total=len(bloqueos), detalle=" ".join(bloqueos), bloquea=True)


def armar_informe(
    pares: Sequence[LineaPar],
    *,
    politica: str,
    parametros: Mapping[str, float] | None = None,
    archivos: Sequence[ArchivoLeido] = (),
    codigos_maestro: Sequence[object] | None = None,
    fechas: Sequence[tuple[date, date]] | None = None,
    plazos: Sequence[PlazoDeclarado] | None = None,
    brecha: BrechaPlazo | None = None,
    techo_plazo_dias: float = 365.0,
    umbral_modal: float = 0.80,
    bloqueos: Sequence[str] = (),
) -> InformePreflight:
    """Arma el informe con lo que llego. Lo que no llego sale ``no_evaluado`` y lo dice.

    Con un bloqueo (un codigo repetido: la planilla no se puede planificar), el contrafactual y
    las clases que dependen del stock quedan sin medir, y el bloqueo va primero.
    """
    if bloqueos:
        medida = SIN_MEDIDA
        motivo = "La planilla no se pudo planificar: " + bloqueos[0]
        del_stock = [no_evaluado(clase, motivo) for clase in (N1, N2, N3)]
        pares = ()
    else:
        medida = medir_de_mas(pares)
        del_stock = [stock_negativo(pares, medida), costo_faltante(pares), huerfanos(pares, codigos_maestro)]
    hallazgos = [
        *del_stock,
        fechas_invertidas(fechas),
        plazos_imposibles(plazos, pares, techo_plazo_dias),
        plazo_repetido(plazos, umbral_modal),
        brecha_de_plazo(brecha),
    ]
    if bloqueos:
        hallazgos.insert(0, _bloqueo(bloqueos))
    nombre, motivos = veredicto(hallazgos, medida, bloqueos)
    todos = {"techo_plazo_dias": techo_plazo_dias, "umbral_modal": umbral_modal, **dict(parametros or {})}
    return InformePreflight(
        politica=politica, parametros=tuple(sorted(todos.items())), archivos=tuple(archivos),
        hallazgos=tuple(hallazgos), medida=medida, veredicto=nombre, motivos=motivos,
        puntos_ciegos=PUNTOS_CIEGOS,
    )
