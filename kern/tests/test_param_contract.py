"""Lo que cada herramienta acepta en ``params``: declarado, y la declaracion dice la verdad.

Plan ``specs/003-frontera-determinista/plan.md`` (PR-2a, invariantes I7 e I8, propiedad P7).
Antes, 430 claves distintas leidas con ``params.get()`` en 82 archivos y 0 declaradas: una
clave mal escrita (``service_levl=0.99``) corria con el default y devolvia ``ok``.

Tres mitades:

1. **la lista**: toda herramienta declara su contrato (``scm_agent/tool_params.py``) o esta
   en :data:`UNDECLARED_PARAM_TOOLS`, que solo se achica.
2. **la verdad**: lo que el codigo lee -- cosechado por AST en sus ``_x_prepare``/``_x_run``,
   en los ayudantes de ``tools.py`` que reciben ``params`` y en las funciones del job que
   reciben ``params`` -- esta declarado; lo declarado se lee (o figura como dinamico, con su
   razon); y un default declarado es el mismo literal que el codigo usa.
3. **el efecto**: una clave que no declara vuelve nombrada en ``ignored_params``; en una
   superficie publica, ademas, ninguna clave ``local`` o ``internal`` llega al job.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from nosilo_core import llm
from nosilo_core.registry import EXPOSURE_PUBLIC, ParamSpec, Prepared, Produced, Tool, ToolRegistry
from scm_agent import Orchestrator, surface
from scm_agent.tools import build_default_registry

RAIZ = Path(__file__).resolve().parents[1]

#: Las herramientas que todavia no declaran sus parametros. SOLO SE ACHICA: una nueva no
#: entra aca, declara (ver el principio I de la constitucion).
UNDECLARED_PARAM_TOOLS = frozenset({
    "acceptance_sampling", "audit_evidence", "channel_replenishment", "cost_to_serve",
    "cross_impact", "cycle_count", "ddmrp", "dea", "digital_twin", "disruption_scan", "drp",
    "earned_value", "excel_replenishment", "excess_obsolete", "facility_location", "fefo",
    "flow_map", "forecast", "hat_settlement", "hat_tension", "import_case", "intake_scan",
    "iso_ops", "landed_cost", "launch_readiness", "leadership_chain", "learning_curve",
    "markdown_liquidation", "multi_echelon", "network_design", "odoo_replenishment",
    "org_friction_audit", "price_intelligence", "price_watch", "procedure_audit",
    "procedure_draft", "queuing", "reconciliation", "repricing", "returns", "risk",
    "scheduling", "scor_iso_audit", "service_scan", "shopify_replenishment", "simulation",
    "slotting", "sop", "sourcing", "supplier_management", "transportation", "vehicle_routing",
    "warehouse_layout", "whatif"
})

#: Claves que el codigo lee sin un literal a la vista (por una constante, o por un ayudante
#: que no esta en ``tools.py``), con la razon. Por herramienta.
DYNAMIC_KEYS: dict[str, dict[str, str]] = {
    "inventory_optimization": {
        "state_client_id": "la lee forecast_cycle.store_from_params via _record_state (PARAM_CLIENT_ID)",
        "state_path": "la lee forecast_cycle.store_from_params via _record_state (PARAM_BASE_PATH)",
    },
}


@pytest.fixture(scope="module")
def registro():
    return build_default_registry()


# -- 1. la lista ---------------------------------------------------------------------------


def test_toda_herramienta_declara_o_esta_en_la_lista(registro):
    sin_declarar = sorted(t.key for t in registro.list() if t.param_specs is None)
    nuevas = sorted(set(sin_declarar) - UNDECLARED_PARAM_TOOLS)

    assert not nuevas, f"herramienta(s) sin contrato de parametros y fuera de la lista: {nuevas}"


def test_la_lista_no_tiene_entradas_viejas(registro):
    claves = {t.key for t in registro.list()}
    declaradas = {t.key for t in registro.list() if t.param_specs is not None}

    assert not sorted(UNDECLARED_PARAM_TOOLS & declaradas), "ya declaran: sacalas de la lista"
    assert not sorted(UNDECLARED_PARAM_TOOLS - claves), "ya no existen: sacalas de la lista"


# -- 2. la verdad: la cosecha del codigo ---------------------------------------------------

_TOOLS = RAIZ / "scm_agent" / "tools.py"


def _arbol(ruta: Path) -> ast.Module:
    return ast.parse(ruta.read_text(encoding="utf-8"))


def _lecturas(funcion: ast.AST, nombres: set[str]) -> dict[str, object]:
    """clave -> el nodo del default (o None) de cada ``p.get("k", d)``, ``p["k"]`` o
    ``"k" in p`` sobre un nombre de ``nombres`` o un ``<algo>.params``."""
    def es_params(nodo):
        return (isinstance(nodo, ast.Name) and nodo.id in nombres) or (
            isinstance(nodo, ast.Attribute) and nodo.attr == "params")

    leidas: dict[str, object] = {}
    for n in ast.walk(funcion):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get"
                and es_params(n.func.value) and n.args and isinstance(n.args[0], ast.Constant)
                and isinstance(n.args[0].value, str)):
            leidas.setdefault(n.args[0].value, n.args[1] if len(n.args) > 1 else None)
        elif isinstance(n, ast.Subscript) and es_params(n.value) and isinstance(n.slice, ast.Constant):
            leidas.setdefault(str(n.slice.value), None)
        elif (isinstance(n, ast.Compare) and len(n.ops) == 1 and isinstance(n.ops[0], ast.In)
              and isinstance(n.left, ast.Constant) and es_params(n.comparators[0])):
            leidas.setdefault(str(n.left.value), None)
    return leidas


def _cosecha(clave: str) -> dict[str, object]:
    """Todo lo que la herramienta ``clave`` lee de ``params``, con el nodo de su default."""
    arbol = _arbol(_TOOLS)
    funciones = {n.name: n for n in arbol.body if isinstance(n, ast.FunctionDef)}
    alias_de_jobs = {
        a.asname or a.name: f"jobs.{a.name}"
        for n in arbol.body if isinstance(n, ast.ImportFrom) and n.module == "jobs" for a in n.names
    }
    tool = next(
        n for n in ast.walk(arbol)
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "Tool"
        and any(k.arg == "key" and getattr(k.value, "value", None) == clave for k in n.keywords)
    )
    propias = [getattr(k.value, "id", "") for k in tool.keywords if k.arg in ("prepare", "run")]
    leidas: dict[str, object] = {}
    modulos: set[str] = set()
    for nombre in (p for p in propias if p in funciones):
        leidas.update(_lecturas(funciones[nombre], {"params"}))
        for n in ast.walk(funciones[nombre]):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in alias_de_jobs:
                modulos.add(alias_de_jobs[n.value.id])
            if isinstance(n, ast.Call) and getattr(n.func, "id", "") in funciones and any(
                (isinstance(a, ast.Name) and a.id == "params") or (isinstance(a, ast.Attribute) and a.attr == "params")
                for a in [*n.args, *(k.value for k in n.keywords)]
            ):
                leidas.update(_lecturas(funciones[n.func.id], {"params"}))
    for modulo in modulos:
        for f in ast.walk(_arbol(RAIZ / (modulo.replace(".", "/") + ".py"))):
            if isinstance(f, ast.FunctionDef):
                nombres = {a.arg for a in [*f.args.args, *f.args.kwonlyargs] if a.arg in ("params", "p")}
                if nombres:
                    leidas.update(_lecturas(f, nombres))
    return leidas


def _declaradas(registro):
    return [t for t in registro.list() if t.param_specs is not None]


def test_lo_que_el_codigo_lee_esta_declarado(registro):
    faltan = {
        t.key: sorted(set(_cosecha(t.key)) - {s.name for s in t.param_specs})
        for t in _declaradas(registro)
    }
    faltan = {k: v for k, v in faltan.items() if v}

    assert not faltan, f"el codigo lee claves que la declaracion no nombra: {faltan}"


def test_lo_declarado_se_lee(registro):
    sobran = {
        t.key: sorted({s.name for s in t.param_specs} - set(_cosecha(t.key)) - set(DYNAMIC_KEYS.get(t.key, {})))
        for t in _declaradas(registro)
    }
    sobran = {k: v for k, v in sobran.items() if v}

    assert not sobran, f"declaradas y no leidas (ni dinamicas con razon): {sobran}"


def test_el_default_declarado_es_el_del_codigo(registro):
    distintos = []
    for t in _declaradas(registro):
        for nombre, nodo in _cosecha(t.key).items():
            if nodo is None:
                continue
            try:
                literal = ast.literal_eval(nodo)
            except ValueError:
                continue  # el default es una expresion (una variable): no hay literal que comparar
            spec = next(s for s in t.param_specs if s.name == nombre)
            if spec.default != literal:
                distintos.append(f"{t.key}.{nombre}: declara {spec.default!r}, el codigo usa {literal!r}")

    assert not distintos, distintos


def test_las_dinamicas_dicen_por_que_y_estan_declaradas(registro):
    for clave, dinamicas in DYNAMIC_KEYS.items():
        nombres = {s.name for s in registro.get(clave).param_specs}
        assert set(dinamicas) <= nombres
        assert all(r.strip() for r in dinamicas.values())


def test_la_cosecha_ve_lo_que_lee_inventory_optimization():
    """Control positivo: si la cosecha se vaciara, las dos de arriba pasarian sin mirar."""
    cosecha = _cosecha("inventory_optimization")

    assert {"service_level", "column_overrides", "lead_time_days", "budget"} <= set(cosecha)
    assert len(cosecha) >= 20


# -- 3. el efecto ----------------------------------------------------------------------------


class _SinConocimiento:
    def ground_citations(self, keywords, brief, limit=5):
        return []

    def ground_citations_detailed(self, keywords, brief, limit=5):
        return []

    def warnings(self):
        return []


def _espia(vistos: list[dict], specs: tuple[ParamSpec, ...] | None) -> Tool:
    def prepare(request, provider):
        vistos.append(dict(request.params))
        return Prepared(status="ok", payload=None)

    return Tool(
        key="espia", title="espia", description="test double", intent_keywords=("espia",),
        requires_data=False, prepare=prepare, run=lambda payload, params: Produced(report={}, summary="ok"),
        qa=lambda report: [], deliver=lambda report, out_dir, client: {}, param_specs=specs,
    )


def _correr(specs, params: dict, superficie: str, tmp_path) -> tuple[list[dict], object]:
    vistos: list[dict] = []
    registro = ToolRegistry()
    registro.register(_espia(vistos, specs))
    orquestador = Orchestrator(
        registry=registro, provider=llm.RulesFallback(), knowledge=_SinConocimiento(), clients_root=None,
    )
    res = orquestador.run("espia", job_type="espia", overrides=params, out_dir=tmp_path, surface=superficie)
    return vistos, res


_NOMBRES = st.sampled_from(["alfa", "beta", "gama", "delta", "epsilon", "zeta", "eta", "teta"])
_EXPOSICION = st.sampled_from(["public", "local", "internal"])


@st.composite
def _contrato_y_pedido(draw):
    declaradas = draw(st.lists(_NOMBRES, min_size=1, max_size=4, unique=True))
    specs = tuple(ParamSpec(n, "float", None, "", draw(_EXPOSICION)) for n in declaradas)
    mandadas = draw(st.lists(_NOMBRES, min_size=0, max_size=6, unique=True))
    return specs, {n: 1.0 for n in mandadas}


@given(_contrato_y_pedido(), st.sampled_from(["local", "public"]))
def test_p7_lo_declarado_no_se_nombra_y_lo_desconocido_una_sola_vez(caso, superficie):
    import tempfile

    specs, params = caso
    vistos, res = _correr(specs, params, superficie, Path(tempfile.mkdtemp()))
    declaradas = {s.name: s for s in specs}

    desconocidas = sorted(k for k in params if k not in declaradas)
    no_publicas = sorted(k for k in params if k in declaradas and declaradas[k].exposure != EXPOSURE_PUBLIC)
    esperadas = desconocidas if superficie == "local" else sorted({*desconocidas, *no_publicas})

    assert res.ignored_params == esperadas
    assert len(res.ignored_params) == len(set(res.ignored_params))
    if superficie == "public":
        assert not (set(vistos[0]) & {*desconocidas, *no_publicas}), "llego al job algo que no es publico"
    else:
        assert vistos[0] == params, "en local no se descarta nada"


def test_una_herramienta_sin_declarar_no_nombra_nada(tmp_path):
    _, res = _correr(None, {"cualquier_cosa": 1}, "local", tmp_path)

    assert res.ignored_params == []


def test_una_clave_mal_escrita_ya_no_pasa_en_silencio(tmp_path):
    """El caso del plan: corre igual, y ahora el resultado lo dice."""
    pedido = RAIZ / "data" / "sample_demand.csv"
    orquestador = Orchestrator(
        registry=build_default_registry(), provider=llm.RulesFallback(),
        knowledge=_SinConocimiento(), clients_root=None,
    )

    res = orquestador.run(
        "inventory policy", job_type="inventory_optimization", data_path=str(pedido),
        overrides={"service_levl": 0.99}, out_dir=tmp_path,
    )

    assert res.status == "ok", res.summary
    assert res.ignored_params == ["service_levl"]


def test_en_publico_una_clave_interna_no_llega_al_job(tmp_path):
    """``column_aliases`` la fija el pack vertical: por la superficie publica no entra."""
    specs = importlib.import_module("scm_agent.tool_params").INVENTORY_OPTIMIZATION
    kept, fuera = surface.apply_contract(specs, {"column_aliases": {"x": ["y"]}, "service_level": 0.9}, "public")

    assert fuera == ["column_aliases"]
    assert kept == {"service_level": 0.9}
