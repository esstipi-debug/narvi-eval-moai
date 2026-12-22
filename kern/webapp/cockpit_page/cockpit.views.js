/* Narvi Decision Cockpit: lo que se ve. Cada funcion arma un trozo de pantalla desde `state`. */

const STEPS = ["Ingesta", "Espejo de calidad", "Bandeja y aprobación", "Libro gemelo"];
const ROLE_LABELS = {
  sku: "Código", stock: "Stock", rop: "Punto de reorden", demand: "Demanda por período",
  cost: "Costo unitario", on_order: "En tránsito", order: "Columna de pedido",
};
const STATUS = {
  pedir: ["accent", "pedir"], sin_stock: ["alert", "sin stock"], excluida: ["note", "excluida"],
  en_banda: ["ok", "en banda"], sin_senal: ["note", "sin señal"],
};
const CHECK_STATE = { ok: "ok", aviso: "note", alerta: "alert" };
const PREFLIGHT_VERDICT = {
  error_medido: ["alert", "error medido"], sin_hallazgos: ["ok", "sin hallazgos"],
  no_se_puede_afirmar: ["note", "no se puede afirmar"],
};
const FINDING_STATE = { ok: ["ok", "ok"], aviso: ["note", "aviso"], alerta: ["alert", "alerta"], no_evaluado: ["", "no evaluado"] };
const DATUM_CHIP = { medido: ["ok", "medido"], declarado: ["accent", "declarado"], no_medido: ["note", "no medido"],
  omision: ["", "por omisión"] };
const INPUT_UNIT = { monto_compra: "money", inventario_actual_valor: "money", ventas_anual: "money", cogs_anual: "money",
  dio_objetivo_max: "days", dso_dias: "days", dpo_dias: "days", lead_time_dias: "days" };
const CARD_LEVEL = { verde: ["ok", "verde"], amarillo: ["note", "amarillo"], rojo: ["alert", "rojo"] };
const percent = new Intl.NumberFormat("es-CL", { style: "percent", maximumFractionDigits: 1 });
/** Cuantos codigos de ejemplo se muestran por hallazgo. El informe trae hasta 12. */
const FINDING_SAMPLES = 6;
const FILTERS = [
  ["todas", "Todas"], ["pedir", "Pedir"], ["sin_stock", "Sin stock"], ["excluida", "Excluidas"],
  ["en_banda", "En banda"], ["sin_senal", "Sin señal"],
];
const TWIN_SHEETS = [
  ["Narvi_Datos", "La tabla normalizada con los nombres del motor, como Tabla de Excel."],
  ["Narvi_Propuesta", "Antes, número del motor, propuesto y diferencia por línea. Cada fila recalcula la regla con "
    + "fórmulas nativas que apuntan a tu hoja y dice si coincide con el número de Kern."],
  ["Narvi_Calidad", "El espejo de calidad: cada control con su cantidad y las celdas afectadas."],
  ["Narvi_Mapa", "Qué columna tuya es cada campo, los parámetros del plan y el cambio preparado con su clave y su huella."],
];
const PREVIEW_ROWS = 12;
/** Cuantas filas dibuja una lista larga. Un plan de miles de lineas no puede trabar la pagina. */
const LIST_LIMIT = 300;
let renderedStep = 0;

const chip = (kind, text) => h("span", { class: "chip " + kind }, text);
const micro = (text) => h("div", { class: "micro" }, text);
const message = (kind, ...kids) => h("div", { class: "msg " + kind, role: kind === "alert" ? "alert" : null }, kids);
const errorBox = () => (state.error ? message("alert", state.error) : null);

function actionButton(name, label, props) {
  const busy = state.busy === name;
  return h("button", { type: "button", ...props, class: "btn " + (props.class || ""),
    disabled: props.disabled || Boolean(state.busy), "aria-busy": busy ? "true" : null }, label);
}

/** columns: [texto, esNumero]. rows: arreglos de celdas (texto o nodo). */
function table(columns, rows, extraClass, options) {
  const opts = options || {};
  const head = h("tr", {}, columns.map(([label, isNum]) => h("th", { scope: "col", class: isNum ? "num" : null }, label)));
  const body = rows.map((row) => h("tr", {}, row.map((value, i) => (
    i === opts.rowHeaderCol
      ? h("th", { scope: "row" }, value)
      : h("td", { class: columns[i][1] ? "num" : null, "data-label": columns[i][0] }, value)
  ))));
  const tbl = h("table", { class: extraClass || null },
    opts.caption ? h("caption", { class: "sr" }, opts.caption) : null,
    h("thead", {}, head),
    h("tbody", {}, body));
  const wrapProps = { class: "table-wrap" };
  if (opts.labelledBy || opts.caption) {
    wrapProps.tabindex = "0";
    wrapProps.role = "region";
    if (opts.labelledBy) wrapProps["aria-labelledby"] = opts.labelledBy;
    else wrapProps["aria-label"] = opts.caption;
  }
  return h("div", wrapProps, tbl);
}

function panel(title, aside, ...body) {
  return h("section", { class: "panel" },
    title ? h("div", { class: "panel-head" }, h("h3", {}, title), aside) : null, body);
}

function head(title, text, ...actions) {
  return h("div", { class: "head" }, h("div", {}, h("h2", { id: "view-title", tabindex: "-1" }, title), h("p", {}, text)),
    h("div", { class: "head-actions" }, actions));
}

// ---- cabecera -----------------------------------------------------------------------

function renderSteps() {
  const top = maxStep();
  $("#steps").replaceChildren(...STEPS.map((label, i) => h("li", {},
    h("button", { type: "button", id: "step-" + (i + 1), class: "step" + (i + 1 < state.step ? " done" : ""),
      disabled: i + 1 > top, "aria-current": i + 1 === state.step ? "step" : null, onclick: () => goTo(i + 1) },
      h("span", { class: "step-n" }, i + 1), h("span", { class: "step-label" }, label)))));
}

/** A donde va la planilla. La pagina solo sabe con que direccion habla, y dice eso. */
function renderSeal() {
  let kind = LOCAL_HOSTS.includes(location.hostname) ? "ok" : "";
  let text = "SERVIDOR · " + location.host;
  if (state.mode === "snapshot") {
    kind = "note";
    text = "SIN SERVIDOR · CORRIDA CONGELADA";
  }
  $("#seal").replaceChildren(h("span", { class: "dot " + kind }), h("span", {}, text));
}

function keyPrompt() {
  const input = h("input", { class: "input", id: "api-key", type: "password", autocomplete: "off" });
  return h("form", { class: "banner alert", onsubmit: (event) => { event.preventDefault(); useKey(input.value); } },
    h("div", { class: "field" }, h("label", { for: "api-key" }, "Este servidor pide una clave API para usar el cockpit."), input),
    actionButton("key", "Usar clave", { type: "submit", class: "primary" }));
}

function renderBanner() {
  const kids = [];
  if (state.mode === "snapshot") {
    const meta = snapshot.meta;
    kids.push(h("div", { class: "banner" }, h("span", { class: "dot note" }), h("div", {},
      h("strong", {}, "Sin servidor. "),
      "Estás viendo una corrida real del motor, congelada el " + when(meta.generated_at) + " sobre Kern "
      + meta.kern_commit + ". Podés recorrer las tres muestras. No se puede subir un archivo, recalcular ni "
      + "descargar. Aprobar y deshacer repiten esa corrida: nada se escribe.")));
  }
  if (state.needsKey) kids.push(keyPrompt());
  $("#banner").replaceChildren(...kids);
}

// ---- paso 1: ingesta ----------------------------------------------------------------

function intakeFacts() {
  const limits = state.limits || {};
  if (state.mode === "snapshot") {
    return h("ul", { class: "facts" },
      h("li", {}, "Las tres muestras se pueden recorrer completas: sus números salieron del motor."),
      h("li", {}, "Para usar una planilla tuya, abrí el cockpit desde Kern con ", h("code", {}, "python scripts/run_cockpit.py"), "."));
  }
  const facts = ["Se trabaja sobre una copia: tu archivo no se modifica."];
  if (LOCAL_HOSTS.includes(location.hostname)) {
    facts.push("La planilla se envía a " + location.host + ". Si lanzaste el cockpit en esta máquina, no sale de acá.");
  } else {
    facts.push("La planilla se envía al servidor " + location.host + ".");
  }
  if (limits.session_ttl_seconds) facts.push("La sesión se borra sola a los " + Math.round(limits.session_ttl_seconds / 60) + " minutos.");
  if (limits.max_upload_bytes) facts.push("Tope de archivo: " + Math.round(limits.max_upload_bytes / 1048576) + " MB.");
  return h("ul", { class: "facts" }, facts.map((fact) => h("li", {}, fact)));
}

function dropZone() {
  const off = state.mode === "snapshot";
  const input = h("input", { type: "file", accept: ".xlsx,.xlsm", hidden: true,
    onchange: (event) => loadFile(event.target.files[0]) });
  const open = () => { if (!off && !state.busy) input.click(); };
  const title = off ? "Sin servidor no se puede leer un archivo propio"
    : state.busy === "intake" ? "Leyendo la planilla" : "Soltá la planilla acá, o hacé clic para elegirla";
  const drop = h("div", { class: "drop" + (off ? " off" : ""), id: "drop", role: "button", tabindex: off ? null : "0",
    "aria-disabled": off ? "true" : null, onclick: open,
    onkeydown: (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(); } },
    ondragover: (event) => { event.preventDefault(); if (!off) drop.classList.add("over"); },
    ondragleave: () => drop.classList.remove("over"),
    ondrop: (event) => { event.preventDefault(); drop.classList.remove("over"); if (!off) loadFile(event.dataTransfer.files[0]); } },
    h("div", { class: "drop-title" }, title),
    h("div", { class: "soft" }, "Excel (.xlsx o .xlsm) con una columna de código, una de stock y una de punto de reorden o de demanda."),
    input);
  return drop;
}

function viewIntake() {
  const samples = state.samples.map((sample, i) => h("li", {},
    h("button", { type: "button", class: "sample", id: "sample-" + i, disabled: Boolean(state.busy), onclick: () => loadSample(sample) },
      h("span", { class: "sample-title" }, sample.title),
      h("span", { class: "sample-desc" }, sample.description),
      h("span", { class: "sample-go" }, state.busy === "intake" && state.pendingSample === sample.id ? "Leyendo" : "Cargar muestra"))));
  return h("div", {},
    head("Cargá la planilla de stock", "Kern encuentra la hoja, la fila de encabezado y las columnas. Antes de calcular te muestra qué leyó y qué dejó afuera."),
    errorBox(),
    h("div", { class: "cols intake" },
      h("section", { class: "panel" }, h("div", { class: "panel-body" }, dropZone(), intakeFacts())),
      panel("Planillas de muestra", chip("", "datos sintéticos"),
        samples.length ? h("ul", { class: "samples" }, samples) : h("p", { class: "empty" }, "No hay muestras disponibles."))));
}

// ---- paso 2: espejo de calidad ------------------------------------------------------

function rowFlow(mirror) {
  const count = (key) => (mirror.checks.find((check) => check.key === key) || { count: 0 }).count;
  const parts = [
    ["leídas con código y stock", mirror.plannable_rows, true],
    ["fila TOTAL", count("filas_total")],
    ["con stock y sin código", count("filas_sin_codigo")],
    ["stock no numérico", count("stock_no_numerico")],
  ];
  const rest = mirror.data_rows - parts.reduce((sum, part) => sum + part[1], 0);
  if (rest > 0) parts.push(["sin código ni stock", rest]);
  const shown = parts.filter((part) => part[1] > 0);
  const label = shown.map(([name, n]) => n + " " + name).join(", ");
  return h("div", { class: "panel-body" },
    h("div", { class: "flow", role: "img", "aria-label": "De " + mirror.data_rows + " filas con datos: " + label },
      shown.map(([name, n, ok]) => h("div", { class: "flow-seg" + (ok ? " ok" : ""), style: "flex:" + n, title: n + " " + name }))),
    h("div", { class: "legend" }, shown.map(([name, n, ok]) => h("span", {},
      h("span", { class: "dot " + (ok ? "ok" : "note") }), h("b", { class: "mono" }, n), name))));
}

function checksTable(mirror) {
  return table([["Control"], ["Cant.", true], ["Estado"], ["Qué hizo Kern"]], mirror.checks.map((check) => [
    h("span", { class: "strong" }, check.label),
    num(check.count),
    chip(CHECK_STATE[check.state] || "", check.state),
    h("div", {}, check.detail, check.cells.length
      ? h("div", { class: "cells" }, check.cells.map((cell) => chip("", cell))) : null),
  ]));
}

function paramField(key, label, help) {
  const off = state.mode === "snapshot" || Boolean(state.decision);
  return h("div", { class: "field" }, h("label", { for: "param-" + key }, label),
    h("input", { class: "input num", id: "param-" + key, type: "number", min: "0", step: "any", disabled: off,
      value: state.params[key], oninput: (event) => {
        const value = Number(event.target.value);
        if (Number.isFinite(value)) state.params[key] = value;
      } }),
    h("small", {}, help));
}

/** El umbral se muestra y no se edita: lo fija el servidor, no quien arma el plan. */
function thresholdField() {
  const value = state.limits && state.limits.financial_threshold;
  return h("div", { class: "field" }, h("span", { class: "label" }, "Umbral financiero"),
    h("div", { class: "input num readonly" }, isBlank(value) ? "mal configurado" : money(value)),
    h("small", {}, "lo fija el servidor; sobre este valor, el plan pide firma de Finanzas"));
}

function paramsPanel(mirror) {
  const byDemand = mirror.mode === "demand-cover";
  return panel("Parámetros del plan", null, h("div", { class: "panel-body stack" },
    h("div", { class: "fields" },
      byDemand ? paramField("cover_periods", "Períodos de cobertura", "objetivo = demanda × períodos")
        : paramField("order_up_to_factor", "Factor hasta el objetivo", "objetivo = punto de reorden × factor"),
      thresholdField()),
    state.mode === "snapshot" ? h("p", { class: "muted" }, "Sin servidor los parámetros quedan fijos.") : null,
    state.decision ? h("p", { class: "muted" }, "Hay un plan aplicado en el paso 3: deshacelo antes de recalcular.") : null,
    actionButton("solve", "Calcular con estos parámetros", { id: "solve", disabled: Boolean(state.decision), onclick: solve })));
}

function previewPanel(mirror, preview) {
  const byDemand = mirror.mode === "demand-cover";
  const any = (key) => preview.some((row) => !isBlank(row[key]));
  const columns = [["Fila", true], ["Código"], ["Descripción"], ["Stock", true],
    [byDemand ? "Demanda" : "Punto de reorden", true]];
  if (any("on_order")) columns.push(["En tránsito", true]);
  if (any("cost")) columns.push(["Costo", true]);
  const rows = (state.showAllRows ? preview : preview.slice(0, PREVIEW_ROWS)).map((row) => {
    const cells = [row.row, h("span", { class: "mono strong" }, row.sku), row.name || "",
      num(row.on_hand), num(byDemand ? row.demand_per_period : row.reorder_point)];
    if (any("on_order")) cells.push(num(row.on_order));
    if (any("cost")) cells.push(num(row.cost));
    return cells;
  });
  const toggle = preview.length > PREVIEW_ROWS ? h("button", { type: "button", class: "btn quiet sm", id: "rows-toggle",
    onclick: () => { state.showAllRows = !state.showAllRows; render(); } },
    state.showAllRows ? "Ver menos" : "Ver las " + preview.length + " filas") : null;
  return panel("Lo que Kern leyó", toggle, table(columns, rows));
}

// El Pre-Flight: lo imposible a la vista y cuanto pediria de mas la regla por eso (webapp/preflight.py).

function metricText(metric) {
  const value = metric.dato.valor;
  if (isBlank(value)) return "no medido";
  if (metric.unidad === "dinero") return money(value);
  if (metric.unidad === "fraccion") return percent.format(value);
  return num(value) + (metric.unidad === "dias" ? " días" : "");
}

function capitalText(medida) {
  if (!isBlank(medida.capital_completo.valor)) return ", " + money(medida.capital_completo.valor) + " de capital mal pedido";
  if (medida.capital_parcial.valor > 0) return ", al menos " + money(medida.capital_parcial.valor) + " de capital (hay líneas sin costo)";
  return "; el capital no se mide: faltan costos";
}

/** compact: en el paso 3 los motivos no se listan; estan en el paso 2. */
function preflightLead(informe, compact) {
  const medida = informe.medida;
  if (informe.veredicto === "error_medido") {
    return h("p", { class: "lead" }, "Con el stock negativo de esta planilla, la regla del cockpit pediría "
      + num(medida.unidades.valor) + " unidades de más" + capitalText(medida)
      + ". Es una cota inferior: el stock real puede ser más alto que cero.");
  }
  if (informe.veredicto === "sin_hallazgos") return h("p", { class: "lead" }, "Ninguna clase encontró algo imposible a la vista.");
  const lead = h("p", { class: "lead" }, "Con esta planilla no se puede afirmar que los datos estén limpios.");
  if (compact) return lead;
  return h("div", {}, lead, h("ul", { class: "facts" }, informe.motivos.map((text) => h("li", {}, text))));
}

function findingsTable(informe) {
  return table([["Clase"], ["Estado"], ["Casos", true], ["Qué se vio"]], informe.hallazgos.map((item) => {
    const [kind, label] = FINDING_STATE[item.estado] || ["", item.estado];
    return [
      h("div", {}, h("span", { class: "strong" }, item.nombre), micro(item.clase)),
      chip(kind, label),
      item.evaluado ? num(item.conteo) + " de " + num(item.total) : "—",
      h("div", {}, item.detalle,
        item.metricas.length ? h("dl", { class: "kv" }, item.metricas.map((metric) => [h("dt", {}, metric.etiqueta),
          h("dd", {}, metricText(metric))])) : null,
        item.muestras.length ? h("div", { class: "cells" }, item.muestras.slice(0, FINDING_SAMPLES).map((text) => chip("", text))) : null),
    ];
  }));
}

function preflightPanel(informe) {
  const [kind, label] = PREFLIGHT_VERDICT[informe.veredicto] || ["", informe.veredicto];
  return panel("Pre-Flight: lo imposible a la vista", chip(kind, label),
    h("div", { class: "panel-body stack" }, preflightLead(informe), h("p", { class: "muted" }, informe.politica,
      " Con el maestro, las recepciones y la demanda se evalúan las demás clases: ",
      h("code", {}, "python scripts/preflight.py"), ".")),
    findingsTable(informe),
    h("details", {}, h("summary", {}, "Lo que el Pre-Flight no ve"),
      h("div", { class: "panel-body" }, h("ul", { class: "facts" }, informe.puntos_ciegos.map((text) => h("li", {}, text))))));
}

/** En el paso 3: el veredicto y lo encontrado, con el detalle en el paso 2. */
function preflightNotice(informe) {
  const [kind, label] = PREFLIGHT_VERDICT[informe.veredicto] || ["", informe.veredicto];
  const found = informe.hallazgos.filter((item) => item.evaluado && item.conteo > 0);
  return panel("Aviso del Pre-Flight", chip(kind, label), h("div", { class: "panel-body stack" },
    preflightLead(informe, true),
    found.length ? h("div", { class: "cells" }, found.map((item) => chip((FINDING_STATE[item.estado] || [""])[0],
      item.nombre + ": " + num(item.conteo)))) : null,
    h("div", {}, h("button", { type: "button", class: "btn quiet sm", id: "to-preflight", onclick: () => goTo(2) },
      "Ver el detalle en el espejo de calidad"))));
}

function viewMirror() {
  const { mirror, preview, filename } = state.intake;
  const byDemand = mirror.mode === "demand-cover";
  const columns = table([["Campo"], ["Col."], ["Encabezado en tu planilla"]], mirror.columns.map((column) => [
    h("span", { class: "strong" }, ROLE_LABELS[column.role] || column.role),
    h("span", { class: "mono" }, column.letter), column.header]));
  return h("div", {},
    head("Espejo de calidad",
      filename + ": hoja «" + mirror.sheet + "», encabezado en la fila " + mirror.header_row + ". Kern leyó "
      + mirror.plannable_rows + " códigos de " + mirror.data_rows + " filas con datos.",
      h("button", { type: "button", class: "btn quiet", id: "change-file", onclick: () => goTo(1) }, "Cambiar planilla"),
      actionButton("solve", "Calcular plan", { class: "primary", id: "solve-top", disabled: Boolean(state.decision), onclick: solve })),
    errorBox(),
    h("div", { class: "stack" },
      panel("Adónde fue cada fila", h("span", { class: "muted mono" }, mirror.data_rows + " filas con datos"), rowFlow(mirror)),
      state.intake.preflight ? preflightPanel(state.intake.preflight) : null,
      h("div", { class: "cols mirror" },
        panel("Controles", null, checksTable(mirror)),
        h("div", { class: "stack" },
          panel("Columnas reconocidas", chip("", byDemand ? "cobertura de demanda" : "punto de reorden"), columns),
          paramsPanel(mirror))),
      previewPanel(mirror, preview)));
}

// ---- paso 4: libro gemelo -----------------------------------------------------------

function viewTwin() {
  const name = state.intake.filename.replace(/\.[^.]+$/, "");
  const decision = state.decision;
  const status = decision ? "aprobado por " + decision.approved_by : state.undone ? "deshecho" : "propuesto";
  const item = (label, value) => h("div", {}, h("dt", { class: "micro" }, label), h("dd", {}, value));
  return h("div", {},
    head("Libro gemelo", "Un archivo aparte, " + name + ".narvi.xlsx: tu planilla como estaba, más cuatro hojas. Sin macros.",
      h("button", { type: "button", class: "btn quiet", id: "back-decision", onclick: () => goTo(3) }, "Volver a la bandeja")),
    errorBox(),
    h("div", { class: "cols twin" },
      h("div", { class: "stack" },
        panel("Qué trae", null, table([["Hoja"], ["Contenido"]], TWIN_SHEETS, "sheets")),
        message("", "Los parámetros viven en Narvi_Mapa (celdas B4 y B5). Si los cambiás en Excel, la columna recalculo_excel "
          + "se mueve y la columna coincide marca REVISAR donde ya no da el número de Kern.")),
      h("div", { class: "stack" },
        panel("Descargas", null, h("div", { class: "panel-body downloads" },
          actionButton("download-gemelo", "Descargar libro gemelo", { class: "primary", id: "download-twin",
            disabled: state.mode === "snapshot", onclick: () => download("gemelo") }),
          actionButton("download-aplicada", "Descargar planilla con el pedido aplicado", { id: "download-applied",
            disabled: state.mode === "snapshot" || !decision, onclick: () => download("aplicada") }),
          state.mode === "snapshot" ? h("p", { class: "muted" }, "Sin servidor no se genera el archivo.")
            : !decision ? h("p", { class: "muted" }, "La planilla aplicada existe después de aprobar el plan.") : null)),
        panel("Estado", null, h("dl", { class: "sig" },
          item("Plan", status),
          item("SHA-256 de tu planilla", shortHash(state.intake.mirror.sha256)),
          item("SHA-256 del gemelo", state.twinHash ? shortHash(state.twinHash) : "se informa al descargar"))),
        h("button", { type: "button", class: "btn", id: "restart", onclick: () => { resetSession(); render(); } }, "Cargar otra planilla"))));
}

// ---- armado -------------------------------------------------------------------------

function render() {
  const focused = document.activeElement && document.activeElement.id;
  renderSteps();
  renderSeal();
  renderBanner();
  const view = [viewIntake, viewMirror, viewDecision, viewTwin][state.step - 1]();
  const stepChanged = renderedStep !== state.step;
  const firstRender = renderedStep === 0;
  if (stepChanged) view.classList.add("view");
  renderedStep = state.step;
  $("#view").replaceChildren(view);
  if (typeof renderApoyo === "function") renderApoyo();
  // Al cambiar de paso el foco va al titulo de la pantalla nueva; si no, vuelve a donde estaba.
  const target = stepChanged && !firstRender ? $("#view-title") : focused && document.getElementById(focused);
  if (target && target !== document.activeElement) target.focus({ preventScroll: true });
}
