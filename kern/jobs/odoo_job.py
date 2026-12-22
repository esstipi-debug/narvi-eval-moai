"""Odoo replenishment agent job: read a live Odoo -> forecast -> ranked restock options.

The data-prep + deck half of the ``odoo_replenishment`` tool. Unlike the CSV tools, its
``prepare`` reads from Odoo (the live ``OdooClient`` when ODOO_* credentials are present,
else the offline ``InMemoryOdoo`` stand-in), so the agent can demo the whole connect ->
decide -> write-back loop with no credentials. ``run`` forecasts each SKU and plans the
restock to a target cover, then presents the replenishment as >=2 ranked, executable
options (apply reorder points / raise draft POs / export) honouring the never-unprotected
contract. Writing back to Odoo goes through the connector's safe-staging plane.

``run`` / ``verify`` / ``build_deck`` are deterministic given the connector; ``prepare``
opens the connection. Credentials come from params or the ODOO_* env vars; tests inject a
ready RPC via ``params['odoo_rpc']``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from nosilo_core.escalation import escalation_banner, maybe_escalate_financial
from nosilo_core.guided import ExecutionOption, GuidedOutcome, as_options, verify_guided
from src.connectors import credentials
from src.connectors.odoo import OdooClient, OdooConnector, OdooError, OdooRPC, demo_odoo
from src.connectors.replenish import (
    ReplenishmentLine,
    plan_replenishment,
    resolve_policy_defaults,
)
from src.deliverable import DataSource, Deliverable, Finding, Kpi
from src.export import write_summary_csv


@dataclass(frozen=True)
class OdooReplenishmentReport:
    source: str
    lines: tuple[ReplenishmentLine, ...]
    restock: dict[str, float]
    lead_times: dict[str, float]
    n_skus: int
    n_restock: int
    total_restock: float
    cover_periods: float
    outcome: GuidedOutcome
    summary: str
    #: SKUs whose supplier line carries no declared lead time
    #: (``OdooLeadTimes.missing``). Travels on the report, not just in a log,
    #: because a gap that never reaches the deck reads as the absence of a
    #: problem. The tuple and not the connector's prose: the connector reports
    #: the fact in its own voice, this deck writes the sentence in its own.
    #: Empty by default, so an Odoo with every lead time filled says nothing.
    lead_time_missing: tuple[str, ...] = ()
    #: SKU -> unidades en OC abiertas que el plan desconto, o ``None`` cuando no se
    #: pudo leer (sin modulo de Compras, sin ``qty_received``). ``None`` y ``{}``
    #: significan cosas distintas: el primero es "no se pudo medir", el segundo
    #: "medido, y no viene nada".
    on_order_by_sku: dict[str, float] | None = None
    #: En palabras, que se neteo o por que no. Viaja al resumen, al deck y al CSV.
    netting_note: str = ""
    #: Que paso con la memoria del Tower en esta corrida: el ciclo con el que se
    #: escribio el snapshot ``stock``, o por que no se escribio
    #: (``jobs/state_bridge.py``). Viaja en el reporte y no solo en el resumen, para
    #: que un llamador pueda comprobarlo sin parsear prosa.
    state_note: str = ""
    #: La demanda REALIZADA que el plan pronostico, CON sus fechas, por SKU
    #: (``src.connectors.replenish.demand_points_by_sku``). Viaja en el reporte para que
    #: el puente del Tower la escriba como ``actual_qty`` sin volver a leer el backend, y
    #: con las fechas reales: quien despues pronostica sobre esos puntos no puede
    #: inventarles un dia.
    demand_points: dict[str, tuple[tuple[str, float], ...]] = field(default_factory=dict)
    #: "min_max" when the plan ran the periodic-review policy (always, from
    #: :func:`run`); "cover" is kept for a report built by hand from a cover plan.
    policy: str = "cover"
    #: Cycle service level and review period the minimums were sized with, already
    #: resolved (params > client_profile > the engine's declared default).
    service_level: float | None = None
    review_days: float | None = None
    #: True when ``service_level`` is the engine's 0.95 and not a number the client
    #: gave. The deck has to say so: a default is not a client decision.
    service_level_assumed: bool = True
    #: ``ReplenishmentPlan.assumptions``: the window, every default used and what the
    #: position leaves out. The deliverable lists them under the method.
    assumptions: tuple[str, ...] = ()
    #: SKUs the plan did NOT size for want of a declared lead time (status
    #: "sin_plazo"). Wider than ``lead_time_missing``: it also holds SKUs with no
    #: supplier line at all.
    unsized_no_lead_time: tuple[str, ...] = ()
    #: Lo que el lector tiene que saber del redondeo a la unidad de Odoo: SKU sin unidad
    #: legible (quedaron sin redondear), base sin categoria de unidad, lectura fallida, y
    #: SKU que se compran en otra unidad que la de stock. Vacio cuando no hay nada de
    #: eso: el redondeo en si lo cuentan las lineas (``restock_qty`` contra
    #: ``restock_unrounded``), y un aviso que sale siempre deja de leerse.
    rounding_note: str = ""


#: How many SKUs the missing-lead-time finding names before summarising the rest.
#: A finding listing five thousand codes does not get read; one listing none is
#: not actionable. Mirrors the connector's own cap for the same reason.
_MAX_SKU_NAMED = 10


def read_on_order(connector: OdooConnector) -> tuple[dict[str, float] | None, str]:
    """Lo que ya viene en camino por SKU, o por que no se pudo saber.

    La reposicion dimensiona contra la POSICION (stock + en camino), no contra el
    estante, para no volver a comprar lo que ya se pidio. Cuando el conector no
    puede leer las OC abiertas devuelve ``None`` con la razon, nunca ``{}``: un mapa
    vacio se leeria aguas abajo como "medido, y no viene nada", y cada linea del plan
    declararia una posicion que nadie midio.
    """
    try:
        abiertas = connector.open_purchase_qty_by_sku()
    except OdooError as exc:
        return None, f"no se desconto lo que viene en camino: {exc}"
    partes = [f"descontado lo que viene en camino en {len(abiertas.by_sku)} SKU(s) con OC abierta"]
    descartadas = abiertas.dropped.get("uom_distinta", 0)
    if descartadas:
        partes.append(f"{descartadas} linea(s) de OC en otra unidad de medida quedaron sin contar")
    no_verificables = abiertas.dropped.get("uom_no_verificable", 0)
    if no_verificables:
        partes.append(
            f"{no_verificables} linea(s) de OC quedaron sin contar porque esta base no expone "
            "la unidad de la linea (product_uom): el en-camino esta sub-estimado"
        )
    if abiertas.truncated:
        partes.append("lectura truncada: el en-camino esta sub-estimado y el plan compra de mas")
    return abiertas.by_sku, "; ".join(partes)


def _nombrar(skus: tuple[str, ...] | list[str]) -> str:
    """Hasta `_MAX_SKU_NAMED` codigos y cuantos quedan: un aviso con cinco mil no se lee."""
    resto = len(skus) - _MAX_SKU_NAMED
    return ", ".join(skus[:_MAX_SKU_NAMED]) + (f" y {resto} mas" if resto > 0 else "")


def read_unit_steps(connector: OdooConnector) -> tuple[dict[str, float] | None, str]:
    """El paso de la unidad de cada SKU, y en palabras lo que el redondeo no cubre.

    Mismo contrato que `read_on_order`: una lectura que falla devuelve ``None`` con la
    razon, y el plan escribe esas cantidades sin redondear en vez de inventar un entero.
    La nota sale vacia cuando no hay nada que advertir.
    """
    try:
        unidades = connector.unit_step_by_sku()
    except OdooError as exc:
        return None, f"cantidades SIN redondear a la unidad de Odoo: {exc}"
    partes: list[str] = []
    if unidades.missing:
        partes.append(
            f"{len(unidades.missing)} SKU(s) sin unidad legible quedaron SIN redondear "
            f"({_nombrar(unidades.missing)})"
        )
    if not unidades.category_readable:
        partes.append(
            "esta base no expone la categoria de la unidad: las piezas se redondean a la "
            "precision de Odoo, no a entero"
        )
    if unidades.purchase:
        otras = unidades.purchase_uom_differs
        partes.append(
            f"{len(otras)} SKU(s) se compran en otra unidad que la de stock ({_nombrar(otras)}): "
            "la OC borrador los pide en esa unidad, redondeados hacia arriba"
        )
    return unidades.by_sku, "; ".join(partes)


def read_measured_lead_times(connector: OdooConnector) -> tuple[dict[str, list[float]], str]:
    """SKU -> plazos OBSERVADOS en dias, uno por recepcion, o por que no se pudo medir.

    El plazo MEDIDO, no el declarado. ``declared_lead_times()`` lee
    ``product.supplierinfo.delay``, que es la promesa del ERP: una media sobre ese campo
    no se mueve nunca, y ``lead_time_drift_monitor`` compara justamente medias entre dos
    ciclos. Alimentarlo con la promesa haria que el monitor no pueda disparar jamas --
    peor que no alimentarlo, porque parece que si.

    ``unit="line"`` y no ``"shipment"``: la recepcion colapsada pierde el SKU, y el
    dominio ``outcomes`` es por ``product_id``. Una fila sin SKU o sin plazo se descarta;
    un SKU sin ninguna recepcion medible no entra al mapa -- ausente, nunca una lista
    vacia que se leeria como "medido, y nunca tarda".

    Es una lectura CARA (recorre ``stock.move``), asi que el llamador la pide a
    proposito: ``params['state_record_lead_times']``. Ver ``scm_agent/tools.py``.
    """
    try:
        recepciones = connector.receipts(unit="line")
    except OdooError as exc:
        return {}, f"no se midieron plazos de entrega: {exc}"
    por_sku: dict[str, list[float]] = {}
    sin_sku = 0
    for filas in recepciones.grouped.values():
        for fila in filas:
            sku = fila.get("product_id")
            dias = fila.get("lead_time_days")
            if not sku or dias is None:
                sin_sku += 1
                continue
            por_sku.setdefault(str(sku), []).append(float(dias))
    partes = [f"plazos medidos sobre {sum(len(v) for v in por_sku.values())} recepcion(es) "
              f"en {len(por_sku)} SKU(s)"]
    if sin_sku:
        partes.append(f"{sin_sku} recepcion(es) sin SKU o sin plazo quedaron fuera")
    return por_sku, "; ".join(partes)


def politica_min_max(
    connector: OdooConnector,
    lead_times: dict[str, float],
    *,
    service_level: float | None,
    review_days: float | None,
) -> dict:
    """Los argumentos que pasan ``plan_replenishment`` a la politica min/max.

    Los plazos son los DECLARADOS (``declared_lead_times().declared``): un SKU sin
    plazo no entra y el plan lo devuelve ``sin_plazo``, nunca con un plazo inventado.
    El minimo del proveedor sale de ``primary_supplier_by_sku``, que lo guarda en
    ``_min_qty_by_sku`` al elegir el proveedor: se llama aca para que el plan compre
    en lotes que el proveedor acepta y no solo la PO borrador. Se pasa una copia convertida a unidad de stock: el
    conector reescribe ese mapa en cada llamada.
    """
    skus = [p.sku for p in connector.list_products()]
    connector.primary_supplier_by_sku(skus)
    # min_qty esta en la unidad de COMPRA (supplierinfo.product_uom = uom_po_id, F4);
    # el plan razona en unidad de STOCK: 3 docenas son 36 unidades, no 3.
    try:
        compra = connector.unit_step_by_sku(skus).purchase
    except OdooError:
        compra = {}  # read_unit_steps ya lo declara en rounding_note
    minimos = {sku: q * compra[sku].stock_per_unit if sku in compra else q
               for sku, q in connector._min_qty_by_sku.items()}
    return {
        "lead_time_days_by_sku": dict(lead_times),
        "min_qty_by_sku": minimos,
        "service_level": service_level,
        "review_days": review_days,
    }


def _make_rpc(params: dict) -> tuple[OdooRPC, str]:
    """Resolve the Odoo transport: an injected RPC (tests) -> live OdooClient -> stand-in.

    The live connection comes whole from ``params`` or whole from the ODOO_* environment
    (``src.connectors.credentials``): a caller-supplied ``odoo_url`` never inherits the
    server's key. A partial set raises ``ValueError``, which ``_odoo_prepare`` turns into
    ``needs_data``.
    """
    injected = params.get("odoo_rpc")
    if injected is not None:
        return injected, "injected Odoo RPC"
    conn = credentials.resolve(credentials.ODOO, params)
    if conn is not None:
        return (
            OdooClient(conn["odoo_url"], conn["odoo_db"], conn["odoo_username"], conn["odoo_api_key"]),
            f"live Odoo (db={conn['odoo_db']})",
        )
    return demo_odoo(), "in-memory Odoo stand-in (demo data)"


def prepare(data_path: str | None = None, params: dict | None = None) -> dict:
    """Open the Odoo connection and read the catalog. ``data_path`` is unused (live source)."""
    params = params or {}
    rpc, source = _make_rpc(params)
    connector = OdooConnector(rpc)
    products = connector.list_products()
    return {
        "connector": connector, "source": source, "n_products": len(products),
        "costs": {p.sku: p.cost for p in products},
    }


def _build_outcome(
    n_restock: int, total_restock: float, *, restock_value: float = 0.0, financial_threshold: float = 50_000.0,
    n_unsized: int = 0,
) -> GuidedOutcome:
    """Replenishment as >=2 ranked, executable options (first = recommended default).

    Above ``financial_threshold`` (estimated from Odoo's own product cost), the
    options are gated behind a required finance sign-off instead of being freely
    actionable - see ``nosilo_core.escalation.maybe_escalate_financial``.
    """
    if n_restock > 0:
        options = [
            ExecutionOption(
                label="Apply reorder points in Odoo",
                summary=f"Raise the reorder point (min qty) on {n_restock} SKU(s) to the target cover "
                        "so Odoo's own replenishment generates the orders.",
                score=3.0, recommended=True,
                action="stage + apply stock.warehouse.orderpoint.product_min_qty (reversible)",
                tradeoffs="lowest touch; Odoo drives the POs; fully reversible",
            ),
            ExecutionOption(
                label="Raise draft purchase orders",
                summary=f"Create draft POs for the {total_restock:,.0f} units short across {n_restock} SKU(s).",
                score=2.0,
                action="create draft purchase.order lines for the restock quantities",
                tradeoffs="direct buy; needs a supplier + buyer confirmation in Odoo",
            ),
            ExecutionOption(
                label="Export the plan for review",
                summary="Hand off the replenishment plan without writing anything to Odoo.",
                score=1.0,
                action="export the replenishment plan (no write-back)",
                tradeoffs="zero risk; manual follow-up",
            ),
        ]
        summary = f"{n_restock} SKU(s) below target cover ({total_restock:,.0f} units short): choose how to replenish."
        return maybe_escalate_financial(as_options(summary, options), restock_value, financial_threshold)
    elif n_unsized > 0:
        # Nada que comprar entre los SKU dimensionados NO es "todo sobre el objetivo":
        # un SKU sin plazo o sin historia no se midio. Decir "Hold" ahi es el cero
        # que se lee como medicion.
        options = [
            ExecutionOption(
                label="Load the missing lead times",
                summary=f"{n_unsized} SKU(s) were NOT sized (no supplier lead time or too little "
                        "history); load the supplier delay in Odoo and re-run.",
                score=3.0, recommended=True,
                action="load product.supplierinfo.delay for the unsized SKU(s), then re-run",
                tradeoffs="the only way to size them; manual step in Odoo",
            ),
            ExecutionOption(
                label="Export the current position",
                summary="Export the stock position, with the unsized SKUs named, for the review file.",
                score=1.0,
                action="export the replenishment position (no write-back)", tradeoffs="zero risk",
            ),
        ]
        summary = f"Nothing to buy on the sized SKUs; {n_unsized} SKU(s) were not sized."
    else:
        options = [
            ExecutionOption(
                label="Hold - inventory above target cover",
                summary="Every SKU is above its target cover; no replenishment is needed now.",
                score=3.0, recommended=True,
                action="monitor; no write-back needed", tradeoffs="no cost",
            ),
            ExecutionOption(
                label="Tighten the cover target",
                summary="Lower the target cover to release working capital tied up in stock.",
                score=2.0,
                action="re-run with a shorter cover_periods", tradeoffs="frees cash; less buffer",
            ),
            ExecutionOption(
                label="Export the current position",
                summary="Export the stock-vs-target position for the review file.",
                score=1.0,
                action="export the replenishment position (no write-back)", tradeoffs="zero risk",
            ),
        ]
        summary = "All SKUs above target cover: choose how to proceed."
    return as_options(summary, options)


def run(
    payload: dict, *, cover_periods: float = 8.0, financial_threshold: float = 50_000.0,
    service_level: float | None = None, review_days: float | None = None,
) -> OdooReplenishmentReport:
    """Forecast each SKU from Odoo sales and plan the restock to ``cover_periods`` of demand.

    ``financial_threshold`` gates the options outcome on the restock's estimated $
    value (from Odoo's own product cost) - see ``_build_outcome``.
    """
    connector: OdooConnector = payload["connector"]
    # La llamada completa, no el accesorio `lead_times()`: ese devuelve solo el
    # diccionario y tira el aviso de los SKU sin plazo declarado, que es
    # justamente lo que el deck tiene que decir.
    plazos = connector.declared_lead_times()
    on_order, netting_note = read_on_order(connector)
    csl, review, _defaults = resolve_policy_defaults(service_level, review_days)
    politica = politica_min_max(connector, plazos.declared, service_level=service_level,
                                review_days=review_days)
    pasos, rounding_note = read_unit_steps(connector)
    plan = plan_replenishment(
        connector, cover_periods=cover_periods, store=connector, on_order_by_sku=on_order, **politica,
        unit_step_by_sku=pasos,
    )
    restock = dict(plan.restock)
    total = sum(restock.values())
    n_skus = len(plan.lines)
    costs: dict[str, float] = payload.get("costs", {})
    restock_value = sum(qty * costs.get(sku, 0.0) for sku, qty in restock.items())
    summary = (
        f"Read {n_skus} product(s) from {payload['source']}; {len(restock)} below a "
        f"{cover_periods:.0f}-period cover ({total:,.0f} units short). {netting_note}."
        + (f" {rounding_note}." if rounding_note else "")
    )
    return OdooReplenishmentReport(
        source=str(payload["source"]),
        lines=plan.lines,
        restock=restock,
        lead_times=plazos.declared,
        lead_time_missing=plazos.missing,
        n_skus=n_skus,
        n_restock=len(restock),
        total_restock=total,
        cover_periods=cover_periods,
        outcome=_build_outcome(
            len(restock), total, restock_value=restock_value, financial_threshold=financial_threshold,
            n_unsized=sum(1 for ln in plan.lines if ln.status != "ok"),
        ),
        summary=summary,
        on_order_by_sku=on_order,
        netting_note=netting_note,
        demand_points=plan.demand_points,
        policy="min_max",
        service_level=csl,
        review_days=review,
        service_level_assumed=service_level is None,
        assumptions=plan.assumptions,
        unsized_no_lead_time=tuple(ln.sku for ln in plan.lines if ln.status == "sin_plazo"),
        rounding_note=rounding_note,
    )


def verify(report: OdooReplenishmentReport) -> list[str]:
    """QA gate: a usable plan honours the never-unprotected contract over real products."""
    issues = list(verify_guided(report.outcome))
    if report.n_skus == 0:
        issues.append("no products read from Odoo")
    return issues


def _plazo_declarado(lead_times: dict[str, float], sku: str) -> float | None:
    """El plazo declarado del SKU, o ``None`` cuando el ERP no trae ninguno.

    ``None`` y no ``0.0``: en un CSV se escribe como celda vacia, que es como se
    dice "nadie lo midio" sin romper la columna numerica -- la palabra
    ``src.deliverable.not_measured`` es para el deck, que lo lee una persona.

    El default de ``0.0`` que habia aca fabricaba el mismo cero que el conector
    ya dejo de fabricar (``src/connectors/odoo.py::declared_lead_times``), un
    paso mas abajo y sobre la superficie que el cliente efectivamente mira. Dos
    mitades del mismo defecto: arreglar una sola no cambia nada en pantalla.
    """
    valor = lead_times.get(sku)
    return None if valor is None else round(valor, 1)


def write_operational(report: OdooReplenishmentReport, out_dir: str | Path, client: str = "Client") -> dict[str, Path]:
    """Machine-readable deliverable: one row per SKU with on-hand / forecast / target / restock."""
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "sku": ln.sku,
            "on_hand": round(ln.on_hand, 2),
            "forecast_per_period": round(ln.forecast_per_period, 2),
            "target": round(ln.target, 2),
            "restock_qty": round(ln.restock_qty, 2),
            # Lo que pidio el plan antes de subir a la unidad, y el paso usado. En
            # blanco (no 0) en una linea sin dimensionar o sin unidad legible.
            "restock_unrounded": "" if ln.restock_unrounded is None else round(ln.restock_unrounded, 2),
            "unit_step": "" if ln.unit_step is None else ln.unit_step,
            "lead_time_days": _plazo_declarado(report.lead_times, ln.sku),
            # En blanco (no 0) cuando no se pudo leer lo que viene en camino: la
            # columna vacia dice "no medido", un cero diria "medido, nada en camino".
            "on_order": "" if ln.on_order is None else round(ln.on_order, 2),
            "position": "" if ln.position is None else round(ln.position, 2),
        }
        for ln in report.lines
    ]
    return {"csv": write_summary_csv(rows, d / "odoo_replenishment.csv")}


def _rounding_finding(report: OdooReplenishmentReport) -> Finding | None:
    """El redondeo a la unidad dicho en palabras, o nada si no movio ni dejo de mover nada.

    Un default que cambia un numero se declara: lo que se escribe en Odoo es la cantidad
    redondeada, y el CSV conserva la otra en ``restock_unrounded``.
    """
    subidas = [
        ln for ln in report.lines
        if ln.restock_unrounded is not None and ln.restock_qty > ln.restock_unrounded
    ]
    if not subidas and not report.rounding_note:
        return None
    extra = sum(ln.restock_qty - ln.restock_unrounded for ln in subidas)
    detalle = (
        f"{len(subidas)} SKU(s) subieron a la unidad de su producto en Odoo o al lote del proveedor "
        f"(minimo/multiplo) ({extra:,.1f} "
        "unidades mas en total): una pieza no se parte, el resto va a la precision de su unidad, "
        "y el proveedor impone su minimo y su multiplo. La columna restock_unrounded del CSV "
        "conserva lo que pidio el plan."
    )
    if report.rounding_note:
        detalle += f" {report.rounding_note}."
    return Finding(
        "Cantidades redondeadas hacia arriba a la unidad de Odoo",
        detalle,
        impact="lo que se escribe en Odoo es la cantidad redondeada: la diferencia es stock de mas, nunca de menos",
    )


def build_deck(
    report: OdooReplenishmentReport,
    *,
    client: str = "Client",
    prepared: str = "",
    citations: tuple[str, ...] = (),
    confidence: float = 0.85,
) -> Deliverable:
    """Compose the replenishment study: what is short, by how much, and how to act in Odoo."""
    short = [ln for ln in report.lines if ln.restock_qty > 0]
    findings: list[Finding] = []
    banner = escalation_banner(report.outcome)
    if banner:
        # Leads the deck - the data being correct (outcome.status == ESCALATED)
        # is not the same guarantee as a human ever reading it; state it in words,
        # first, not buried under the routine findings.
        findings.append(Finding("Requires finance sign-off before acting", banner,
                                impact="do not apply until the named approver signs off"))
    if report.lead_time_missing:
        # Before the figures and not after: it qualifies how every number below
        # is read. A supplier missing from the analysis for want of a lead time
        # reads as a supplier without problems unless someone says it was never
        # looked at.
        names = ", ".join(report.lead_time_missing[:_MAX_SKU_NAMED])
        rest = len(report.lead_time_missing) - _MAX_SKU_NAMED
        if rest > 0:
            names += f" and {rest} more"
        findings.append(Finding(
            "Lead times the ERP does not record",
            f"{len(report.lead_time_missing)} SKU(s) carry a supplier line with no declared "
            f"lead time ({names}). They are reported without one rather than with zero: a "
            "blank supplier delay is not a same-day supplier, and zero is the most "
            "favourable reading available. The observed lead time is measured separately, "
            "from receipt dates.",
            impact="read the cover on those SKUs as unverified, not as instant resupply",
        ))
    findings.append(
        Finding(
            f"{report.n_restock} SKU(s) below target cover",
            f"{report.total_restock:,.0f} units short of a {report.cover_periods:.0f}-period cover "
            f"across {report.n_skus} product(s) read from {report.source}.",
            impact="replenish to avoid stockouts on the thin SKUs",
        )
    )
    rounding = _rounding_finding(report)
    if rounding is not None:
        findings.append(rounding)
    if report.on_order_by_sku is None:
        # Que el lector lo vea ANTES de aprobar: sin esto, cada cantidad de abajo
        # puede estar contando de nuevo una OC que ya esta en camino.
        findings.append(
            Finding(
                "Las cantidades NO descuentan lo que ya viene en camino",
                report.netting_note or "no se pudo leer las ordenes de compra abiertas",
                impact="restar a mano las OC abiertas antes de aprobar cualquier linea",
            )
        )
    elif report.netting_note:
        findings.append(
            Finding(
                "Cantidades netas de lo que ya viene en camino",
                report.netting_note,
                impact="las OC abiertas ya estan descontadas; no volver a restarlas",
            )
        )
    if short:
        worst = max(short, key=lambda ln: ln.restock_qty)
        findings.append(
            Finding(
                f"Thinnest SKU: {worst.sku}",
                f"{worst.on_hand:.0f} on hand vs a {worst.target:.0f} target (+{worst.restock_qty:.0f} needed).",
                impact="prioritize this replenishment line",
            )
        )
    kpis = (
        Kpi("Products read", str(report.n_skus), rationale=f"From {report.source}"),
        Kpi("SKUs to replenish", str(report.n_restock), target="0", rationale="Below target cover"),
        Kpi("Units short", f"{report.total_restock:,.0f}", target="0", rationale="Total restock to reach target"),
        Kpi("Cover target", f"{report.cover_periods:.0f} periods", rationale="Demand periods to cover"),
    )
    data_sources = (
        DataSource("Products / stock / sales", "Odoo ERP (XML-RPC: product.product, stock.quant, sale.order)", "live"),
        DataSource("Reorder rules write-back", "Odoo stock.warehouse.orderpoint", "on apply"),
    )
    recommendations = [
        "Apply the reorder points (min qty = target cover) so Odoo replenishes automatically.",
        "Or raise draft POs for the short quantities for buyer confirmation in Odoo.",
    ]
    return Deliverable(
        title="Odoo Replenishment",
        client=client,
        summary=report.summary,
        findings=tuple(findings),
        kpis=kpis,
        data_sources=data_sources,
        recommendations=tuple(recommendations),
        citations=tuple(citations),
        confidence=confidence,
        residual=(f"{banner} " if banner else "")
                 + "Applying reorder points or POs writes to Odoo through the connector's safe-staging "
                   "plane (dry-run, reversible); a human approves before anything is committed.",
        prepared=prepared,
    )
