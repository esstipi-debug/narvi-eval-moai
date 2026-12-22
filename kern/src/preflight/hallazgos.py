"""Las formas del informe del Pre-Flight: hallazgos, metricas con chip, lineas y archivos.

Solo datos: nada de aca calcula. Cada numero viaja en un ``Dato`` (``src/diag_institucional/
monto_en_juego.py``): ``medido``, ``declarado`` o ``no_medido``, y un ``no_medido`` no lleva valor.
Los estados son los del espejo de calidad del cockpit (``src/planilla_mirror.py``) mas uno:
``no_evaluado``, para la clase que no se pudo revisar porque falta el archivo que la mide. Una
clase sin evaluar nunca se informa como "0 hallazgos".
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from src.diag_institucional.monto_en_juego import SIN_MEDIR, Dato
from src.planilla_mirror import STATE_ALERT, STATE_NOTE, STATE_OK

NO_EVALUADO = "no_evaluado"
ESTADOS = (STATE_OK, STATE_NOTE, STATE_ALERT, NO_EVALUADO)

ERROR_MEDIDO = "error_medido"
SIN_HALLAZGOS = "sin_hallazgos"
NO_SE_PUEDE_AFIRMAR = "no_se_puede_afirmar"
VEREDICTOS = (ERROR_MEDIDO, SIN_HALLAZGOS, NO_SE_PUEDE_AFIRMAR)

# Unidades de una metrica: dicen como se muestra el numero.
UNIDADES, DINERO, DIAS, FILAS, LINEAS, CODIGOS, PROVEEDORES, FRACCION = (
    "unidades", "dinero", "dias", "filas", "lineas", "codigos", "proveedores", "fraccion",
)

N1, N2, N3, N4, N5, N6A, N6B = "N1", "N2", "N3", "N4", "N5", "N6a", "N6b"
BLOQUEO = "BLOQUEO"
ORDEN = (N1, N2, N3, N4, N5, N6A, N6B)
NOMBRES = {
    BLOQUEO: "Archivo que no se puede planificar",
    N1: "Stock negativo",
    N2: "Costo faltante o en cero",
    N3: "Código huérfano",
    N4: "Fechas invertidas",
    N5: "Plazo imposible",
    N6A: "Plazo repetido entre proveedores",
    N6B: "Plazo declarado contra observado",
}
#: Cuantos codigos de ejemplo lleva un hallazgo. El informe completo esta en las lineas.
MAX_MUESTRAS = 12

_FLOTANTE_ENTERO = re.compile(r"^\d+\.0$")


def plegar_codigo(codigo: object) -> str:
    """La clave con la que se cruzan dos archivos: la misma de ``excel_replenishment_job._match_key``.

    ``str`` + ``strip`` + ``casefold``, y ``"1001.0"`` vuelve a ``"1001"`` (la lectura en coma
    flotante de un codigo entero). ``tests/test_preflight_contrafactual.py`` fija que coincide con
    la del cockpit: si las dos claves divergieran, el Pre-Flight diria huerfano a un codigo que el
    cockpit si cruza.
    """
    texto = str(codigo).strip().casefold()
    if _FLOTANTE_ENTERO.match(texto):
        texto = texto[:-2]
    return texto


@dataclass(frozen=True)
class Metrica:
    """Un numero de un hallazgo, con su chip y la unidad en que se muestra."""

    clave: str
    etiqueta: str
    dato: Dato
    unidad: str


@dataclass(frozen=True)
class Hallazgo:
    """Una clase de defecto: si se evaluo, cuantos casos sobre cuantos, que se hizo y su efecto."""

    clase: str
    nombre: str
    evaluado: bool
    estado: str
    conteo: int
    total: int
    detalle: str
    metricas: tuple[Metrica, ...] = ()
    muestras: tuple[str, ...] = ()
    bloquea: bool = False

    def __post_init__(self) -> None:
        if self.estado not in ESTADOS:
            raise ValueError(f"estado desconocido: {self.estado!r}; conocidos: {ESTADOS}")
        if self.evaluado == (self.estado == NO_EVALUADO):
            raise ValueError("un hallazgo sin evaluar lleva el estado no_evaluado, y solo el")

    @property
    def encontro(self) -> bool:
        """Se evaluo y encontro algo (aviso o alerta)."""
        return self.estado in (STATE_NOTE, STATE_ALERT)

    def metrica(self, clave: str) -> Metrica:
        for metrica in self.metricas:
            if metrica.clave == clave:
                return metrica
        raise KeyError(clave)


def no_evaluado(clase: str, motivo: str) -> Hallazgo:
    """La clase que no se pudo revisar, con el archivo o el dato que falta."""
    return Hallazgo(clase=clase, nombre=NOMBRES[clase], evaluado=False, estado=NO_EVALUADO,
                    conteo=0, total=0, detalle=motivo)


@dataclass(frozen=True)
class ArchivoLeido:
    """Un archivo que entro al informe: su papel, su nombre, su huella, cuantas filas trajo y que
    filas quedaron afuera al leerlo (``nota``), que nunca se descartan en silencio."""

    rol: str
    nombre: str
    sha256: str
    filas: int
    nota: str = ""


@dataclass(frozen=True)
class LineaPar:
    """Una fila de stock con el pedido de la politica tal cual y con el stock negativo en cero.

    Los dos pedidos son ``None`` cuando la fila no tiene senal de planificacion: la politica no
    la planifica, asi que su efecto no se mide.
    """

    sku: str
    stock: float
    en_camino: float | None
    costo: float | None
    pedido_tal_cual: float | None
    pedido_reparado: float | None


@dataclass(frozen=True)
class LineaContrafactual:
    """Una fila con stock negativo y planificada: lo que la politica pide de mas por leerla asi."""

    sku: str
    stock: float
    pedido_tal_cual: float
    pedido_reparado: float
    de_mas: float
    costo: float | None
    capital: Dato


@dataclass(frozen=True)
class MedidaDeMas:
    """El contrafactual entero. ``capital_completo`` sale sin medir si alguna linea no tiene costo."""

    lineas: tuple[LineaContrafactual, ...]
    unidades: Dato
    capital_parcial: Dato
    capital_completo: Dato
    sin_senal: int


SIN_MEDIDA = MedidaDeMas(lineas=(), unidades=SIN_MEDIR, capital_parcial=SIN_MEDIR,
                         capital_completo=SIN_MEDIR, sin_senal=0)


@dataclass(frozen=True)
class InformePreflight:
    """Lo que el Pre-Flight entrega: que politica se midio, sobre que archivos, y que encontro."""

    politica: str
    parametros: tuple[tuple[str, float], ...]
    archivos: tuple[ArchivoLeido, ...]
    hallazgos: tuple[Hallazgo, ...]
    medida: MedidaDeMas
    veredicto: str
    motivos: tuple[str, ...]
    puntos_ciegos: tuple[str, ...]

    def hallazgo(self, clase: str) -> Hallazgo:
        for hallazgo in self.hallazgos:
            if hallazgo.clase == clase:
                return hallazgo
        raise KeyError(clase)

    def to_dict(self) -> dict:
        """Solo tipos de JSON. ``parametros`` como objeto; el resto, campo por campo."""
        datos = asdict(self)
        datos["parametros"] = dict(self.parametros)
        return datos
