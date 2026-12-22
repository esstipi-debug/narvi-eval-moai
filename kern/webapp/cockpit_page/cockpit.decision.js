/* Narvi Decision Cockpit: paso 3 (mesa fija de excepciones, 3 niveles, 3 caminos,
   diff previo a firma y cajón secundario colapsado en rama aislada). */

const INSPECTOR_LEVELS = [
  [1, "1. Panorama"],
  [2, "2. Causas y cruces"],
  [3, "3. Decisión"],
];

function trayEntries(plan) {
  const bySku = new Map(plan.lines.map((line) => [line.sku, line]));
  const ranked = plan.exceptions.map((sku, i) => ({ ...bySku.get(sku), rank: i + 1 }));
  const unplanned = plan.unplanned.map((row) => ({ ...row, status: "sin_senal" }));
  const inBand = plan.lines.filter((line) => line.status === "en_banda");
  if (state.filter === "todas") return [...ranked, ...unplanned];
  if (state.filter === "sin_senal") return unplanned;
  if (state.filter === "en_banda") return inBand;
  return ranked.filter((line) => line.status === state.filter);
}

function select(sku, focusId) {
  const changed = state.selected !== sku;
  state.selected = sku;
  if (changed) {
    syncDraftForSku(sku, true);
    state.inspectorLevel = 1;
  }
  state.error = "";
  render();
  const target = focusId && document.getElementById(focusId);
  if (target) target.focus();
}

function trayItem(entry, index, entries) {
  const [kind, label] = STATUS[entry.status];
  const value = entry.status === "sin_senal" ? "" : isBlank(entry.unit_cost) ? num(entry.restock_qty) + " u." : money(entry.order_value);
  const move = (event) => {
    const step = event.key === "ArrowDown" ? 1 : event.key === "ArrowUp" ? -1 : 0;
    const next = entries[index + step];
    if (!step || !next) return;
    event.preventDefault();
    select(next.sku, "item-" + (index + step));
  };
  return h("li", {}, h("button", { type: "button", class: "item", id: "item-" + index,
    "aria-current": entry.sku === state.selected ? "true" : null, onclick: () => select(entry.sku, "item-" + index), onkeydown: move },
    h("span", { class: "item-rank" }, entry.rank || "·"),
    h("span", { class: "item-name" }, entry.name || entry.sku),
    h("span", { class: "item-value" }, value),
    h("span", { class: "item-meta" }, h("span", { class: "mono" }, entry.sku), chip(kind, label))));
}

function tray(plan) {
  const entries = trayEntries(plan);
  const filters = FILTERS.map(([key, label]) => h("button", { type: "button", class: "filter", id: "filter-" + key,
    "aria-pressed": String(state.filter === key), onclick: () => { state.filter = key; render(); } }, label));
  const basis = plan.ranking.basis === "valor" ? "por valor del pedido" : "por unidades: la planilla no trae costo";
  const shown = entries.slice(0, LIST_LIMIT);
  return h("section", { class: "panel tray", "aria-label": "Excepciones" },
    h("div", { class: "panel-head" }, h("h3", {}, "Excepciones"), h("span", { class: "muted mono" }, basis)),
    h("div", { class: "filters" }, filters),
    entries.length ? h("ul", { class: "tray-list" }, shown.map(trayItem))
      : h("p", { class: "empty" }, state.filter === "todas"
        ? "Ninguna línea quedó bajo su objetivo: no hay nada que pedir." : "Ninguna línea con este filtro."),
    entries.length > shown.length ? h("p", { class: "empty" }, "Se muestran las " + shown.length + " de mayor valor, de "
      + num(entries.length) + ". El plan y el libro gemelo las llevan todas.") : null);
}

function pair(label, value, hot) {
  return [h("dt", {}, label), h("dd", { class: hot ? "hot" : null }, value)];
}

function diff(plan, line) {
  const byDemand = plan.mode === "demand-cover";
  const write = plan.changeset && plan.changeset.writes.find((item) => item.cell === line.cell);
  return h("div", { class: "diff" },
    h("div", { class: "well" }, micro("Planilla hoy"), h("dl", { class: "kv" },
      pair("Celda de pedido " + line.cell, cellText(write ? write.before : null)),
      pair("Stock", num(line.on_hand)),
      pair("En tránsito", isBlank(line.on_order) ? "no informado" : num(line.on_order)),
      pair("Posición", num(line.position)),
      pair(byDemand ? "Demanda por período" : "Punto de reorden", num(byDemand ? line.target / plan.params.cover_periods : line.trigger)))),
    h("div", { class: "well next" }, micro("Propuesta"), h("dl", { class: "kv" },
      pair("Celda de pedido " + line.cell, line.restock_qty > 0 ? num(line.restock_qty) : "sin cambio", true),
      pair("Objetivo", num(line.target)),
      pair("Costo unitario", money(line.unit_cost)),
      pair("Valor del pedido", money(line.order_value)),
      pair("Origen", line.overridden ? "ajuste humano (motor: " + num(line.engine_qty) + ")" : "motor"))));
}

function rule(line) {
  const evidence = line.evidence;
  return h("div", { class: "well rule" }, micro("Regla aplicada"),
    h("p", { class: "soft" }, evidence.formula),
    h("ol", {}, evidence.steps.split(" · ").map((step) => h("li", {}, h("span", {}, step)))),
    h("p", { class: "conclusion" }, evidence.conclusion),
    line.overridden ? h("p", { class: "soft" }, "Motivo del ajuste: " + (line.reason || "sin motivo registrado")) : null);
}

function adjustForm(line) {
  if (state.decision) return null;
  if (state.mode === "snapshot") return h("p", { class: "muted" }, "Sin servidor no se pueden ajustar cantidades.");
  const draft = state.draft.sku === line.sku
    ? state.draft
    : { sku: line.sku, qty: String(line.restock_qty), reason: line.reason || "" };
  const bindDraft = () => {
    if (state.draft !== draft) state.draft = draft;
  };
  const save = () => {
    const qty = Number(draft.qty.replace(",", "."));
    if (draft.qty.trim() === "" || !Number.isFinite(qty) || qty < 0) {
      state.error = "La cantidad tiene que ser un número mayor o igual a 0.";
      return render();
    }
    return adjust(line.sku, { qty, reason: draft.reason.trim() });
  };
  return h("form", { onsubmit: (event) => { event.preventDefault(); save(); } },
    h("div", { class: "adjust" },
      h("div", { class: "field" }, h("label", { for: "adjust-qty" }, "Cantidad a pedir"),
        h("input", { class: "input num", id: "adjust-qty", inputmode: "decimal", autocomplete: "off", value: draft.qty,
          oninput: (event) => { bindDraft(); draft.qty = event.target.value; } })),
      h("div", { class: "field" }, h("label", { for: "adjust-reason" }, "Motivo del ajuste"),
        h("input", { class: "input", id: "adjust-reason", maxlength: "300", autocomplete: "off", value: draft.reason,
          oninput: (event) => { bindDraft(); draft.reason = event.target.value; } })),
      actionButton("adjust", "Guardar ajuste", { type: "submit", id: "adjust-save" })),
    h("div", { class: "adjust-actions" },
      actionButton("adjust", "Excluir línea", { class: "danger sm", id: "adjust-exclude",
        onclick: () => adjust(line.sku, { qty: 0, reason: draft.reason.trim() }) }),
      line.overridden ? actionButton("adjust", "Volver al número del motor", { class: "quiet sm", id: "adjust-restore",
        onclick: () => adjust(line.sku, null) }) : null));
}

function breadcrumbs() {
  return h("nav", { class: "breadcrumbs", "aria-label": "Niveles del inspector" },
    INSPECTOR_LEVELS.map(([lvl, label]) => h("button", {
      type: "button",
      class: "crumb",
      id: "crumb-" + lvl,
      "aria-current": state.inspectorLevel === lvl ? "step" : null,
      onclick: () => setInspectorLevel(lvl),
    }, label)));
}

function isPathActive(line, entry) {
  if (entry.kind === "motor") return !line.overridden;
  if (entry.kind === "diferir") return line.overridden && line.restock_qty === 0;
  if (entry.kind === "acotado" && entry.override) return line.overridden && line.restock_qty === entry.override.qty;
  return false;
}

function boundedPaths(line) {
  const paths = line.paths || [];
  const off = state.mode === "snapshot" || Boolean(state.decision);
  return h("div", { class: "stack" },
    micro("Tres caminos acotados"),
    h("div", { class: "paths" }, paths.map((entry, idx) => {
      const active = isPathActive(line, entry);
      const valText = isBlank(entry.order_value) ? num(entry.qty) + " u." : money(entry.order_value);
      const disabled = entry.kind !== "rama" && (off || (entry.kind === "motor" && !line.overridden));
      return h("div", { class: "well path-card" + (entry.recommended ? " recommended" : "") + (active ? " active" : "") },
        h("div", { class: "opt-head" },
          h("strong", {}, entry.label),
          h("span", { class: "cells" },
            entry.recommended ? chip("ok", "recomendado") : null,
            active ? chip("accent", "activo") : null,
            chip("", valText))),
        h("p", { class: "soft" }, entry.summary),
        h("p", { class: "muted" }, entry.tradeoff),
        h("div", { class: "path-actions" },
          actionButton("adjust", active ? "Camino activo" : "Elegir camino", {
            class: entry.recommended ? "primary sm" : "sm",
            id: "path-" + idx,
            disabled: disabled || active,
            onclick: () => choosePath(line.sku, entry),
          })));
    })),
    h("details", { id: "custom-adjust" },
      h("summary", {}, "Ajuste manual acotado y motivo"),
      h("div", { class: "panel-body" }, adjustForm(line))));
}

function inspectorBody(plan, line) {
  if (state.inspectorLevel === 2) {
    const preflight = state.intake && state.intake.preflight;
    return h("div", { class: "panel-body stack" },
      rule(line),
      h("dl", { class: "kv" },
        pair("Fuente del objetivo", line.source === "kern_optimized" ? "política optimizada de Kern" : "planilla del cliente"),
        pair("En tránsito neteado", isBlank(line.on_order) ? "no informado" : num(line.on_order)),
        pair("Celda en planilla", line.cell)),
      preflight ? message(preflight.veredicto === "error_medido" ? "alert" : "note",
        "Cruce Pre-Flight: " + (preflight.veredicto === "sin_hallazgos" ? "sin hallazgos imposibles." : preflight.politica)) : null,
      h("div", { class: "path-actions" },
        h("button", { type: "button", class: "btn sm", onclick: () => setInspectorLevel(1) }, "Volver a Panorama"),
        h("button", { type: "button", class: "btn primary sm", onclick: () => setInspectorLevel(3) }, "Ir a 3. Decisión")));
  }
  if (state.inspectorLevel === 3) {
    return h("div", { class: "panel-body stack" },
      boundedPaths(line),
      h("div", { class: "path-actions" },
        h("button", { type: "button", class: "btn quiet sm", onclick: () => setInspectorLevel(2) }, "Ver causas y cruces")));
  }
  return h("div", { class: "panel-body stack" },
    diff(plan, line),
    h("div", { class: "path-actions" },
      h("button", { type: "button", class: "btn sm", id: "to-level-2", onclick: () => setInspectorLevel(2) }, "2. Causas y cruces"),
      h("button", { type: "button", class: "btn primary sm", id: "to-level-3", onclick: () => setInspectorLevel(3) }, "3. Decidir (3 caminos)")));
}

function lineDetail(plan) {
  const line = plan.lines.find((item) => item.sku === state.selected);
  if (!line) {
    const row = plan.unplanned.find((item) => item.sku === state.selected);
    if (!row) return panel("Sin selección", null, h("p", { class: "empty" }, "Elegí una línea de la bandeja."));
    return h("section", { class: "panel" },
      h("div", { class: "line-head" }, h("div", {}, h("h3", {}, row.name || row.sku),
        h("div", { class: "note-line" }, h("span", { class: "mono" }, row.sku), "fila " + row.row, chip("note", "sin señal")))),
      h("div", { class: "panel-body" }, message("note", "Kern no planifica esta fila: " + row.why
        + ". Completá la celda en tu planilla y volvé a cargarla.")));
  }
  const [kind, label] = STATUS[line.status];
  return h("section", { class: "panel", "aria-label": "Inspector de línea" },
    h("div", { class: "line-head" },
      h("div", {}, h("h3", {}, line.name || line.sku), h("div", { class: "note-line" },
        h("span", { class: "mono" }, line.sku), "fila " + line.row, chip(kind, label),
        chip("accent", "T2"),
        line.overridden ? chip("note", "ajuste humano") : null)),
      h("div", { class: "line-value" }, micro("Valor del pedido"),
        h("div", { class: "num" }, isBlank(line.unit_cost) ? num(line.restock_qty) + " u." : money(line.order_value)))),
    breadcrumbs(),
    inspectorBody(plan, line));
}

function preSignDiff(plan) {
  const comp = plan.comparative_diff;
  if (!comp || !comp.rows || !comp.rows.length) return null;
  const ttl = plan.approval_ttl_seconds || 120;
  const totals = comp.totals || {};
  const rows = comp.rows.slice(0, LIST_LIMIT).map((item) => [
    h("span", { class: "mono" }, item.sku),
    h("span", { class: "mono" }, item.cell),
    cellText(item.before),
    num(item.engine_qty),
    h("span", { class: "strong" }, num(item.proposed_qty)),
    item.delta_qty === 0 ? "0" : (item.delta_qty > 0 ? "+" : "") + num(item.delta_qty),
    isBlank(item.proposed_value) ? "sin costo" : money(item.proposed_value),
  ]);
  rows.push([
    h("span", { class: "strong" }, "Total plan"),
    num(totals.n_writes) + " esc.",
    "—",
    num(totals.engine_units),
    h("span", { class: "strong" }, num(totals.proposed_units)),
    totals.delta_units === 0 ? "0" : (totals.delta_units > 0 ? "+" : "") + num(totals.delta_units),
    isBlank(totals.proposed_value) ? "parcial/sin costo" : money(totals.proposed_value),
  ]);
  return h("div", { class: "presign", id: "pre-sign-diff" },
    h("div", { class: "presign-head" },
      h("div", {}, h("h3", { id: "presign-title" }, "Comparativo previo a firma (base vs motor vs propuesta)"),
        h("p", { class: "muted" }, "Valores en moneda de la planilla. Compuerta de acción: firma válida por " + num(ttl) + " s.")),
      chip("accent", "TTL " + num(ttl) + " s · " + num(totals.n_guards) + " guardas")),
    table(
      [["SKU"], ["Celda"], ["Hoy", true], ["Motor", true], ["A firmar", true], ["Delta u.", true], ["Valor a firmar", true]],
      rows,
      "diff-table",
      { caption: "Comparativo previo a firma antes de aprobar el plan", labelledBy: "presign-title", rowHeaderCol: 0 },
    ));
}

function changesTable(changeset) {
  const rows = [
    ...changeset.writes.map((item) => [h("span", { class: "mono strong" }, item.cell), cellText(item.before), cellText(item.after), chip("accent", "escribe")]),
    ...changeset.guards.map((item) => [h("span", { class: "mono strong" }, item.cell), cellText(item.value), cellText(item.value), chip("", "guarda")]),
  ];
  return h("details", { id: "changes" },
    h("summary", {}, "Ver el cambio celda por celda: " + num(changeset.writes.length) + " escrituras y "
      + num(changeset.guards.length) + " celdas guarda (si alguna cambia antes de aplicar, se rechaza)"),
    table([["Celda"], ["Antes", true], ["Después", true], ["Tipo"]], rows.slice(0, LIST_LIMIT), null,
      { caption: "Detalle celda por celda del changeset", rowHeaderCol: 0 }),
    rows.length > LIST_LIMIT ? h("p", { class: "empty" }, "Se muestran las primeras " + LIST_LIMIT + " de "
      + num(rows.length) + " celdas. La hoja Narvi_Propuesta del libro gemelo las trae todas.") : null);
}

function signature(decision) {
  const item = (label, value) => h("div", {}, h("dt", { class: "micro" }, label), h("dd", {}, value));
  return h("dl", { class: "sig" },
    item("Clave del cambio", decision.key),
    item("Huella SHA-256", shortHash(decision.content_hash)),
    item("Firma HMAC", decision.signed ? decision.signature + "… (primeros 16)" : "sin sello válido: modo de prueba"),
    item("Aprobó", decision.approved_by),
    item("La firma vence", when(decision.expires_at)));
}

function undoBlock(decision) {
  return h("div", {},
    h("div", { class: "undo" },
      h("div", { class: "undo-row" },
        h("div", {}, h("strong", {}, "Plan aplicado en la copia de trabajo. "),
          decision.writes + " celdas escritas, con respaldo. Deshacer sigue disponible mientras dure la sesión."),
        actionButton("undo", "Deshacer plan aplicado", { class: "danger", id: "undo", onclick: undo })),
      state.undoHot ? h("div", { class: "undo-track", "aria-hidden": "true" }, h("div", { class: "undo-fill" })) : null),
    state.mode === "snapshot" ? h("div", { class: "panel-body" }, message("note",
      "Repetición de una corrida real del " + when(snapshot.meta.generated_at) + ": en este modo nada se escribe.")) : null,
    signature(decision));
}

function signingNote() {
  const signing = state.signing;
  if (state.decision || state.mode === "snapshot" || !signing) return null;
  if (signing.configured) return null;
  if (signing.unsigned_allowed) return message("note", "Modo de prueba: el servidor no tiene clave de firma, así que la aprobación no lleva un sello válido.");
  return message("alert", "El servidor no tiene clave de firma y va a rechazar la aprobación. Arrancá el cockpit con ",
    h("code", {}, "python scripts/run_cockpit.py"), " o definí ", h("code", {}, "LINCHPIN_APPROVAL_SECRET"), ".");
}

function planPanel(plan) {
  const totals = plan.totals;
  const escalation = plan.escalation;
  const stale = isPlanStale();
  const inBranch = Boolean(state.branch);
  const threshold = isBlank(totals.value) ? chip("note", "sin costo: valor desconocido")
    : escalation.escalated ? chip("alert", "sobre el umbral de " + money(escalation.threshold))
      : totals.lines_without_cost ? chip("note", "valor parcial: " + totals.lines_without_cost + " línea(s) sin costo")
        : chip("ok", "bajo el umbral de " + money(escalation.threshold));
  const signer = h("div", { class: "field" }, h("label", { for: "signer" }, "Quién aprueba"),
    h("input", { class: "input", id: "signer", maxlength: "80", autocomplete: "off", value: state.signer,
      disabled: Boolean(state.decision), oninput: (event) => { state.signer = event.target.value; } }));
  return h("section", { class: "panel", "aria-label": "Plan" },
    h("div", { class: "planbar" },
      h("div", { class: "planbar-sum" },
        h("span", {}, h("b", {}, num(totals.n_restock)), " líneas a pedir"),
        h("span", {}, h("b", {}, num(totals.units)), " unidades"),
        h("span", {}, h("b", {}, money(totals.value))), threshold),
      h("div", { class: "planbar-act" }, signer,
        actionButton("approve", "Aprobar plan (T2)", { class: "primary", id: "approve",
          disabled: !plan.approvable || Boolean(state.decision) || stale || inBranch, onclick: approve }))),
    stale || inBranch || plan.blocked_reason || state.undone || signingNote() ? h("div", { class: "panel-body stack" },
      inBranch ? message("note", "Tenés una rama aislada abierta: volvé a la sesión base desde el cajón para habilitar la firma.") : null,
      stale ? message("alert", "Cambiaste los parámetros en el paso 2 sin recalcular: recalculá el plan antes de aprobar.",
        h("div", { class: "cells" }, actionButton("solve", "Recalcular con los nuevos parámetros",
          { class: "primary sm", id: "recalc-stale", onclick: solve }))) : null,
      plan.blocked_reason ? message("note", plan.blocked_reason) : null,
      state.undone ? message("ok", "Plan deshecho: la copia de trabajo volvió a como estaba.") : null,
      signingNote()) : null,
    state.decision ? undoBlock(state.decision) : null,
    preSignDiff(plan),
    plan.changeset ? changesTable(plan.changeset) : null);
}

function intentBar() {
  return h("section", { class: "panel", "aria-label": "Decisión" },
    h("fieldset", { class: "intent-fieldset" },
      h("legend", { class: "micro" }, "¿Qué decisión querés evaluar sobre esta planilla?"),
      h("div", { class: "intent-grid" },
        state.intents.map((item) => h("button", {
          type: "button",
          class: "btn sm intent-btn",
          id: "intent-" + item.id,
          disabled: Boolean(state.busy),
          "aria-pressed": String(item.id === state.intent),
          onclick: () => chooseIntent(item.id),
        }, item.pregunta)))));
}

function insumoValue(item) {
  if (isBlank(item.valor)) return "falta";
  const unit = INPUT_UNIT[item.campo];
  if (unit === "money") return money(item.valor);
  return num(item.valor) + (unit === "days" ? " días" : "");
}

function cardInput(item) {
  const id = "card-" + item.campo;
  const current = state.cardInputs[item.campo];
  return h("div", { class: "field" }, h("label", { for: id }, item.etiqueta),
    h("input", { class: "input num", id, type: "number", min: "0", step: "any", disabled: state.mode === "snapshot",
      value: isBlank(current) ? "" : current, oninput: (event) => {
        const value = event.target.value === "" ? "" : Number(event.target.value);
        state.cardInputs = { ...state.cardInputs, [item.campo]: Number.isFinite(value) ? value : "" };
      } }),
    h("small", {}, item.nota));
}

function optionView(option) {
  const action = String(option.action || "");
  return h("div", { class: "well opt" + (option.recommended ? " recommended" : "") },
    h("div", { class: "opt-head" }, h("strong", {}, option.label), h("span", { class: "cells" },
      option.recommended ? chip("ok", "recomendada") : null,
      action.startsWith("operator:") ? chip("accent", "tu jugada") : null,
      action.startsWith("status_quo:") ? chip("", "no hacer nada") : null)),
    h("p", { class: "soft" }, option.summary),
    option.tradeoffs ? h("p", { class: "muted" }, String(option.tradeoffs)) : null);
}

function decisionCard(card) {
  const [kind, label] = CARD_LEVEL[card.veredicto.nivel] || ["", card.veredicto.nivel];
  const assumptions = Object.entries(card.supuestos || {});
  return h("div", { class: "stack" },
    h("div", { class: "opt-head" }, h("h3", {}, card.titulo), chip(kind, label)),
    h("p", { class: "lead" }, card.veredicto.frase),
    table([["Control"], ["Valor", true], ["Qué mira"]], card.guardrails.map((item) => [
      h("span", { class: "strong" }, item.etiqueta), item.valor, item.explicacion])),
    h("div", { class: "opts" }, card.opciones.map(optionView)),
    h("p", { class: "soft" }, card.por_que),
    card.cita ? micro(card.cita) : null,
    assumptions.length ? h("details", {}, h("summary", {}, "Supuestos de la tarjeta"), h("div", { class: "panel-body" },
      h("dl", { class: "kv" }, assumptions.map(([key, value]) => [h("dt", {}, key), h("dd", {}, cellText(value))])))) : null);
}

function cardPanel(block) {
  const card = block.tarjeta;
  const [kind, label] = card ? CARD_LEVEL[card.veredicto.nivel] || ["", card.veredicto.nivel]
    : ["note", block.bloqueos.length ? "no se arma" : "faltan " + block.a_tipear.length + " dato(s)"];
  const editable = block.insumos.filter((item) => item.origen === "persona");
  return panel("Tarjeta de compra", chip(kind, label), h("div", { class: "panel-body stack" },
    block.bloqueos.map((text) => message("alert", text)),
    table([["Dato"], ["Valor", true], ["Origen"], ["De dónde sale"]], block.insumos.map((item) => [
      h("span", { class: "strong" }, item.etiqueta), insumoValue(item), chip(...(DATUM_CHIP[item.chip] || ["", item.chip])),
      item.nota])),
    block.bloqueos.length ? null : h("form", { class: "stack", onsubmit: (event) => { event.preventDefault(); computeCard(); } },
      h("div", { class: "fields" }, editable.map(cardInput)),
      state.mode === "snapshot" ? h("p", { class: "muted" }, "Sin servidor no se calcula la tarjeta.") : null,
      h("div", {}, actionButton("card", "Calcular tarjeta", { type: "submit", class: "primary", id: "card-compute",
        disabled: state.mode === "snapshot" }))),
    card ? decisionCard(card) : null));
}

function linkPanel(block) {
  const off = state.mode === "snapshot";
  return panel(block.calculadora || "Calculadora", chip("", "sin prellenado"), h("div", { class: "panel-body" },
    message("", "Esta decisión se calcula en ", off ? h("code", {}, "/decisiones")
      : h("a", { href: block.enlace, id: "to-calculator" }, "/decisiones"),
    ", pestaña «" + block.calculadora + "». Ahí se tipean los datos: esta planilla todavía no los prellena.",
    off ? " Sin servidor, esa página no está." : "")));
}

function vistaBlocks(plan) {
  const bandeja = h("div", { class: "cols decision" }, tray(plan), h("div", { class: "stack" }, lineDetail(plan), planPanel(plan)));
  if (!state.vista) {
    return h("div", { class: "stack" }, state.vistaError
      ? message("note", "La vista por decisión no cargó: " + state.vistaError + " Se muestra la bandeja.") : null, bandeja);
  }
  const views = { preflight: (block) => preflightNotice(block.informe), tarjeta_compra: cardPanel,
    bandeja_t2: () => bandeja, enlace: linkPanel };
  return h("div", { class: "stack" }, state.vista.bloques.map((block) => (views[block.tipo] || (() => null))(block)));
}

function viewDecision() {
  const plan = state.plan;
  const totals = plan.totals;
  const left = [totals.n_unplanned && totals.n_unplanned + " sin señal", totals.n_skipped_rows && totals.n_skipped_rows + " con stock no numérico",
    totals.n_total_rows && totals.n_total_rows + " fila TOTAL descartada"].filter(Boolean);
  return h("div", {},
    head("Bandeja de decisiones",
      totals.n_restock + " de " + totals.n_lines + " líneas planificadas quedaron bajo su objetivo. Los valores van en la moneda de la planilla."
      + (left.length ? " Fuera del plan: " + left.join(", ") + "." : ""),
      h("button", { type: "button", class: "btn quiet", id: "back-mirror", onclick: () => goTo(2) }, "Volver al espejo"),
      h("button", { type: "button", class: "btn", id: "to-twin", onclick: () => goTo(4) }, "Ver libro gemelo")),
    errorBox(),
    h("div", { class: "stack" }, intentBar(), vistaBlocks(plan)));
}

// ---- cajón secundario colapsado (panel 3) ----------------------------------------------

function branchSection() {
  if (!state.plan) {
    return h("div", { class: "well branch-box" },
      micro("Simulación en rama aislada"),
      h("p", { class: "soft" }, "Calculá un plan primero para abrir una rama contrafactual sin tocar la sesión base."));
  }
  if (state.mode === "snapshot") {
    return h("div", { class: "well branch-box" },
      micro("Simulación en rama aislada"),
      h("p", { class: "muted" }, "Sin servidor no se simula una rama nueva: abrí el cockpit con ", h("code", {}, "python scripts/run_cockpit.py"), "."));
  }
  if (!state.branch) {
    return h("div", { class: "well branch-box" },
      micro("Simulación en rama aislada"),
      h("p", { class: "soft" }, "Probá parámetros alternativos sobre la planilla original sin sobrescribir el plan base."),
      h("div", { class: "path-actions" },
        h("button", { type: "button", class: "btn primary sm", id: "branch-new", onclick: startBranch }, "Nueva rama")));
  }
  const byDemand = state.plan.mode === "demand-cover";
  const key = byDemand ? "cover_periods" : "order_up_to_factor";
  const label = byDemand ? "Períodos de cobertura (rama)" : "Factor hasta objetivo (rama)";
  const bPlan = state.branch.plan;
  return h("div", { class: "well branch-box" },
    h("div", { class: "opt-head" }, micro("Rama aislada · solo lectura"), chip("note", "sin firma")),
    h("form", { class: "stack", onsubmit: (event) => { event.preventDefault(); runBranchSimulation(); } },
      h("div", { class: "field" }, h("label", { for: "branch-param" }, label),
        h("input", { class: "input num", id: "branch-param", type: "number", min: "0.1", step: "any",
          value: state.branch.params[key], oninput: (event) => {
            const v = Number(event.target.value);
            if (Number.isFinite(v) && v > 0) state.branch.params[key] = v;
          } })),
      h("div", { class: "path-actions" },
        actionButton("simulate", "Simular en rama", { type: "submit", class: "primary sm", id: "branch-run" }),
        h("button", { type: "button", class: "btn quiet sm", id: "branch-exit", onclick: exitBranch }, "Volver a base"))),
    bPlan ? h("dl", { class: "kv" },
      pair("Unidades (base -> rama)", num(state.plan.totals.units) + " -> " + num(bPlan.totals.units), true),
      pair("Valor (base -> rama)", money(state.plan.totals.value) + " -> " + money(bPlan.totals.value)),
      pair("Líneas a pedir", num(state.plan.totals.n_restock) + " -> " + num(bPlan.totals.n_restock))) : null);
}

function drawerLookupSection() {
  if (!state.plan) return null;
  const off = state.mode === "snapshot";
  const miss = state.intentMiss;
  return h("div", { class: "well branch-box" },
    micro("Consulta al catálogo de vistas"),
    h("form", { class: "stack", onsubmit: (event) => { event.preventDefault(); readIntent(); } },
      h("div", { class: "field" },
        h("label", { for: "apoyo-intent-text" }, "Buscar vista por palabras clave"),
        h("input", { class: "input", id: "apoyo-intent-text", maxlength: "300", autocomplete: "off", disabled: off,
          value: state.intentText, placeholder: off ? "sin servidor no busca frases" : "ej: aprobar compra o faltante",
          oninput: (event) => { state.intentText = event.target.value; } })),
      actionButton("vista", "Buscar vista", { type: "submit", class: "sm", id: "apoyo-intent-read", disabled: off })),
    miss ? message("note", miss.motivo,
      miss.candidatas.length ? h("div", { class: "cells" }, miss.candidatas.map((item, i) => h("button", { type: "button",
        class: "btn sm", id: "candidate-" + i, onclick: () => chooseIntent(item.id) }, item.pregunta))) : null) : null);
}

function renderApoyo() {
  const toggle = $("#apoyo-toggle");
  const drawer = $("#apoyo-drawer");
  if (!toggle || !drawer) return;
  if (!apoyoWired) {
    apoyoWired = true;
    toggle.addEventListener("click", openApoyo);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && state.apoyoOpen) {
        event.preventDefault();
        closeApoyo(false);
      }
    });
  }
  if (!state.apoyoOpen) return;
  drawer.replaceChildren(
    h("div", { class: "panel-head" },
      h("h2", { id: "apoyo-title", tabindex: "-1" }, "Consulta y simulación"),
      h("button", { type: "button", id: "apoyo-close", class: "btn quiet sm", onclick: () => closeApoyo(false) }, "Cerrar")),
    h("div", { class: "apoyo-body" }, branchSection(), drawerLookupSection()));
}

boot();
