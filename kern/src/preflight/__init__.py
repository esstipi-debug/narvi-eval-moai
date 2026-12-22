"""Pre-Flight de Nivel 0: que defectos trae un archivo de stock y cuanto pediria de mas una politica.

Diseno aprobado el 2026-11-19 (Pre-Flight Nivel 0). Seis clases de defecto -- stock negativo,
costo faltante, codigo huerfano, fechas invertidas, plazo imposible y plazo repetido o
contradicho -- y un contrafactual en plata: la regla de reposicion del cockpit corrida con el
stock tal cual y con el negativo llevado a cero.

Puro: recibe filas ya leidas y numeros ya calculados. Leer archivos y correr la regla lo hace
``webapp/preflight.py``; aca no se importa ``jobs`` ni ``webapp`` (``tests/test_layer_contract.py``).
No es una capacidad del agente: nada de aca se registra en ``scm_agent/tools.py``.
"""

from src.diag_institucional.monto_en_juego import DECLARADO, MEDIDO, NO_MEDIDO, SIN_MEDIR, Dato
from src.preflight.contrafactual import costo_valido, medir_de_mas, veredicto
from src.preflight.hallazgos import (
    BLOQUEO,
    CODIGOS,
    DIAS,
    DINERO,
    ERROR_MEDIDO,
    FILAS,
    FRACCION,
    LINEAS,
    MAX_MUESTRAS,
    N1,
    N2,
    N3,
    N4,
    N5,
    N6A,
    N6B,
    NO_EVALUADO,
    NO_SE_PUEDE_AFIRMAR,
    NOMBRES,
    ORDEN,
    PROVEEDORES,
    SIN_HALLAZGOS,
    SIN_MEDIDA,
    UNIDADES,
    VEREDICTOS,
    ArchivoLeido,
    Hallazgo,
    InformePreflight,
    LineaContrafactual,
    LineaPar,
    MedidaDeMas,
    Metrica,
    no_evaluado,
    plegar_codigo,
)

__all__ = [
    "BLOQUEO", "CODIGOS", "DECLARADO", "DIAS", "DINERO", "ERROR_MEDIDO", "FILAS", "FRACCION",
    "LINEAS", "MAX_MUESTRAS", "MEDIDO", "N1", "N2", "N3", "N4", "N5", "N6A", "N6B", "NOMBRES",
    "NO_EVALUADO", "NO_MEDIDO", "NO_SE_PUEDE_AFIRMAR", "ORDEN", "PROVEEDORES", "SIN_HALLAZGOS",
    "SIN_MEDIDA", "SIN_MEDIR", "UNIDADES", "VEREDICTOS",
    "ArchivoLeido", "Dato", "Hallazgo", "InformePreflight", "LineaContrafactual", "LineaPar",
    "MedidaDeMas", "Metrica",
    "costo_valido", "medir_de_mas", "no_evaluado", "plegar_codigo", "veredicto",
]
