(function () {
  "use strict";

  var LANG_KEY = "lp_demo_lang";
  var USD_RE = new RegExp("\\u0024\\s*([0-9][0-9.,]*)(?:\\s*USD)?", "gi");
  var I18N = {
    es: {
      title: "Kern — Diagnóstico gratis y simulador Nivel 0",
      skip: "Ir al contenido principal", navDecisions: "Decisiones", navPacks: "Paquetes →",
      kicker: "Diagnóstico gratis · nivel 0 · sin tarjeta · sin tocar tu ERP",
      h1: "Cuánto capital está inmovilizado en tu inventario — y qué área paga cada jugada",
      lede: "Prueba dos choques reales (campaña comercial y compra con descuento) o sube tu CSV/Excel anónimo. Cada cifra sale del motor determinista; la consulta secundaria solo explica y simula en rama aislada.",
      findingsH: "Hallazgos pre-calculados (clic para inspeccionar)", findingsBadge: "Motor determinista · Nivel 0",
      tabCampana: "1 · ¿Aguanta la campaña?", tabDescuento: "2 · ¿Conviene el descuento?", tabArchivo: "3 · Tu propio CSV / Excel",
      campH2: "Simulador de campaña vs. inventario y reposiciones",
      campSub: "Marketing propone subir la demanda. Mira si quiebras, cuántos días debes esperar o cuánto cuesta cubrir con flete urgente.",
      lblStockIni: "Stock hoy (u)", lblDemBase: "Demanda base / día", lblInicio: "Inicio campaña (día)",
      lblDur: "Duración (días)", lblLift: "Alza esperada (%)", lblRepDia: "Próxima OC llega (día)",
      lblRepQty: "Cantidad OC (u)", lblHoriz: "Horizonte (días)", btnCampana: "Simular campaña →",
      descH2: "Compra por volumen: Compras vs. Finanzas y Operación",
      descSub: "Un descuento unitario puede disparar capital inmovilizado y costo de bodega. Si no declaras peso o vida útil, queda marcado «No medido».",
      lblDemAnual: "Demanda anual (u)", lblStdSem: "Desv. semanal (u)", lblLtSem: "Plazo entrega (sem)",
      lblCostoU: "Costo unitario (moneda)", lblLoteAct: "Lote actual (u)", lblLoteProp: "Lote oferta (u)",
      lblDescPct: "Descuento oferta (%)", lblHold: "Tasa mantener (%/año)", lblPeso: "Peso u. kg (opcional)",
      lblDist: "Distancia km (opcional)", btnDescuento: "Medir impacto entre áreas →",
      fileH2: "Sube tu archivo anónimo o prueba un ejemplo en 1 clic",
      btnSampleStock: "Ejemplo stock (8 SKUs)", btnSampleSales: "Ejemplo ventas (52 semanas)",
      dropTitle: "CSV o Excel anónimo (máx. 5 MB / 5.000 filas)",
      dropHint: "Puedes anonimizar los SKU (SKU-001) y borrar proveedores.",
      btnInspect: "Analizar archivo (Nivel 0) →",
      legacySummary: "Descargar diagnóstico completo en Excel o medir brecha de plazos de entrega (opcional)",
      legacyDesc: "Si deseas el libro Excel trazable fila a fila o cruzar recepciones vs. demanda, deja tu correo para emitir el archivo temporal:",
      lblLegacyEmail: "Correo para emitir libro", lblLegacyMode: "Tipo de libro",
      lblLegacyFile2: "Archivo de demanda (para brecha)", legacySample: "Generar Excel con ejemplo",
      legacyUpload: "Generar Excel con mi archivo", apoyoToggle: "Consulta y simulación",
      branchBase: "Rama base", branchIsolated: "Rama aislada", btnNewBranch: "Nueva rama",
      btnBackBase: "Volver a base", btnCloseDrawer: "Cerrar", chatTitle: "Consulta y simulación (Rama aislada)",
      chatCtxDefault: "Contexto activo: Campaña", lblChatInput: "Consulta operativa o simulación contrafactual",
      chatPh: "Pregunta sobre tus números o prueba otra jugada...", chatSend: "Enviar",
      drawerNote: "Solo explica y simula sobre el motor determinista; nunca escribe en tu ERP.",
      doesH: "Qué hace este motor (hoy)", doesNotH: "Qué NO hace", notMeasured: "No medido",
      routeSteps: ["1. Panorama", "2. Causas y cruces", "3. Decisión"], recBadge: "Recomendado",
      simBranchBtn: "Simular en rama aislada", errSelectFile: "Selecciona un archivo CSV o Excel primero.",
      errInvalidEmail: "Ingresa un email válido para emitir el Excel.", errAttachFiles: "Adjunta el/los archivo(s) arriba.",
      errGenerating: "Generando...", downloadExcel: "Descargar Excel ↓"
    },
    en: {
      title: "Kern — Free Level-0 diagnostic and decision simulator",
      skip: "Skip to main content", navDecisions: "Decisions", navPacks: "Packages →",
      kicker: "Free diagnostic · level 0 · no card · zero ERP access",
      h1: "How much capital is tied up in your inventory — and which team pays for each call",
      lede: "Test two cross-area clashes (promo campaign and volume discount) or upload an anonymized CSV/Excel. Every figure comes from the deterministic engine; secondary consultation runs in an isolated branch.",
      findingsH: "Pre-calculated findings (click to inspect)", findingsBadge: "Deterministic engine · Level 0",
      tabCampana: "1 · Campaign feasibility", tabDescuento: "2 · Cross-area discount", tabArchivo: "3 · Your CSV / Excel",
      campH2: "Campaign simulator vs. stock and incoming purchase orders",
      campSub: "Marketing wants a demand lift. Check if stock breaks, how many days to wait, or what expediting costs.",
      lblStockIni: "On-hand today (u)", lblDemBase: "Base demand / day", lblInicio: "Campaign start (day)",
      lblDur: "Duration (days)", lblLift: "Expected lift (%)", lblRepDia: "Next PO arrival (day)",
      lblRepQty: "PO quantity (u)", lblHoriz: "Horizon (days)", btnCampana: "Simulate campaign →",
      descH2: "Volume discount: Purchasing vs. Finance & Operations",
      descSub: "A unit discount can inflate working capital and holding cost. Leave weight or shelf life blank to see 'Not measured'.",
      lblDemAnual: "Annual demand (u)", lblStdSem: "Weekly std dev (u)", lblLtSem: "Lead time (weeks)",
      lblCostoU: "Unit cost (currency)", lblLoteAct: "Current lot (u)", lblLoteProp: "Proposed lot (u)",
      lblDescPct: "Offer discount (%)", lblHold: "Holding rate (%/yr)", lblPeso: "Unit weight kg (optional)",
      lblDist: "Distance km (optional)", btnDescuento: "Measure cross-area impact →",
      fileH2: "Upload an anonymized file or run a 1-click sample",
      btnSampleStock: "Sample stock (8 SKUs)", btnSampleSales: "Sample sales (52 weeks)",
      dropTitle: "Anonymized CSV or Excel (max 5 MB / 5,000 rows)",
      dropHint: "You can anonymize SKU codes (SKU-001) and strip vendor names.",
      btnInspect: "Inspect file (Level 0) →",
      legacySummary: "Download full Excel workbook or measure supplier lead-time gap (optional)",
      legacyDesc: "Enter an email if you want the row-by-row Excel workbook or 2-file lead-time valuation:",
      lblLegacyEmail: "Email for workbook delivery", lblLegacyMode: "Workbook type",
      lblLegacyFile2: "Demand file (for gap value)", legacySample: "Build Excel from sample",
      legacyUpload: "Build Excel from my file", apoyoToggle: "Consult & simulate",
      branchBase: "Base branch", branchIsolated: "Isolated branch", btnNewBranch: "New branch",
      btnBackBase: "Back to base", btnCloseDrawer: "Close", chatTitle: "Consult & simulate (Isolated branch)",
      chatCtxDefault: "Active context: Campaign", lblChatInput: "Operational query or counterfactual simulation",
      chatPh: "Ask about these numbers or test a variation...", chatSend: "Send",
      drawerNote: "Only explains and simulates on top of the deterministic engine; never writes to your ERP.",
      doesH: "What this engine does (today)", doesNotH: "What it does NOT do", notMeasured: "Not measured",
      routeSteps: ["1. Overview", "2. Causes & cross-impact", "3. Decision"], recBadge: "Recommended",
      simBranchBtn: "Simulate in isolated branch", errSelectFile: "Select a CSV or Excel file first.",
      errInvalidEmail: "Enter a valid email to generate the workbook.", errAttachFiles: "Attach the required file(s) above.",
      errGenerating: "Building...", downloadExcel: "Download Excel ↓"
    }
  };

  var DOES_LIST = {
    es: [
      "Simula campañas y compras con matemática determinista (HiGHS / LP y políticas de inventario), nunca con un LLM.",
      "Audita tus CSV/Excel antes de calcular (stock negativo, duplicados, costos en cero, códigos sin ceros).",
      "Muestra qué área gana y qué área paga cada jugada, y declara «No medido» cuando falta un dato."
    ],
    en: [
      "Simulates promos and purchase trade-offs with deterministic math (HiGHS LP and inventory policies), never an LLM.",
      "Audits CSV/Excel extracts before computing (negative stock, duplicate SKUs, zero costs, stripped leading zeros).",
      'Shows which department gains and which pays for each call, marking missing inputs as "Not measured".'
    ]
  };

  var PRECALC_FINDINGS = {
    es: [
      { id: "camp-60", badge: "Quiebre en campaña", st: "bad", title: "Campaña +60% quiebra antes de la OC", desc: "Stock 1.170 u cae antes del día 20. Compara esperar 15 días vs puente aéreo.", action: "campana" },
      { id: "desc-2", badge: "Choque entre áreas", st: "bad", title: "Descuento 2% sube el costo neto del sistema", desc: "Lote 800 u baja precio unitario pero dispara WACC (12%) y bodega (30%).", action: "descuento" },
      { id: "stock-8", badge: "Nivel 0 · CSV", st: "accent", title: "Stock ejemplo (8 SKUs): capital detenido y corte 1%", desc: "Audita stock negativo, duplicados y costos en cero con regla de corte 1%.", action: "sample-stock" },
      { id: "sales-52", badge: "Tendencia · CSV", st: "warn", title: "Ventas (52 semanas): detectar SKUs en caída >= 15%", desc: "Identifica demanda intermitente o en descenso antes de comprometer caja.", action: "sample-sales" }
    ],
    en: [
      { id: "camp-60", badge: "Promo stockout", st: "bad", title: "+60% promo breaks before next PO arrives", desc: "1,170 u stock breaks before day 20. Compare waiting 15 days vs expedite.", action: "campana" },
      { id: "desc-2", badge: "Cross-area clash", st: "bad", title: "2% discount increases net system cost", desc: "800 u lot cuts unit price but inflates WACC (12%) and holding cost (30%).", action: "descuento" },
      { id: "stock-8", badge: "Level 0 · CSV", st: "accent", title: "Sample stock (8 SKUs): tied-up cash & 1% cutoff", desc: "Audits negative stock, duplicates, and zero costs with 1% cutoff rule.", action: "sample-stock" },
      { id: "sales-52", badge: "Trend · CSV", st: "warn", title: "Sample sales (52 wks): SKUs declining >= 15%", desc: "Flags intermittent or declining demand before locking working capital.", action: "sample-sales" }
    ]
  };

  function detectLang() {
    var q = (new URLSearchParams(location.search).get("lang") || "").toLowerCase();
    if (q === "en" || q === "es") return q;
    var p = location.pathname;
    while (p.length > 1 && p.slice(-1) === "/") p = p.slice(0, -1);
    if (p.slice(-8) === "/demo/en") return "en";
    var s = localStorage.getItem(LANG_KEY);
    return (s === "en" || s === "es") ? s : "es";
  }

  var state = {
    lang: detectLang(),
    activeTab: "campana",
    activeFinding: "camp-60",
    sessionId: null,
    activeContext: {},
    legacyRunSeq: 0,
    activeLegacyAbort: null,
    routeStepByPanel: { campana: 1, descuento: 1, archivo: 1 }
  };

  function t(k) { return (I18N[state.lang] && I18N[state.lang][k]) || I18N.es[k] || k; }
  function cleanUiText(raw) { return String(raw == null ? "" : raw).replace(USD_RE, function (_m, num) { return num + " USD"; }); }
  function money(x) { return (x == null || !isFinite(Number(x))) ? t("notMeasured") : Math.round(Number(x)).toLocaleString("en-US") + " USD"; }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  function clearEl(node) { while (node.firstChild) node.removeChild(node.firstChild); }
  function appendChip(parent, cls, text) { parent.appendChild(el("span", "chip" + (cls ? " " + cls : ""), text)); }

  function buildTable(captionText, headers, rows, numCols) {
    var wrap = el("div", "table-wrap");
    wrap.setAttribute("role", "region");
    wrap.setAttribute("tabindex", "0");
    wrap.setAttribute("aria-label", captionText);
    var tbl = el("table", "tbl");
    tbl.appendChild(el("caption", null, captionText));
    var thead = document.createElement("thead");
    var trH = document.createElement("tr");
    headers.forEach(function (h, idx) {
      var th = el("th", numCols && numCols[idx] ? "num" : null, h);
      th.setAttribute("scope", "col");
      trH.appendChild(th);
    });
    thead.appendChild(trH);
    tbl.appendChild(thead);
    var tbody = document.createElement("tbody");
    rows.forEach(function (r) {
      var tr = document.createElement("tr");
      r.forEach(function (cell, idx) { tr.appendChild(el("td", numCols && numCols[idx] ? "num" : null, cleanUiText(cell))); });
      tbody.appendChild(tr);
    });
    tbl.appendChild(tbody);
    wrap.appendChild(tbl);
    return wrap;
  }

  function renderBoundedPaths(paths) {
    var grid = el("div", "paths-grid");
    paths.forEach(function (p) {
      var card = el("article", "path-card" + (p.recommended ? " rec" : ""));
      var head = el("div", "finding-top");
      head.appendChild(el("h3", null, p.title));
      if (p.recommended) appendChip(head, "ok", t("recBadge"));
      card.appendChild(head);
      card.appendChild(el("p", null, cleanUiText(p.detail)));
      if (p.actionLabel && p.onAction) {
        var row = el("div", "path-actions");
        var btn = el("button", "btn btn-sm " + (p.recommended ? "btn-primary" : "btn-ghost"), p.actionLabel);
        btn.type = "button";
        btn.addEventListener("click", p.onAction);
        row.appendChild(btn);
        card.appendChild(row);
      }
      grid.appendChild(card);
    });
    return grid;
  }

  function renderRouteInspector(container, panelKey, headerNode, levelNodes) {
    clearEl(container);
    container.appendChild(headerNode);
    var nav = el("div", "route-nav");
    nav.setAttribute("role", "group");
    nav.setAttribute("aria-label", state.lang === "en" ? "Inspection levels" : "Niveles de inspección");
    var bodyHost = el("div", "route-panel");
    var steps = t("routeSteps");
    var current = state.routeStepByPanel[panelKey] || 1;
    function paint(stepNum) {
      state.routeStepByPanel[panelKey] = stepNum;
      clearEl(nav);
      clearEl(bodyHost);
      steps.forEach(function (label, idx) {
        var n = idx + 1;
        var b = el("button", "route-step", label);
        b.type = "button";
        if (n === stepNum) b.setAttribute("aria-current", "step");
        b.addEventListener("click", function () { paint(n); });
        nav.appendChild(b);
      });
      var node = levelNodes[stepNum - 1];
      if (node) bodyHost.appendChild(node);
      if (stepNum < 3) {
        var nextRow = el("div", "row actions-row");
        var nextBtn = el("button", "btn btn-ghost btn-sm", (state.lang === "en" ? "Next: " : "Siguiente: ") + steps[stepNum]);
        nextBtn.type = "button";
        nextBtn.addEventListener("click", function () { paint(stepNum + 1); });
        nextRow.appendChild(nextBtn);
        bodyHost.appendChild(nextRow);
      }
    }
    container.appendChild(nav);
    container.appendChild(bodyHost);
    paint(current);
  }

  function switchTab(next) {
    state.activeTab = next;
    var map = { campana: ["tabCampana", "panelCampana"], descuento: ["tabDescuento", "panelDescuento"], archivo: ["tabArchivo", "panelArchivo"] };
    Object.keys(map).forEach(function (key) {
      var tab = document.getElementById(map[key][0]);
      var panel = document.getElementById(map[key][1]);
      var on = key === next;
      tab.setAttribute("aria-selected", on ? "true" : "false");
      tab.tabIndex = on ? 0 : -1;
      panel.hidden = !on;
    });
    if (window.KERN_DEMO_BRANCH && window.KERN_DEMO_BRANCH.syncContext) window.KERN_DEMO_BRANCH.syncContext();
  }

  function renderFindingsStrip() {
    var host = document.getElementById("findingsStrip");
    if (!host) return;
    clearEl(host);
    (PRECALC_FINDINGS[state.lang] || PRECALC_FINDINGS.es).forEach(function (item) {
      var btn = el("button", "finding-card");
      btn.type = "button";
      btn.setAttribute("aria-pressed", state.activeFinding === item.id ? "true" : "false");
      var top = el("div", "finding-top");
      appendChip(top, item.st, item.badge);
      top.appendChild(el("span", "finding-go", state.lang === "en" ? "Inspect →" : "Inspeccionar →"));
      btn.appendChild(top);
      btn.appendChild(el("strong", null, item.title));
      btn.appendChild(el("span", "finding-desc", item.desc));
      btn.addEventListener("click", function () {
        state.activeFinding = item.id;
        renderFindingsStrip();
        if (item.action === "campana") { switchTab("campana"); runCampana(); }
        else if (item.action === "descuento") { switchTab("descuento"); runDescuento(); }
        else if (item.action === "sample-stock") { switchTab("archivo"); if (window.KERN_DEMO_BRANCH) window.KERN_DEMO_BRANCH.inspectFile(true, "stock"); }
        else if (item.action === "sample-sales") { switchTab("archivo"); if (window.KERN_DEMO_BRANCH) window.KERN_DEMO_BRANCH.inspectFile(true, "ventas"); }
      });
      host.appendChild(btn);
    });
  }

  function applyChrome() {
    document.documentElement.lang = state.lang;
    document.title = t("title");
    document.querySelectorAll("[data-i18n]").forEach(function (node) { node.textContent = t(node.getAttribute("data-i18n")); });
    document.querySelectorAll("[data-i18n-html]").forEach(function (node) {
      if (node.getAttribute("data-i18n-html") !== "note") return;
      clearEl(node);
      node.appendChild(document.createTextNode(state.lang === "en"
        ? "This is the free Level-0 diagnostic. If a file is unreadable or a cost is missing, we never invent zero. The two-week paid sprint (1,500–2,500 USD) is separate: "
        : "Esto es el diagnóstico gratis de Nivel 0. Si el archivo no se entiende o falta un dato, no inventamos un cero. El sprint de dos semanas (1.500–2.500 USD) es aparte: "));
      var lnk = el("a", null, state.lang === "en" ? "see what it includes" : "ver qué incluye");
      lnk.href = "/paquetes/diagnostico-arranque";
      node.appendChild(lnk);
      node.appendChild(document.createTextNode("."));
    });
    var doesList = document.getElementById("doesList");
    var doesNotList = document.getElementById("doesNotList");
    if (doesList) {
      clearEl(doesList);
      (DOES_LIST[state.lang] || DOES_LIST.es).forEach(function (txt) { doesList.appendChild(el("li", null, txt)); });
    }
    if (doesNotList) {
      clearEl(doesNotList);
      var en = state.lang === "en";
      doesNotList.appendChild(el("li", null, en ? "Does not replace your ERP/WMS or write to production without signed human approval and rollback." : "No reemplaza tu ERP/WMS ni escribe en producción sin aprobación humana firmada y rollback."));
      doesNotList.appendChild(el("li", null, en ? "Does not guess costs, lead times, or savings, and never guarantees ROI before measuring your data." : "No adivina costos, plazos o ahorros ni garantiza ROI antes de medir tu operación."));
      var li = document.createElement("li");
      li.appendChild(document.createTextNode(en ? "Does not fix distorted bonuses, floor shortcuts, or adoption resistance on its own — that is what the " : "No arregla por sí solo bonos torcidos, atajos en bodega o resistencia en piso: para eso está el "));
      var a = el("a", null, en ? "Kickoff Diagnostic" : "Diagnóstico de Arranque");
      a.href = "/paquetes/diagnostico-arranque";
      li.appendChild(a);
      li.appendChild(document.createTextNode(en ? " addresses." : "."));
      doesNotList.appendChild(li);
    }
    var chatInput = document.getElementById("chatInput");
    if (chatInput) chatInput.placeholder = t("chatPh");
    document.querySelectorAll(".langs a[data-lang]").forEach(function (a) {
      var on = a.getAttribute("data-lang") === state.lang;
      a.classList.toggle("on", on);
      if (on) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    });
    renderFindingsStrip();
    if (window.KERN_DEMO_BRANCH && window.KERN_DEMO_BRANCH.syncContext) window.KERN_DEMO_BRANCH.syncContext();
  }

  function getCampanaParams() {
    var repDia = parseInt(document.getElementById("cRepDia").value, 10);
    var repQty = parseFloat(document.getElementById("cRepQty").value);
    return {
      sku: document.getElementById("cSku").value || "SKU-PROMO",
      stock_inicial: parseFloat(document.getElementById("cStock").value || "0"),
      demanda_base_diaria: parseFloat(document.getElementById("cDem").value || "1"),
      inicio_campana_dia: parseInt(document.getElementById("cInicio").value || "1", 10),
      duracion_campana_dias: parseInt(document.getElementById("cDur").value || "7", 10),
      lift_pct: parseFloat(document.getElementById("cLift").value || "0") / 100.0,
      reposiciones: (repDia > 0 && repQty > 0) ? [{ dia_llegada: repDia, cantidad: repQty }] : [],
      horizonte_dias: parseInt(document.getElementById("cHoriz").value || "60", 10)
    };
  }

  function runCampana() {
    var err = document.getElementById("campErr");
    var campOut = document.getElementById("campOut");
    err.textContent = "";
    var body = getCampanaParams();
    fetch("/api/decide/campana", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok) { err.textContent = (res.j && res.j.detail) || "Error"; return; }
        var d = res.j;
        var en = state.lang === "en";
        state.activeContext = Object.assign({}, d, { trayectoria: undefined, simulador: "campana", params: body });
        var cls = d.es_factible ? "ok" : "bad";
        var big = d.es_factible
          ? (en ? "Feasible on day " + body.inicio_campana_dia : "Factible desde el día " + body.inicio_campana_dia)
          : (d.dias_espera_sugeridos != null
            ? (en ? "Wait " + d.dias_espera_sugeridos + " days (launch day " + d.dia_seguro_sugerido + ")" : "Esperar " + d.dias_espera_sugeridos + " días (lanzar día " + d.dia_seguro_sugerido + ")")
            : (en ? "Stockout on day " + d.dia_quiebre : "Quiebre en día " + d.dia_quiebre));

        var head = el("div");
        var chips = el("div", "chips");
        appendChip(chips, cls, d.veredicto);
        if (d.dia_quiebre) appendChip(chips, "bad", (en ? "Stockout day " : "Quiebre día ") + d.dia_quiebre);
        appendChip(chips, null, (en ? "Expedite: " : "Flete urgente: ") + money(d.costo_flete_urgente));
        appendChip(chips, null, (en ? "Dual shadow price: " : "Precio sombra dual: ") + d.precio_sombra_max + " USD/u");
        head.appendChild(chips);
        head.appendChild(el("div", "stat-big", big));

        var lvl1 = el("div");
        lvl1.appendChild(el("p", "stat-sub", cleanUiText(d.resumen)));

        var lvl2 = el("div");
        var rows = (d.trayectoria || []).filter(function (p) { return p.quiebre || p.reposicion > 0 || p.dia === body.inicio_campana_dia; }).slice(0, 8);
        if (rows.length) {
          lvl2.appendChild(buildTable(
            en ? "Projected daily stock trajectory (critical events)" : "Trayectoria diaria proyectada (hitos críticos)",
            en ? ["Day", "Demand", "Replenishment", "Projected inv."] : ["Día", "Demanda", "Reposición", "Inv. proyectado"],
            rows.map(function (p) { return [p.dia, p.demanda, p.reposicion, p.inventario_proyectado]; }),
            [false, true, true, true]
          ));
        } else {
          lvl2.appendChild(el("p", "stat-sub", en ? "No stockout events in the simulated horizon." : "Sin quiebres en el horizonte simulado."));
        }

        var lvl3 = renderBoundedPaths([
          {
            title: d.es_factible ? (en ? "1. Launch on proposed day" : "1. Lanzar en fecha propuesta") : (en ? "1. Cover with expedited freight" : "1. Cubrir con flete urgente"),
            recommended: !!d.es_factible,
            detail: d.es_factible
              ? (en ? "Stock covers demand without stockouts." : "El stock actual y OC programadas cubren el alza.")
              : (en ? "Unmet " + d.demanda_no_atendida + " u; expedite " + d.unidades_flete_urgente + " u (" + money(d.costo_flete_urgente) + ")." : "Faltante " + d.demanda_no_atendida + " u; puente aéreo " + d.unidades_flete_urgente + " u (" + money(d.costo_flete_urgente) + ").")
          },
          {
            title: en ? "2. Wait for safe launch day" : "2. Esperar al día seguro",
            recommended: !d.es_factible && d.dia_seguro_sugerido != null,
            detail: d.dia_seguro_sugerido != null
              ? (en ? "Shift start to day " + d.dia_seguro_sugerido + " (" + d.dias_espera_sugeridos + "d wait) for zero expedite cost." : "Mover inicio al día " + d.dia_seguro_sugerido + " (esperar " + d.dias_espera_sugeridos + " días) sin costo urgente.")
              : (en ? "No stockout-free window within current horizon." : "No alcanza ventana sin quiebre en el horizonte actual."),
            actionLabel: d.dia_seguro_sugerido != null && !d.es_factible ? t("simBranchBtn") : null,
            onAction: d.dia_seguro_sugerido != null && !d.es_factible ? function () {
              if (window.KERN_DEMO_BRANCH) window.KERN_DEMO_BRANCH.nuevaRama("Día seguro " + d.dia_seguro_sugerido, { kind: "campana", patch: { inicio_campana_dia: d.dia_seguro_sugerido } });
            } : null
          },
          {
            title: en ? "3. Test lower lift or hold" : "3. Probar menor alza o no lanzar",
            recommended: false,
            detail: en ? "Open an isolated branch to test 30% lift without changing base inputs." : "Abre rama aislada para simular +30% alza o diferir campaña sin alterar la base.",
            actionLabel: t("simBranchBtn"),
            onAction: function () {
              if (window.KERN_DEMO_BRANCH) window.KERN_DEMO_BRANCH.nuevaRama("Alza +30% contrafactual", { kind: "campana", patch: { lift_pct: 0.30 } });
            }
          }
        ]);
        renderRouteInspector(campOut, "campana", head, [lvl1, lvl2, lvl3]);
        if (window.KERN_DEMO_BRANCH && window.KERN_DEMO_BRANCH.syncContext) window.KERN_DEMO_BRANCH.syncContext();
      })
      .catch(function (e) { err.textContent = String(e); });
  }

  function getDescuentoParams() {
    var peso = parseFloat(document.getElementById("dPeso").value);
    var dist = parseFloat(document.getElementById("dDist").value);
    return {
      sku: document.getElementById("dSku").value || "SKU-VOLUMEN",
      demanda_anual: parseFloat(document.getElementById("dDemAnual").value || "1"),
      std_semanal: parseFloat(document.getElementById("dStd").value || "0"),
      lead_time_semanas: parseFloat(document.getElementById("dLt").value || "1"),
      costo_unitario: parseFloat(document.getElementById("dCosto").value || "1"),
      lote_actual: parseFloat(document.getElementById("dLoteAct").value || "1"),
      lote_propuesto: parseFloat(document.getElementById("dLoteProp").value || "1"),
      descuento_pct: parseFloat(document.getElementById("dDescPct").value || "0") / 100.0,
      holding_rate_anual: parseFloat(document.getElementById("dHold").value || "25") / 100.0,
      wacc: parseFloat(document.getElementById("dWacc").value || "12") / 100.0,
      peso_kg_unidad: isFinite(peso) && peso > 0 ? peso : null,
      distancia_km: isFinite(dist) && dist > 0 ? dist : null
    };
  }

  function runDescuento() {
    var err = document.getElementById("descErr");
    var descOut = document.getElementById("descOut");
    err.textContent = "";
    var body = getDescuentoParams();
    fetch("/api/decide/descuento-cruzado", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok) { err.textContent = (res.j && res.j.detail) || "Error"; return; }
        var d = res.j;
        var en = state.lang === "en";
        state.activeContext = Object.assign({}, d, { simulador: "descuento_cruzado", params: body });
        var cls = d.conviene ? "ok" : "bad";
        var sign = d.delta_costo_neto > 0 ? "+" : "";
        var head = el("div");
        var chips = el("div", "chips");
        appendChip(chips, cls, d.veredicto);
        appendChip(chips, null, (en ? "Gross price savings: " : "Ahorro bruto: ") + money(d.ahorro_unitario_bruto_anual) + (en ? "/yr" : "/año"));
        appendChip(chips, cls, (en ? "Net system delta: " : "Impacto neto: ") + sign + money(d.delta_costo_neto) + (en ? "/yr" : "/año"));
        head.appendChild(chips);
        head.appendChild(el("div", "stat-big", (d.conviene ? (en ? "Net savings " : "Ahorro neto ") : (en ? "Net extra cost " : "Sobrecosto neto ")) + money(Math.abs(d.delta_costo_neto)) + (en ? "/yr" : "/año")));

        var lvl1 = el("div");
        lvl1.appendChild(el("p", "stat-sub", cleanUiText(d.resumen)));

        var lvl2 = el("div");
        lvl2.appendChild(buildTable(
          en ? "Cross-area impact (current lot vs proposed lot)" : "Impacto cruzado por área (lote actual vs oferta)",
          en ? ["Area", "KPI", "Current", "Proposed", "Delta"] : ["Área", "KPI", "Actual", "Propuesto", "Delta"],
          (d.impacto_por_area || []).map(function (r) { return [r.label, r.kpi, r.actual, r.propuesto, r.delta]; }),
          [false, false, true, true, true]
        ));
        if ((d.areas_no_medidas || []).length) {
          var box = el("div", "box-warn");
          box.appendChild(el("strong", null, en ? "Not measured (never filled with 0):" : "No medido (nunca rellenado con 0):"));
          var ul = el("ul", "box-list");
          d.areas_no_medidas.forEach(function (u) {
            var li = document.createElement("li");
            li.appendChild(el("strong", null, u.label + ": "));
            li.appendChild(document.createTextNode(cleanUiText(u.motivo)));
            ul.appendChild(li);
          });
          box.appendChild(ul);
          lvl2.appendChild(box);
        }

        var midLot = Math.max(Math.round(body.lote_actual), Math.round(body.lote_propuesto / 2));
        var lvl3 = renderBoundedPaths([
          {
            title: en ? "1. Accept offer lot (" + body.lote_propuesto + " u)" : "1. Aceptar lote oferta (" + body.lote_propuesto + " u)",
            recommended: !!d.conviene,
            detail: (en ? "Gross savings " : "Ahorro bruto ") + money(d.ahorro_unitario_bruto_anual) + (en ? " vs net delta " : " vs saldo neto ") + sign + money(d.delta_costo_neto) + "."
          },
          {
            title: en ? "2. Keep current lot (" + body.lote_actual + " u)" : "2. Mantener lote actual (" + body.lote_actual + " u)",
            recommended: !d.conviene,
            detail: (en ? "System cost stays at " : "Costo del sistema en ") + money(d.costo_juez_actual) + (en ? " without extra holding lock-in." : " evitando sobrecosto por capital y bodega.")
          },
          {
            title: en ? "3. Simulate intermediate lot (" + midLot + " u)" : "3. Probar lote intermedio (" + midLot + " u)",
            recommended: false,
            detail: en ? "Test a smaller lot or fill missing weight/distance inside an isolated branch." : "Simula en rama aislada otro tamaño de lote o agrega peso/distancia sin alterar la base.",
            actionLabel: t("simBranchBtn"),
            onAction: function () {
              if (window.KERN_DEMO_BRANCH) window.KERN_DEMO_BRANCH.nuevaRama("Lote " + midLot + " u contrafactual", { kind: "descuento", patch: { lote_propuesto: midLot } });
            }
          }
        ]);
        renderRouteInspector(descOut, "descuento", head, [lvl1, lvl2, lvl3]);
        if (window.KERN_DEMO_BRANCH && window.KERN_DEMO_BRANCH.syncContext) window.KERN_DEMO_BRANCH.syncContext();
      })
      .catch(function (e) { err.textContent = String(e); });
  }

  function wireTabs() {
    var ids = ["tabCampana", "tabDescuento", "tabArchivo"];
    var keys = ["campana", "descuento", "archivo"];
    ids.forEach(function (id, idx) {
      var tab = document.getElementById(id);
      tab.addEventListener("click", function () { switchTab(keys[idx]); });
      tab.addEventListener("keydown", function (e) {
        var nextIdx = null;
        if (e.key === "ArrowRight") nextIdx = (idx + 1) % ids.length;
        else if (e.key === "ArrowLeft") nextIdx = (idx + ids.length - 1) % ids.length;
        else if (e.key === "Home") nextIdx = 0;
        else if (e.key === "End") nextIdx = ids.length - 1;
        if (nextIdx !== null) {
          e.preventDefault();
          switchTab(keys[nextIdx]);
          document.getElementById(ids[nextIdx]).focus();
        }
      });
    });
  }

  window.KERN_DEMO = {
    state: state, t: t, el: el, clearEl: clearEl, appendChip: appendChip, buildTable: buildTable,
    renderBoundedPaths: renderBoundedPaths, renderRouteInspector: renderRouteInspector,
    money: money, cleanUiText: cleanUiText, getCampanaParams: getCampanaParams, getDescuentoParams: getDescuentoParams
  };

  wireTabs();
  document.getElementById("runCampana").addEventListener("click", runCampana);
  document.getElementById("runDescuento").addEventListener("click", runDescuento);
  document.querySelectorAll(".langs a[data-lang]").forEach(function (a) {
    a.addEventListener("click", function (e) {
      e.preventDefault();
      state.lang = a.getAttribute("data-lang") === "en" ? "en" : "es";
      localStorage.setItem(LANG_KEY, state.lang);
      if (history.replaceState) history.replaceState(null, "", (state.lang === "en" ? "/demo/en" : "/demo") + location.search);
      applyChrome();
    });
  });

  applyChrome();
  runCampana();
})();
