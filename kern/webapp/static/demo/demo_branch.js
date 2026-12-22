(function () {
  "use strict";

  var D = window.KERN_DEMO;
  if (!D) return;
  var state = D.state;
  var el = D.el;
  var clearEl = D.clearEl;

  var root = document.getElementById("demo-root");
  var drawer = document.getElementById("apoyoDrawer");
  var toggleBtn = document.getElementById("apoyoToggle");
  var closeBtn = document.getElementById("btnCerrarApoyo");
  var btnNuevaRama = document.getElementById("btnNuevaRama");
  var btnVolverBase = document.getElementById("btnVolverBase");
  var ramaEstado = document.getElementById("ramaEstado");
  var ramaFoco = document.getElementById("ramaFoco");
  var branchLab = document.getElementById("branchLab");
  var chatLog = document.getElementById("chatLog");
  var quickRow = document.getElementById("quickRow");
  var chatCtx = document.getElementById("chatCtx");
  var chatCounter = document.getElementById("chatCounter");
  var chatInput = document.getElementById("chatInput");
  var chatSend = document.getElementById("chatSend");

  var maxTurns = 6;
  var turnsRemaining = 6;
  var branchSeq = 0;
  var inBranch = false;
  var branchFocusLabel = "";
  var branchContext = null;
  var baseSnapshot = null;

  var QUICK_PROMPTS = {
    es: {
      campana: ["¿Y si esperamos los días sugeridos?", "¿Qué pasa si el alza es 30% en vez de 60%?", "¿Conviene pagar el flete urgente?"],
      descuento: ["¿Qué pasa si compro la mitad (400 u)?", "¿Por qué Compras gana y Finanzas pierde?", "¿Qué faltó medir en este cálculo?"],
      archivo: ["¿Qué SKUs reviso primero?", "¿Vale la pena pagar con mis números?", "¿Qué no puede medir este archivo?"]
    },
    en: {
      campana: ["What if we delay to the safe day?", "What if the promo lift is 30% instead of 60%?", "Is expedited freight worth it?"],
      descuento: ["What if we buy half (400 u)?", "Why does Purchasing win while Finance loses?", "What stayed unmeasured here?"],
      archivo: ["Which SKUs should I inspect first?", "Is paying justified by these numbers?", "What can't this file measure?"]
    }
  };

  function contextLabel() {
    if (state.activeTab === "campana") return state.lang === "en" ? "Campaign" : "Campaña";
    if (state.activeTab === "descuento") return state.lang === "en" ? "Discount" : "Descuento";
    return state.lang === "en" ? "Uploaded file" : "Archivo Nivel 0";
  }

  function cloneJson(obj) {
    try { return JSON.parse(JSON.stringify(obj || {})); } catch (_e) { return {}; }
  }

  function appendChat(role, text, tag) {
    var msg = el("div", "msg " + (role === "user" ? "msg-user" : "msg-bot"), D.cleanUiText(text));
    if (tag) msg.appendChild(el("span", "msg-tag", tag));
    chatLog.appendChild(msg);
    chatLog.scrollTop = chatLog.scrollHeight;
  }

  function runCounterfactualProbe(probe) {
    if (!probe || !probe.kind) return;
    var endpoint = probe.kind === "campana" ? "/api/decide/campana" : "/api/decide/descuento-cruzado";
    var baseParams = probe.kind === "campana" ? D.getCampanaParams() : D.getDescuentoParams();
    var payload = Object.assign({}, baseParams, probe.patch || {});
    appendChat("user", (state.lang === "en" ? "Counterfactual run: " : "Simulación en rama: ") + JSON.stringify(probe.patch || {}));
    fetch(endpoint, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok) { appendChat("bot", (res.j && res.j.detail) || "Error"); return; }
        var d = res.j;
        branchContext = Object.assign({}, d, { trayectoria: undefined, simulador: probe.kind === "campana" ? "campana" : "descuento_cruzado", params: payload });
        appendChat("bot", D.cleanUiText(d.resumen || d.veredicto), (state.lang === "en" ? "Branch #" : "Rama #") + branchSeq + " · " + (d.veredicto || "OK"));
      })
      .catch(function (e) { appendChat("bot", String(e)); });
  }

  function paintBranchLab() {
    clearEl(branchLab);
    if (!inBranch) return;
    var row = el("div", "quick-row");
    if (state.activeTab === "campana") {
      var b30 = el("button", "quick-btn", state.lang === "en" ? "Test +30% lift (branch)" : "Probar alza +30% (en rama)");
      b30.type = "button";
      b30.addEventListener("click", function () { runCounterfactualProbe({ kind: "campana", patch: { lift_pct: 0.30 } }); });
      row.appendChild(b30);
      var safeDay = state.activeContext && state.activeContext.dia_seguro_sugerido;
      if (safeDay != null) {
        var bSafe = el("button", "quick-btn", (state.lang === "en" ? "Test safe day " : "Probar día seguro ") + safeDay);
        bSafe.type = "button";
        bSafe.addEventListener("click", function () { runCounterfactualProbe({ kind: "campana", patch: { inicio_campana_dia: safeDay } }); });
        row.appendChild(bSafe);
      }
    } else if (state.activeTab === "descuento") {
      var half = Math.max(Math.round(D.getDescuentoParams().lote_actual), Math.round(D.getDescuentoParams().lote_propuesto / 2));
      var bHalf = el("button", "quick-btn", (state.lang === "en" ? "Test half lot (" : "Probar lote ") + half + " u");
      bHalf.type = "button";
      bHalf.addEventListener("click", function () { runCounterfactualProbe({ kind: "descuento", patch: { lote_propuesto: half } }); });
      row.appendChild(bHalf);
      var bFreight = el("button", "quick-btn", state.lang === "en" ? "Add 2 kg / 500 km freight" : "Sumar flete 2 kg / 500 km");
      bFreight.type = "button";
      bFreight.addEventListener("click", function () { runCounterfactualProbe({ kind: "descuento", patch: { peso_kg_unidad: 2.0, distancia_km: 500 } }); });
      row.appendChild(bFreight);
    }
    if (row.childNodes.length) branchLab.appendChild(row);
  }

  function paintQuickPrompts() {
    var list = (QUICK_PROMPTS[state.lang] || QUICK_PROMPTS.es)[state.activeTab] || [];
    clearEl(quickRow);
    list.forEach(function (q) {
      var b = el("button", "quick-btn", q);
      b.type = "button";
      b.addEventListener("click", function () { sendChat(q); });
      quickRow.appendChild(b);
    });
  }

  function syncBranchBar() {
    var lbl = contextLabel();
    chatCtx.textContent = (state.lang === "en" ? "Active context: " : "Contexto activo: ") + lbl;
    if (inBranch) {
      ramaEstado.textContent = D.t("branchIsolated") + " #" + branchSeq;
      ramaEstado.dataset.aislada = "1";
      ramaFoco.textContent = (state.lang === "en" ? "Focus: " : "Foco: ") + (branchFocusLabel || lbl);
      btnVolverBase.hidden = false;
    } else {
      ramaEstado.textContent = D.t("branchBase");
      ramaEstado.dataset.aislada = "0";
      ramaFoco.textContent = chatCtx.textContent;
      btnVolverBase.hidden = true;
    }
    paintBranchLab();
    paintQuickPrompts();
  }

  function openApoyo() {
    drawer.hidden = false;
    root.dataset.apoyo = "abierto";
    toggleBtn.setAttribute("aria-expanded", "true");
    syncBranchBar();
    (chatInput.disabled ? closeBtn : chatInput).focus();
    toggleBtn.hidden = true;
  }

  function closeApoyo() {
    if (root.dataset.apoyo !== "abierto") return;
    toggleBtn.hidden = false;
    root.dataset.apoyo = "cerrado";
    toggleBtn.setAttribute("aria-expanded", "false");
    toggleBtn.focus();
    drawer.hidden = true;
  }

  function nuevaRama(focusLabel, initialProbe) {
    if (root.dataset.apoyo !== "abierto") openApoyo();
    if (!inBranch) {
      baseSnapshot = { logNodes: Array.prototype.slice.call(chatLog.childNodes), activeContext: cloneJson(state.activeContext) };
    }
    branchSeq += 1;
    inBranch = true;
    branchFocusLabel = focusLabel || contextLabel();
    branchContext = cloneJson(state.activeContext);
    clearEl(chatLog);
    appendChat(
      "bot",
      state.lang === "en"
        ? "Isolated branch #" + branchSeq + " (" + branchFocusLabel + "): simulations here do not alter the base scenario."
        : "Rama aislada #" + branchSeq + " (" + branchFocusLabel + "): las simulaciones aquí no alteran el escenario base."
    );
    syncBranchBar();
    if (initialProbe) runCounterfactualProbe(initialProbe);
  }

  function volverBase() {
    if (!inBranch || !baseSnapshot) return false;
    clearEl(chatLog);
    baseSnapshot.logNodes.forEach(function (n) { chatLog.appendChild(n); });
    state.activeContext = baseSnapshot.activeContext;
    baseSnapshot = null;
    inBranch = false;
    branchContext = null;
    branchFocusLabel = "";
    syncBranchBar();
    chatLog.scrollTop = chatLog.scrollHeight;
    return true;
  }

  function resetTurns() {
    turnsRemaining = maxTurns;
    chatCounter.textContent = String(turnsRemaining) + "/" + String(maxTurns);
    chatInput.disabled = false;
    chatInput.placeholder = D.t("chatPh");
    chatSend.disabled = false;
  }

  function sendChat(msgText) {
    if (turnsRemaining <= 0) return;
    var text = (msgText != null ? msgText : chatInput.value || "").trim();
    if (!text) return;
    if (root.dataset.apoyo !== "abierto") openApoyo();
    chatInput.value = "";
    appendChat("user", text);
    chatSend.disabled = true;
    var ctxPayload = inBranch && branchContext ? branchContext : state.activeContext;
    fetch("/api/demo/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: state.sessionId, message: text, context: ctxPayload, lang: state.lang })
    })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok) { appendChat("bot", (res.j && res.j.detail) || "Error"); return; }
        var d = res.j;
        state.sessionId = d.session_id || state.sessionId;
        maxTurns = d.max_turns || maxTurns;
        turnsRemaining = d.turns_remaining != null ? d.turns_remaining : turnsRemaining;
        chatCounter.textContent = String(turnsRemaining) + "/" + String(maxTurns);
        if (turnsRemaining <= 0) {
          chatInput.disabled = true;
          chatInput.placeholder = state.lang === "en" ? "Demo query limit reached" : "Límite de consultas de la demo alcanzado";
        }
        var toolsUsed = (d.tool_runs || []).map(function (tr) { return tr.tool; }).join(", ");
        var meta = d.mode === "claude"
          ? ((d.model || "claude") + " · effort:" + (d.effort || "low") + (toolsUsed ? " · Kern: " + toolsUsed : ""))
          : d.mode;
        appendChat("bot", d.reply, meta);
      })
      .catch(function (e) { appendChat("bot", String(e)); })
      .finally(function () { if (turnsRemaining > 0) chatSend.disabled = false; });
  }

  function renderReadyFile(d) {
    var mappingBox = document.getElementById("mappingBox");
    var fileOut = document.getElementById("fileOut");
    mappingBox.classList.add("hidden");
    clearEl(mappingBox);
    state.sessionId = d.session_id;
    state.activeContext = { profile: d.profile, filename: d.filename, integrity: d.integrity, analysis: d.analysis, cutoff: d.cutoff };
    resetTurns();
    var integ = d.integrity || {};
    var an = d.analysis || {};
    var cut = d.cutoff || {};
    var en = state.lang === "en";

    var head = el("div");
    var chips = el("div", "chips");
    D.appendChip(chips, "ok", (en ? "Profile: " : "Perfil: ") + d.profile);
    D.appendChip(chips, null, integ.n_rows + (en ? " rows" : " filas"));
    if (integ.negative_stock_rows != null) D.appendChip(chips, integ.negative_stock_rows > 0 ? "bad" : "ok", (en ? "Neg. stock: " : "Stock neg.: ") + integ.negative_stock_rows);
    if (integ.duplicate_skus != null) D.appendChip(chips, integ.duplicate_skus > 0 ? "warn" : "ok", "SKUs dup.: " + integ.duplicate_skus);
    head.appendChild(chips);
    if (an.headline && an.headline.eo_value != null) {
      head.appendChild(el("div", "stat-big", D.money(an.headline.eo_value) + (en ? " tied up" : " inmovilizados")));
    }

    var lvl1 = el("div");
    (an.findings || []).forEach(function (f) { lvl1.appendChild(el("p", "stat-sub", "— " + D.cleanUiText(f))); });
    if (cut.message) {
      var cutBox = el("div", "box-ok");
      cutBox.appendChild(el("strong", null, en ? "Cutoff rule (1%): " : "Regla de corte (1%): "));
      cutBox.appendChild(document.createTextNode(D.cleanUiText(cut.message)));
      lvl1.appendChild(cutBox);
    }

    var lvl2 = el("div");
    var warnBox = el("div", "box-warn");
    warnBox.appendChild(el("strong", null, "Pre-Flight integridad:"));
    var ul = el("ul", "box-list");
    (integ.alerts || []).forEach(function (a) { ul.appendChild(el("li", null, D.cleanUiText(a))); });
    warnBox.appendChild(ul);
    lvl2.appendChild(warnBox);

    var rows = an.top_skus || an.top_declining || [];
    if (rows.length) {
      var cols = Object.keys(rows[0]).slice(0, 5);
      var numFlags = cols.map(function (c) { return c !== "sku" && c !== "classification" && c !== "action"; });
      lvl2.appendChild(D.buildTable(en ? "Top SKUs in file" : "SKUs prioritarios del archivo", cols, rows.slice(0, 6).map(function (r) { return cols.map(function (c) { return r[c]; }); }), numFlags));
    }

    var lvl3 = D.renderBoundedPaths([
      { title: en ? "1. Review flagged SKUs & integrity" : "1. Auditar SKUs e integridad", recommended: cut.status !== "amerita_profundizar", detail: D.cleanUiText((integ.alerts && integ.alerts[0]) || "Pre-Flight completado.") },
      { title: cut.status === "amerita_profundizar" ? (en ? "2. Validate root causes (Diagnostico)" : "2. Validar causas (Diagnóstico)") : (en ? "2. Cutoff decision" : "2. Decisión de regla de corte"), recommended: cut.status === "amerita_profundizar", detail: D.cleanUiText(cut.message || (en ? "No paid software required below 1%." : "Sin pago de software bajo 1%.")) },
      { title: en ? "3. Explore scenario in isolated branch" : "3. Consultar o simular en rama aislada", recommended: false, detail: en ? "Keep the file session pinned while testing follow-up questions." : "Mantén el análisis del archivo aislado mientras consultas o pruebas escenarios.", actionLabel: D.t("simBranchBtn"), onAction: function () { nuevaRama(d.filename || d.profile, null); } }
    ]);
    D.renderRouteInspector(fileOut, "archivo", head, [lvl1, lvl2, lvl3]);
    syncBranchBar();
  }

  function renderNeedsMapping(d) {
    var fileOut = document.getElementById("fileOut");
    var mappingBox = document.getElementById("mappingBox");
    clearEl(fileOut);
    clearEl(mappingBox);
    mappingBox.classList.remove("hidden");
    var prop = d.proposed_mapping || {};
    var headers = d.headers || [];
    var roles = d.allowed_roles || [];
    mappingBox.appendChild(el("h3", null, (state.lang === "en" ? "Confirm columns for " : "Confirma las columnas de tu archivo (") + d.filename + ")"));
    mappingBox.appendChild(el("p", "subcopy", d.reason || ""));
    if ((d.sample_rows || []).length) {
      mappingBox.appendChild(D.buildTable(state.lang === "en" ? "Preview rows" : "Muestra de filas", headers, d.sample_rows.map(function (row) { return headers.map(function (h) { return row[h]; }); }), null));
    }
    var grid = el("div", "form-grid actions-row");
    roles.forEach(function (role) {
      var fld = el("div", "field");
      var lbl = el("label", null, role);
      lbl.htmlFor = "map_" + role;
      var sel = document.createElement("select");
      sel.id = "map_" + role;
      sel.appendChild(el("option", null, "-- no usar --")).value = "";
      headers.forEach(function (h) {
        var opt = el("option", null, h);
        opt.value = h;
        if (prop[role] === h) opt.selected = true;
        sel.appendChild(opt);
      });
      fld.appendChild(lbl);
      fld.appendChild(sel);
      grid.appendChild(fld);
    });
    mappingBox.appendChild(grid);
    var act = el("div", "row actions-row");
    var btn = el("button", "btn btn-primary", state.lang === "en" ? "Confirm mapping and run →" : "Confirmar mapeo y calcular →");
    btn.type = "button";
    btn.id = "confirmMapBtn";
    btn.addEventListener("click", function () {
      var err = document.getElementById("fileErr");
      err.textContent = "";
      var chosen = {};
      roles.forEach(function (role) { var val = document.getElementById("map_" + role).value; if (val) chosen[role] = val; });
      fetch("/api/demo/confirm-mapping", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ mapping_token: d.mapping_token, mapping: chosen, lang: state.lang }) })
        .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
        .then(function (res) { if (!res.ok) { err.textContent = (res.j && res.j.detail) || "Error"; return; } renderReadyFile(res.j); })
        .catch(function (e) { err.textContent = String(e); });
    });
    act.appendChild(btn);
    mappingBox.appendChild(act);
  }

  function inspectFile(useSample, sampleKind) {
    var err = document.getElementById("fileErr");
    var fileOut = document.getElementById("fileOut");
    err.textContent = "";
    var fd = new FormData();
    fd.append("lang", state.lang);
    if (useSample) { fd.append("use_sample", "true"); fd.append("sample_kind", sampleKind || "stock"); }
    else {
      var f = document.getElementById("fileAdvisor").files[0];
      if (!f) { err.textContent = D.t("errSelectFile"); return; }
      fd.append("file", f);
    }
    clearEl(fileOut);
    fileOut.appendChild(el("span", "spin"));
    fetch("/api/demo/inspect-file", { method: "POST", body: fd })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (!res.ok) { clearEl(fileOut); err.textContent = (res.j && res.j.detail) || "Error"; return; }
        if (res.j.status === "needs_mapping") renderNeedsMapping(res.j);
        else renderReadyFile(res.j);
      })
      .catch(function (e) { clearEl(fileOut); err.textContent = String(e); });
  }

  function runLegacyExcel(useSample) {
    var email = (document.getElementById("legacyEmail").value || "").trim();
    var outEl = document.getElementById("legacyOut");
    var emailRe = new RegExp("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+\\u0024");
    if (!emailRe.test(email)) { outEl.textContent = D.t("errInvalidEmail"); return; }
    var m = document.getElementById("legacyMode").value;
    var endpoint = m === "lead" ? "/api/demo-lead-time" : (m === "value" ? "/api/demo-gap-value" : "/api/demo-scan");
    var fd = new FormData();
    fd.append("email", email);
    fd.append("lang", state.lang);
    if (useSample) fd.append("use_sample", "true");
    else {
      var f1 = document.getElementById("fileAdvisor").files[0];
      var f2 = document.getElementById("legacyFile2").files[0];
      if (!f1 || (m === "value" && !f2)) { outEl.textContent = D.t("errAttachFiles"); return; }
      if (m === "value") { fd.append("receipts", f1); fd.append("demand", f2); }
      else fd.append("file", f1);
    }
    var seq = ++state.legacyRunSeq;
    if (state.activeLegacyAbort) state.activeLegacyAbort.abort();
    var ctrl = (typeof AbortController !== "undefined") ? new AbortController() : null;
    state.activeLegacyAbort = ctrl;
    outEl.textContent = D.t("errGenerating");
    fetch(endpoint, { method: "POST", body: fd, signal: ctrl ? ctrl.signal : undefined })
      .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
      .then(function (res) {
        if (seq !== state.legacyRunSeq) return;
        if (!res.ok) { outEl.textContent = (res.j && res.j.detail) || "Error"; return; }
        clearEl(outEl);
        if (res.j.workbook_url) {
          var link = el("a", "btn btn-primary btn-sm", D.t("downloadExcel"));
          link.href = res.j.workbook_url;
          link.setAttribute("download", "");
          outEl.appendChild(link);
        } else {
          outEl.textContent = (res.j.qa_issues || ["QA failed"]).join(" | ");
        }
      })
      .catch(function (e) { if ((!e || e.name !== "AbortError") && seq === state.legacyRunSeq) outEl.textContent = String(e); })
      .finally(function () { if (seq === state.legacyRunSeq) state.activeLegacyAbort = null; });
  }

  toggleBtn.addEventListener("click", openApoyo);
  closeBtn.addEventListener("click", closeApoyo);
  btnNuevaRama.addEventListener("click", function () { nuevaRama(contextLabel(), null); });
  btnVolverBase.addEventListener("click", volverBase);
  document.getElementById("chatForm").addEventListener("submit", function (e) { e.preventDefault(); sendChat(); });
  document.getElementById("runSampleStock").addEventListener("click", function () { inspectFile(true, "stock"); });
  document.getElementById("runSampleSales").addEventListener("click", function () { inspectFile(true, "ventas"); });
  document.getElementById("runInspectUpload").addEventListener("click", function () { inspectFile(false); });
  document.getElementById("fileAdvisor").addEventListener("change", function () {
    var f = this.files && this.files[0];
    document.getElementById("fileAdvName").textContent = f ? f.name : D.t("dropHint");
  });
  document.getElementById("legacyMode").addEventListener("change", function () {
    if (state.activeLegacyAbort) { state.activeLegacyAbort.abort(); state.activeLegacyAbort = null; }
    state.legacyRunSeq++;
    document.getElementById("legacyOut").textContent = "";
    document.getElementById("legacyFile2Wrap").classList.toggle("hidden", this.value !== "value");
  });
  document.getElementById("runLegacySample").addEventListener("click", function () { runLegacyExcel(true); });
  document.getElementById("runLegacyUpload").addEventListener("click", function () { runLegacyExcel(false); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape" && root.dataset.apoyo === "abierto") closeApoyo(); });

  window.KERN_DEMO_BRANCH = {
    openApoyo: openApoyo, closeApoyo: closeApoyo, nuevaRama: nuevaRama, volverBase: volverBase,
    syncContext: syncBranchBar, resetTurns: resetTurns, inspectFile: inspectFile
  };

  syncBranchBar();
})();
