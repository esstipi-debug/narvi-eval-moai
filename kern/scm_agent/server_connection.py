"""Which tools open THIS server's own connections, derived from the code (pending P-15).

Plan ``specs/003-frontera-determinista/plan.md``, P-15, closed by the user's decision on
2026-11-14 ("Negarlas sin clave"). A connection to an external system comes whole from
``params`` or whole from the environment (``src/connectors/credentials.py::resolve``), and on
a public surface the connection keys in ``params`` are dropped (``scm_agent/surface.py``): so
every connection a tool opens through ``POST /api/jobs`` is the server's. Without an API key
that endpoint is anyone's, and with the deploy's environment loaded anyone could read that
Odoo or that store and stage a change on it.

The set is not a list someone keeps. It is what the call graph of each tool's ``prepare`` and
``run`` reaches -- read from the source with ``ast``, across the repo's own modules, through
functions kept in a dict or a tuple and the methods of a repo class -- down to a call to
``credentials.resolve``, the one sanctioned way to read a connection from the environment
(``tests/test_credenciales_no_se_mezclan.py`` enforces that). A new tool that calls a job
which resolves a connection is covered on its own; a tool whose ``prepare`` or ``run`` cannot
be read counts as connecting: fail closed. Not followed: a function that arrives as an
argument, or an instance's method (reading an instance's attributes could run code); a
public caller sends JSON, so it cannot hand a tool either. ``tests/test_conexion_del_servidor_sin_clave.py``
covers what the walk cannot see: every ``credentials.resolve`` call in the repo must be
reached by some registered tool, and no runtime module may read a connection's environment
variable outside ``credentials`` (a direct ``os.environ["ODOO_API_KEY"]`` would open the
connection with nothing here noticing).

The same walk looks for a second sink (P-16, 2026-11-14, "Negarlo sin clave"): the function
that leaves a competitor site's approval in ``config/sites/``
(``src/pricing_intel/acquire/auto_approve.py::_write_config``). That one is not refused here:
the tool still runs on a site already approved, and the write refuses itself inside an
anonymous run (``src/caller_context.py``). :func:`approval_write_sites` says which tools can
reach it, and ``tests/test_aprobacion_de_sitios_sin_clave.py`` checks that against every call.

And a third (P-29, 2026-11-14, "Negarlo tambien"): the writes of the operator's pricing state,
``SkuMap.record`` and ``PriceLedger.append``, which the scheduled cycle and later runs read as
the operator's own. Those are method calls, so a call counts when its receiver is annotated with
the store's class (``def _persist_row(sku_map: SkuMap, ...)`` then ``sku_map.record(...)``). Not
refused here either: the writes refuse themselves in an anonymous run, and the tools that reach
them give that run stores of its own. :func:`store_write_sites` says which tools those are, and
``tests/test_estado_del_operador_sin_clave.py`` checks it against every typed write in the repo.

Computed lazily, once per tool function (``lru_cache``): only the tool a request lands on is
read, and building an ``Orchestrator`` costs nothing extra.
"""

from __future__ import annotations

import ast
import functools
import importlib
import importlib.util
import inspect
import sys
import textwrap
import types
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from nosilo_core.registry import Tool
from src.connectors import credentials

#: The packages whose code is walked. Outside them (pandas, httpx) nothing resolves a Kern
#: connection, and walking them would be slow and say nothing.
_REPO_PACKAGES = frozenset({"jobs", "src", "scm_agent", "nosilo_core", "webapp", "packs"})

#: The system named when a tool's own code cannot be read, or a ``resolve`` call's group
#: cannot be read from its argument: the tool is refused all the same.
SIN_LEER = "this server's connection (code not readable)"

#: The two sinks the walk looks for. A connection (P-15): ``credentials.resolve``. A site
#: approval left on the server (P-16): the function that writes ``config/sites/<domain>.yaml``,
#: named and not imported -- pricing_intel stays off the orchestrator's import chain.
CONEXION = "connection"
APROBACION_DE_SITIO = "site_approval"
_ESCRITURA_DE_APROBACION = ("src.pricing_intel.acquire.auto_approve", "_write_config")
_REGISTRO_DE_SITIOS = "this server's site registry"
#: The third (P-29): the methods that write the operator's pricing state, by store class, with
#: the store each one writes. Named and not imported, like the approval write.
ESTADO_DEL_OPERADOR = "operator_state"
_ESCRITURAS_DE_ESTADO: dict[tuple[str, str], tuple[str, str]] = {
    ("src.pricing_intel.match.sku_map", "SkuMap"): ("record", "this server's SKU map"),
    ("src.pricing_intel.ledger", "PriceLedger"): ("append", "this server's price ledger"),
}


@dataclass(frozen=True)
class Sitio:
    """One sink call a tool reaches: where it is, which system, and which sink."""

    archivo: str
    funcion: str
    sistema: str
    tipo: str = CONEXION


@dataclass(frozen=True)
class Refusal:
    """Why a tool does not run here: the same shape as an industry pack's veto
    (``src.vertical_profile.ForbiddenMethod``), so the orchestrator answers both alike."""

    capability: str
    systems: tuple[str, ...]
    reason: str
    instead: str


def connection_sites(tool: Tool) -> frozenset[Sitio]:
    """Every ``credentials.resolve`` call ``tool`` can reach from ``prepare`` or ``run``."""
    return frozenset(s for s in _sitios(tool.prepare, tool.run) if s.tipo == CONEXION)


def approval_write_sites(tool: Tool) -> frozenset[Sitio]:
    """Every call to the site-approval write ``tool`` can reach (P-16).

    Informational for the orchestrator -- the refusal lives in the write itself
    (``src/caller_context.py``), so it holds for a path this walk cannot see -- and what
    ``tests/test_aprobacion_de_sitios_sin_clave.py`` checks against every call in the repo.
    """
    return frozenset(s for s in _sitios(tool.prepare, tool.run) if s.tipo == APROBACION_DE_SITIO)


def store_write_sites(tool: Tool) -> frozenset[Sitio]:
    """Every write of the operator's pricing state ``tool`` can reach (P-29).

    Informational, like :func:`approval_write_sites`: the refusal lives in the writes
    themselves (``SkuMap.record``, ``PriceLedger.append``), so it holds for a receiver this walk
    cannot type. ``tests/test_estado_del_operador_sin_clave.py`` checks which tools these are.
    """
    return frozenset(s for s in _sitios(tool.prepare, tool.run) if s.tipo == ESTADO_DEL_OPERADOR)


def connection_systems(tool: Tool) -> tuple[str, ...]:
    """The systems whose server connection ``tool`` can open, sorted; ``()`` for none."""
    return tuple(sorted({sitio.sistema for sitio in connection_sites(tool)}))


def refusal(tool: Tool) -> Refusal | None:
    """The refusal for an entry with no API key, or ``None`` when ``tool`` opens no connection."""
    sistemas = connection_systems(tool)
    if not sistemas:
        return None
    return Refusal(
        capability=tool.key,
        systems=sistemas,
        reason=(
            f"{tool.key} connects with this server's own {', '.join(sistemas)} connection, "
            "and this server has no API key configured: on an open endpoint anyone could run "
            "it against that connection, so it does not run here."
        ),
        instead=(
            "Set LINCHPIN_API_KEY (or KERN_API_KEY) on the server and send it in the "
            "X-API-Key header, or run the tool where the connection lives "
            "(examples/run_agent.py)."
        ),
    )


# -- the walk ---------------------------------------------------------------------------------


#: Bounded: the registry is one per process, but a caller that built tools per request
#: (fresh closures each time) would otherwise grow this without limit.
_CACHE_DE_HERRAMIENTAS = 512


@functools.lru_cache(maxsize=_CACHE_DE_HERRAMIENTAS)
def _sitios(*raices: Callable) -> frozenset[Sitio]:
    # The roots' own modules are walked too, wherever they live: a tool's helpers are part
    # of the tool even when it is defined outside the repo's packages (a test, a pack).
    propios = frozenset(m for m in (getattr(r, "__module__", None) for r in raices) if isinstance(m, str))
    vistos: set[object] = set()
    sitios: set[Sitio] = set()
    for raiz in raices:
        alcanzados = _recorrer(raiz, vistos, propios, raiz=True)
        if alcanzados is None:
            nombre = getattr(raiz, "__qualname__", repr(raiz))
            return frozenset({Sitio("?", nombre, SIN_LEER)})
        sitios |= alcanzados
    return frozenset(sitios)


def _del_repo(obj: object, propios: frozenset[str] = frozenset()) -> bool:
    modulo = getattr(obj, "__module__", None)
    return isinstance(modulo, str) and (modulo.split(".")[0] in _REPO_PACKAGES or modulo in propios)


def _arbol(fn: types.FunctionType) -> ast.AST | None:
    try:
        return ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):
        return None


def _recorrer(
    fn: object, vistos: set[object], propios: frozenset[str], *, raiz: bool = False,
) -> set[Sitio] | None:
    """The resolve sites ``fn`` reaches; ``None`` only when a ROOT cannot be read."""
    if not isinstance(fn, types.FunctionType):
        return None if raiz else set()
    if fn in vistos or not (raiz or _del_repo(fn, propios)):
        return set()
    vistos.add(fn)
    arbol = _arbol(fn)
    if arbol is None:
        # A root that cannot be read is refused; a nested one without source is code a
        # decorator generated (a dataclass's __init__), which reaches nothing.
        return None if raiz else set()
    nombres = {**_nombres(fn), **_importados_adentro(arbol, fn)}
    sitios = set(_resolves(fn, arbol, nombres))
    for referido in _referidos(arbol, nombres):
        for funcion in _funciones(referido, propios):
            sitios |= _recorrer(funcion, vistos, propios) or set()
    return sitios


def _nombres(fn: types.FunctionType) -> dict[str, object]:
    """What a name in ``fn`` means: its globals, overlaid by its closure cells."""
    nombres = dict(fn.__globals__)
    for nombre, celda in zip(fn.__code__.co_freevars, fn.__closure__ or (), strict=False):
        try:
            nombres[nombre] = celda.cell_contents
        except ValueError:  # an empty cell: the variable is not bound yet
            continue
    return nombres


def _del_repo_por_nombre(modulo: str) -> bool:
    return modulo.split(".")[0] in _REPO_PACKAGES


def _importados_adentro(arbol: ast.AST, fn: types.FunctionType) -> dict[str, object]:
    """What an ``import`` inside ``fn`` binds, for repo modules only.

    Lazy imports are deliberate here (``tests/test_pricing_intel_boot_safety.py``): a job that
    resolved its connection through one would otherwise be invisible to the walk. Only repo
    modules are imported -- an optional dependency is what a lazy import exists to avoid
    loading, and nothing outside the repo resolves a Kern connection.
    """
    ligados: dict[str, object] = {}
    paquete = getattr(sys.modules.get(fn.__module__), "__package__", None) or ""
    for nodo in ast.walk(arbol):
        try:
            if isinstance(nodo, ast.Import):
                for alias in nodo.names:
                    if _del_repo_por_nombre(alias.name):
                        completo = importlib.import_module(alias.name)
                        raiz = alias.name.split(".")[0]
                        ligados[alias.asname or raiz] = completo if alias.asname else sys.modules[raiz]
            elif isinstance(nodo, ast.ImportFrom):
                base = "." * nodo.level + (nodo.module or "")
                origen = importlib.util.resolve_name(base, paquete) if nodo.level else base
                if not _del_repo_por_nombre(origen):
                    continue
                modulo = importlib.import_module(origen)
                for alias in nodo.names:
                    if alias.name != "*":
                        valor = getattr(modulo, alias.name, None)
                        if valor is None:
                            valor = importlib.import_module(f"{origen}.{alias.name}")
                        ligados[alias.asname or alias.name] = valor
        except (ImportError, ValueError):  # a module this install cannot load reaches nothing here
            continue
    return ligados


def _valor(nodo: ast.AST, nombres: dict[str, object]) -> object:
    """What ``x`` or ``x.y`` names, for the two shapes a module call takes; ``None`` otherwise."""
    if isinstance(nodo, ast.Name):
        return nombres.get(nodo.id)
    if isinstance(nodo, ast.Attribute) and isinstance(nodo.value, ast.Name):
        base = nombres.get(nodo.value.id)
        if isinstance(base, (types.ModuleType, type)):
            return getattr(base, nodo.attr, None)
    return None


def _resolves(fn: types.FunctionType, arbol: ast.AST, nombres: dict[str, object]) -> Iterator[Sitio]:
    """The sink calls in ``fn``'s own source: a connection, a site-approval write, or a write of
    the operator's pricing state on a typed receiver."""
    archivo = inspect.getsourcefile(fn) or "?"
    raiz = _raiz_del_repo(archivo)
    tipados = _receptores_tipados(arbol, nombres)
    for nodo in ast.walk(arbol):
        if not isinstance(nodo, ast.Call):
            continue
        llamado = _valor(nodo.func, nombres)
        if llamado is credentials.resolve:
            grupo = _valor(nodo.args[0], nombres) if nodo.args else None
            sistema = grupo.system if isinstance(grupo, credentials.ConnectionGroup) else SIN_LEER
            yield Sitio(raiz, _funcion_que_contiene(arbol, nodo, fn.__name__), sistema)
        elif (getattr(llamado, "__module__", None), getattr(llamado, "__qualname__", None)) == _ESCRITURA_DE_APROBACION:
            yield Sitio(
                raiz, _funcion_que_contiene(arbol, nodo, fn.__name__), _REGISTRO_DE_SITIOS, APROBACION_DE_SITIO,
            )
        elif (almacen := _escritura_de_estado(nodo, tipados)) is not None:
            yield Sitio(raiz, _funcion_que_contiene(arbol, nodo, fn.__name__), almacen, ESTADO_DEL_OPERADOR)


def _escritura_de_estado(llamada: ast.Call, tipados: dict[str, tuple[str, str]]) -> str | None:
    """The store ``llamada`` writes when it is ``x.record(...)`` or ``x.append(...)`` on a name
    annotated with that store's class; ``None`` otherwise -- a list's ``append`` included."""
    funcion = llamada.func
    if not (isinstance(funcion, ast.Attribute) and isinstance(funcion.value, ast.Name)):
        return None
    clase = tipados.get(funcion.value.id)
    if clase is None:
        return None
    metodo, almacen = _ESCRITURAS_DE_ESTADO[clase]
    return almacen if funcion.attr == metodo else None


def _receptores_tipados(arbol: ast.AST, nombres: dict[str, object]) -> dict[str, tuple[str, str]]:
    """The names in ``arbol`` annotated with one of the operator's stores, and which store.

    A parameter (``ledger: PriceLedger | None = None``) or an annotated assignment. A string
    annotation is read too. A name reassigned later keeps its annotation's type, which is what
    the code means by it (``ledger = ledger or default_ledger()``).
    """
    tipados: dict[str, tuple[str, str]] = {}
    for nombre, anotacion in _anotaciones(arbol):
        for parte in _partes(anotacion):
            clase = _clase_de_estado(_valor(parte, nombres))
            if clase is not None:
                tipados[nombre] = clase
    return tipados


def _anotaciones(arbol: ast.AST) -> Iterator[tuple[str, ast.AST]]:
    for nodo in ast.walk(arbol):
        if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef)):
            argumentos = nodo.args
            todos = (*argumentos.posonlyargs, *argumentos.args, *argumentos.kwonlyargs)
            yield from ((arg.arg, arg.annotation) for arg in todos if arg.annotation is not None)
        elif isinstance(nodo, ast.AnnAssign) and isinstance(nodo.target, ast.Name):
            yield nodo.target.id, nodo.annotation


def _partes(anotacion: ast.AST) -> Iterator[ast.AST]:
    """The nodes of an annotation, with a string annotation parsed into its own."""
    for parte in ast.walk(anotacion):
        if isinstance(parte, ast.Constant) and isinstance(parte.value, str):
            try:
                yield from ast.walk(ast.parse(parte.value, mode="eval"))
            except SyntaxError:
                continue
        else:
            yield parte


def _clase_de_estado(obj: object) -> tuple[str, str] | None:
    clave = (getattr(obj, "__module__", None), getattr(obj, "__qualname__", None))
    return clave if clave in _ESCRITURAS_DE_ESTADO else None


def _armado_de_herramientas(arbol: ast.AST, nombres: dict[str, object]) -> set[int]:
    """The nodes inside the arguments of a ``Tool(...)`` call.

    Building a tool does not run it: ``Tool(prepare=_odoo_prepare, ...)`` stores the function.
    Without this boundary, anything that reads the registry -- ``intake_scan`` lists every
    tool's columns -- would reach every tool's code, and count as opening Odoo.
    """
    adentro: set[int] = set()
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Call) and _valor(nodo.func, nombres) is Tool:
            for argumento in (*nodo.args, *(k.value for k in nodo.keywords)):
                adentro.update(id(n) for n in ast.walk(argumento))
    return adentro


def _referidos(arbol: ast.AST, nombres: dict[str, object]) -> Iterator[object]:
    armado = _armado_de_herramientas(arbol, nombres)
    for nodo in ast.walk(arbol):
        if isinstance(nodo, (ast.Name, ast.Attribute)) and id(nodo) not in armado:
            valor = _valor(nodo, nombres)
            if valor is not None:
                yield valor


def _funciones(obj: object, propios: frozenset[str]) -> Iterator[object]:
    """The functions ``obj`` holds: itself, a partial's target, a container's values, or a
    repo class's methods. Never an instance: reading its attributes could run code."""
    if isinstance(obj, types.MethodType):
        yield obj.__func__
    elif isinstance(obj, types.FunctionType):
        yield obj
    elif isinstance(obj, functools.partial):
        yield from _funciones(obj.func, propios)
    elif isinstance(obj, dict):
        for valor in obj.values():
            yield from _funciones(valor, propios)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for valor in obj:
            yield from _funciones(valor, propios)
    elif isinstance(obj, type) and _del_repo(obj, propios):
        for valor in vars(obj).values():
            if isinstance(valor, (staticmethod, classmethod)):
                valor = valor.__func__
            elif isinstance(valor, property):
                valor = valor.fget
            if isinstance(valor, types.FunctionType):
                yield valor


def _funcion_que_contiene(arbol: ast.AST, llamada: ast.AST, por_defecto: str) -> str:
    """The innermost ``def`` around ``llamada`` (a resolve in a nested helper names it)."""
    dueno = por_defecto
    for nodo in ast.walk(arbol):
        if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
            hijo is llamada for hijo in ast.walk(nodo)
        ):
            dueno = nodo.name  # ast.walk is breadth-first: the last match is the innermost
    return dueno


@functools.lru_cache(maxsize=None)
def _raiz_del_repo(archivo: str) -> str:
    """``archivo`` relative to the repo, with ``/``: the shape the test's scan reports."""
    ruta = Path(archivo).resolve()
    raiz = Path(__file__).resolve().parents[1]
    try:
        return ruta.relative_to(raiz).as_posix()
    except ValueError:
        return ruta.as_posix()
