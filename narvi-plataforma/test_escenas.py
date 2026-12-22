"""Las escenas del Ensayo: cómo arma Narvi la pregunta y cómo traduce la respuesta de Kern.

Sin Kern: sus dos funciones se reemplazan por dobles con la misma forma y la misma regla. Una prueba
de integración corre las de verdad cuando Kern está en este equipo.
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

import escenas

KERN = Path(os.environ.get("NARVI_KERN_PATH") or str(Path(__file__).resolve().parent.parent / "kern"))
CLAVES_DE_DINERO = {"costo", "precio", "unit_cost", "price", "monto", "monto_compra", "capital"}


# ---------- dobles con la forma de Kern ----------
class BomDoble:
    def __init__(self):
        self.plazos = {}

    def add_item(self, sku, lead_time_days, is_assembly=False):
        self.plazos[sku] = lead_time_days


@dataclass(frozen=True)
class Tier1Doble:
    customer_id: str
    sku: str
    committed_units: float
    unit_price: float
    penalty_per_unit: float


@dataclass(frozen=True)
class CotizacionDoble:
    immediate_available_units: float
    shortage_units: float
    cumulative_lead_time_days: int
    is_fulfilled_within_requested_time: bool
    recommendation: str


LLAMADAS: list[dict] = []


def cotizar_doble(bom, sku, requested_units, requested_lead_time_days, inventory_on_hand, tier1_contracts=None):
    """La regla de ``quote_atp_order`` para un producto sin componentes."""
    LLAMADAS.append({"pide": requested_units, "plazo_pedido": requested_lead_time_days, "en_mano": inventory_on_hand[sku],
                     "comprometido": sum(c.committed_units for c in tier1_contracts or []), "plazo": bom.plazos[sku]})
    libre = max(0.0, inventory_on_hand[sku] - sum(c.committed_units for c in tier1_contracts or []))
    ya = min(requested_units, libre)
    falta = max(0.0, requested_units - ya)
    if falta == 0:
        return CotizacionDoble(ya, 0.0, bom.plazos[sku], True, "FULFILL_IMMEDIATE")
    return CotizacionDoble(ya, falta, bom.plazos[sku], requested_lead_time_days >= bom.plazos[sku],
                           "SPLIT_SHIPMENT" if ya > 0 else "AWAIT_CLT")


@dataclass(frozen=True)
class OpcionDoble:
    label: str
    action: str
    tradeoffs: str
    recommended: bool = False


def caminos_doble(*, monto_compra, inventario_actual_valor, cogs_anual, ventas_anual, dio_objetivo_max, lead_time_dias):
    """Los cuatro caminos de ``compra_paths``, con su mismo texto. Recomienda el de menos exceso sobre el tope."""
    cogs_dia = cogs_anual / 365
    tope = max(cogs_dia * dio_objetivo_max - inventario_actual_valor, 0.0)
    filas = [("operator:purchase:approve", monto_compra), ("purchase:cap", tope),
             ("purchase:stagger", monto_compra / 2), ("status_quo:purchase:none", 0.0)]
    dio = {a: (inventario_actual_valor + q) / cogs_dia for a, q in filas}
    mejor = min(filas, key=lambda f: (max(dio[f[0]] - dio_objetivo_max, 0), f[1]))[0]
    return [OpcionDoble(a, a, f"Capital inmovilizado ${q:,.0f}; DIO {dio[a]:.0f} dias; Margen en riesgo $0", a == mejor)
            for a, q in filas]


MOTOR = escenas.Motor(BomGraph=BomDoble, Tier1Contract=Tier1Doble, quote_atp_order=cotizar_doble, compra_paths=caminos_doble)


def producto(sku="SKU-A", stock=47.4, diaria=2.357, proveedor="P2", lead=4, costo=58.42, precio=158.6, en_camino=None):
    if en_camino is None:
        en_camino = ({"unidades": 100.5, "semanas_para_lo_prometido": 2, "vencido_semanas": 0},)
    return escenas.Producto(sku, stock, diaria, proveedor, lead, costo, precio, tuple(en_camino))


PROVEEDORES = {"P2": {"entregas": 42, "entregas_tarde": 3, "atraso_cuando_se_atrasa_semanas": 2},
               "P1": {"entregas": 67, "entregas_tarde": 15, "atraso_cuando_se_atrasa_semanas": 2}}


@pytest.fixture(autouse=True)
def _limpiar():
    LLAMADAS.clear()


# ---------- el atraso ----------
def test_el_atraso_es_cuanto_se_atrasa_cuando_se_atrasa():
    # 34 semanas en 15 entregas tarde: 2,27 → 2; 2,5 sube a 3; sin entregas tarde, 0.
    assert escenas.atraso_cuando_se_atrasa(34, 15) == 2
    assert escenas.atraso_cuando_se_atrasa(5, 2) == 3
    assert escenas.atraso_cuando_se_atrasa(0, 0) == 0


def test_lo_vencido_llega_la_semana_que_viene_y_el_atraso_lo_corre():
    vencido = {"unidades": 10, "semanas_para_lo_prometido": 0, "vencido_semanas": 1}
    al_dia = {"unidades": 10, "semanas_para_lo_prometido": 2, "vencido_semanas": 0}

    assert escenas.llega_en(vencido, 0) == 1
    assert escenas.llega_en(al_dia, 0) == 2
    assert escenas.llega_en(al_dia, 2) == 4


# ---------- escena de la promo ----------
def test_la_promo_reserva_la_venta_normal_y_cuenta_lo_que_llega_antes():
    # Act
    v = escenas.variante_promo(MOTOR, producto(), atraso=0)

    # Assert: la primera pregunta a Kern es la promo como la pidió marketing
    p = LLAMADAS[0]
    assert p["pide"] == pytest.approx(0.6 * 2.357 * 14)
    assert p["plazo_pedido"] == 14
    assert p["en_mano"] == pytest.approx(47.4 + 100.5)
    assert p["comprometido"] == pytest.approx(2.357 * 28)
    assert p["plazo"] == 28
    assert v["respuesta"] == "da" and v["llega_antes_u"] == 100.5
    assert [c["clave"] for c in v["caminos"]] == ["como_la_pidio"]


def test_con_el_atraso_lo_que_viene_llega_tarde_y_la_promo_no_da():
    # Act
    v = escenas.variante_promo(MOTOR, producto(), atraso=2)

    # Assert: los 100,5 u llegan en 4 semanas; la compra nueva tarda (4 + 2) × 7 días
    assert v["respuesta"] == "no da"
    assert v["llega_antes_u"] == 0 and v["faltan_u"] == pytest.approx(19.8, abs=0.05)
    assert v["compra_nueva_dias"] == 42 and v["a_tiempo"] is False
    caminos = {c["clave"]: c for c in v["caminos"]}
    assert set(caminos) == {"como_la_pidio", "arrancar_mas_tarde"}, "sin nada libre no hay promo del tamaño que hay"
    assert caminos["arrancar_mas_tarde"]["arranca_en_semanas"] == 4
    assert caminos["arrancar_mas_tarde"]["respuesta"] == "da"


def test_si_algo_hay_aparece_la_promo_del_tamano_que_hay():
    # 76 u en mano y 66 comprometidas: 10 u libres de las 19,8 que pide, y Kern cubre una parte ya
    p = producto(stock=76.0, diaria=2.357, en_camino=())

    v = escenas.variante_promo(MOTOR, p, atraso=0)

    caminos = {c["clave"]: c for c in v["caminos"]}
    assert v["respuesta"] == "da una parte"
    assert caminos["del_tamano_que_hay"]["respuesta"] == "da"
    assert caminos["del_tamano_que_hay"]["pide_u"] == pytest.approx(v["disponible_ya_u"])


def test_una_respuesta_que_kern_no_tenia_frena_la_corrida():
    def raro(*a, **k):
        return CotizacionDoble(0.0, 1.0, 7, False, "OTRA_COSA")

    motor = escenas.Motor(BomDoble, Tier1Doble, raro, caminos_doble)

    with pytest.raises(ValueError, match="OTRA_COSA"):
        escenas.variante_promo(motor, producto(), atraso=0)


def test_la_promo_elige_el_de_mas_venta_entre_los_que_cambian_con_el_atraso():
    # B cambia y vende más que A, que también cambia; C no cambia.
    a = producto("SKU-A")
    b = producto("SKU-B", stock=60.0, diaria=3.0,
                 en_camino=({"unidades": 130.0, "semanas_para_lo_prometido": 2, "vencido_semanas": 0},))
    c = producto("SKU-C", stock=500.0, diaria=1.0, en_camino=())

    escena = escenas.escena_promo(MOTOR, [a, b, c], PROVEEDORES)

    assert escena["sku"] == "SKU-B"
    assert escena["sin_atraso"]["respuesta"] == "da" and escena["con_atraso"]["respuesta"] != "da"
    assert escena["con_atraso"]["atraso_semanas"] == 2
    assert escena["con_atraso"]["entregas_tarde"] == 3 and escena["con_atraso"]["entregas"] == 42


def test_si_ninguno_cambia_la_promo_elige_el_de_mas_faltante_y_desempata_por_codigo():
    sin_nada_1 = producto("SKU-2", stock=0.0, diaria=5.0, en_camino=())
    sin_nada_2 = producto("SKU-1", stock=0.0, diaria=5.0, en_camino=())
    sobra = producto("SKU-3", stock=900.0, diaria=1.0, en_camino=())

    escena = escenas.escena_promo(MOTOR, [sin_nada_1, sin_nada_2, sobra], PROVEEDORES)

    assert escena["sku"] == "SKU-1"
    assert "faltante" in escena["regla"]


def test_un_producto_sin_venta_no_entra_en_ninguna_escena():
    quieto = producto("SKU-0", diaria=0.0)

    assert escenas.escena_promo(MOTOR, [quieto, producto("SKU-A")], PROVEEDORES)["sku"] == "SKU-A"
    assert escenas.escena_compra(MOTOR, [quieto, producto("SKU-A")], PROVEEDORES, 90)["sku"] == "SKU-A"


# ---------- escena de la compra ----------
def test_la_compra_traduce_los_caminos_de_kern_a_unidades_y_dias():
    # Como SKU-1006 del mundo simulado: 86 días hoy, tope sano 90, compras quiere 13 semanas.
    p = producto("SKU-D", stock=104.1, diaria=1.214, proveedor="P1", lead=3, costo=17.64, precio=39.73, en_camino=())

    v = escenas.variante_compra(MOTOR, p, atraso=0, tope_dias=90)

    caminos = {c["clave"]: c for c in v["caminos"]}
    assert caminos["approve"]["unidades"] == pytest.approx(110.5, abs=0.1)
    assert caminos["approve"]["cobertura_dias"] == 177
    assert caminos["none"]["unidades"] == 0 and v["cobertura_hoy_dias"] == 86
    assert caminos["cap"]["cobertura_dias"] == 90
    assert v["recomendado"] == "none" and v["freno"] is True
    assert caminos["approve"]["nombre"] == "Tu jugada"


def test_si_kern_cambia_el_texto_de_sus_caminos_la_corrida_falla_y_lo_dice():
    def otro_texto(**k):
        return [OpcionDoble("x", "status_quo:purchase:none", "Inmovilizado 0; cobertura 86", True)]

    motor = escenas.Motor(BomDoble, Tier1Doble, cotizar_doble, otro_texto)

    with pytest.raises(ValueError, match="texto"):
        escenas.variante_compra(motor, producto(), atraso=0, tope_dias=90)


def test_la_compra_elige_el_de_mas_cobertura_contando_lo_que_viene():
    poca = producto("SKU-A")
    mucha = producto("SKU-D", stock=104.1, diaria=1.214, proveedor="P1", lead=3, costo=17.64, precio=39.73, en_camino=())

    escena = escenas.escena_compra(MOTOR, [poca, mucha], PROVEEDORES, 90)

    assert escena["sku"] == "SKU-D"
    assert escena["tope_sano_dias"] == 90 and escena["compra_u"] == pytest.approx(110.5, abs=0.1)
    assert escena["sin_atraso"]["freno"] is True
    assert escena["con_atraso"]["atraso_semanas"] == 2


# ---------- el bloque entero ----------
def test_las_escenas_no_traen_montos_ni_campos_de_dinero():
    bloque = escenas.escenas(MOTOR, [producto("SKU-A"), producto("SKU-D", stock=104.1, diaria=1.214, proveedor="P1",
                                                                  lead=3, costo=17.64, precio=39.73, en_camino=())],
                             PROVEEDORES, 90)
    texto = json.dumps(bloque, ensure_ascii=False)

    def claves(x):
        if isinstance(x, dict):
            return set(x) | set().union(*(claves(v) for v in x.values()))
        if isinstance(x, list):
            return set().union(*(claves(v) for v in x)) if x else set()
        return set()

    assert "$" not in texto and not re.search(r"USD|CLP|€", texto)
    assert claves(bloque) & CLAVES_DE_DINERO == set()
    assert bloque["parametros"] == escenas.PARAMETROS


# ---------- con Kern de verdad ----------
def test_con_kern_de_verdad_los_textos_son_los_esperados():
    if not (KERN / "src" / "atp_allocation.py").exists():
        pytest.skip("Kern no está en este equipo")
    if str(KERN) not in sys.path:
        sys.path.insert(0, str(KERN))
    motor = escenas.motor_de_kern()
    p = producto("SKU-D", stock=104.1, diaria=1.214, proveedor="P1", lead=3, costo=17.64, precio=39.73, en_camino=())

    compra = escenas.variante_compra(motor, p, atraso=0, tope_dias=90)
    promo = escenas.variante_promo(motor, producto(), atraso=2)

    assert {c["clave"] for c in compra["caminos"]} == {"approve", "cap", "stagger", "none"}
    assert compra["recomendado"] == "none" and compra["cobertura_hoy_dias"] == 86
    assert promo["respuesta"] == "no da" and promo["compra_nueva_dias"] == 42
