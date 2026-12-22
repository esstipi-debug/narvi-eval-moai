/* Controlador vanilla ES6+ para Kern /console.
   Sin evaluacion dinamica, sin CDNs externos; todo texto entra como nodo de texto. */
(function () {
  "use strict";

  var API_KEY_STORAGE = "linchpin_console_api_key";
  var tasksApi = window.KernConsoleTasks;

  var form = document.getElementById("console-form");
  var taskRadios = Array.prototype.slice.call(document.querySelectorAll('input[name="task_key"]'));
  var paramGroups = Array.prototype.slice.call(document.querySelectorAll("[data-task-params]"));
  var dataFieldset = document.getElementById("data-source-fieldset");
  var dataHintEl = document.getElementById("data-hint");
  var sampleRow = document.getElementById("sample-row");
  var sampleCheckbox = document.getElementById("use-sample");
  var fileInput = document.getElementById("file");
  var apiKeyInput = document.getElementById("apikey");
  var apiKeyToggle = document.getElementById("apikey-toggle");
  var runBtn = document.getElementById("run-btn");
  var formErrorEl = document.getElementById("form-error");
  var inspectorTitle = document.getElementById("inspector-title");
  var inspectorPhase = document.getElementById("inspector-phase");
  var inspectorBody = document.getElementById("inspector-body");
  var branchIndicator = document.getElementById("branch-indicator");
  var apoyoWrapper = document.getElementById("apoyo-wrapper");
  var briefToggle = document.getElementById("brief-toggle");
  var briefDrawer = document.getElementById("brief-drawer");
  var briefTitle = document.getElementById("brief-drawer-title");
  var briefClose = document.getElementById("brief-close");
  var briefInput = document.getElementById("brief");
  var briefAuto = document.getElementById("brief-auto");
  var branchNewBtn = document.getElementById("branch-new");
  var branchReturnBtn = document.getElementById("branch-return");
  var branchRunBtn = document.getElementById("branch-run");
  var announcer = document.getElementById("console-announcer");

  var state = {
    phase: "idle",
    result: null,
    error: "",
    branch: "base",
    baseSnapshot: null,
    inflight: null,
  };

  function el(tag, attrs) {
    var node = document.createElement(tag);
    var props = attrs || {};
    Object.keys(props).forEach(function (key) {
      var val = props[key];
      if (val === null || val === undefined || val === false) return;
      if (key === "class") node.className = val;
      else node.setAttribute(key, val === true ? "" : String(val));
    });
    for (var i = 2; i < arguments.length; i++) {
      var child = arguments[i];
      if (child === null || child === undefined || child === false) continue;
      if (Array.isArray(child)) {
        child.forEach(function (nested) {
          if (nested !== null && nested !== undefined && nested !== false) {
            node.appendChild(nested instanceof Node ? nested : document.createTextNode(String(nested)));
          }
        });
      } else {
        node.appendChild(child instanceof Node ? child : document.createTextNode(String(child)));
      }
    }
    return node;
  }

  function announce(msg) {
    if (!announcer) return;
    announcer.textContent = "";
    window.setTimeout(function () { announcer.textContent = msg; }, 60);
  }

  function currentTaskKey() {
    var checked = taskRadios.find(function (r) { return r.checked; });
    return checked ? checked.value : "inventory_optimization";
  }

  function syncTaskPanels() {
    var activeKey = currentTaskKey();
    var task = tasksApi.TASKS[activeKey] || tasksApi.TASKS.inventory_optimization;

    taskRadios.forEach(function (radio) {
      var card = radio.closest(".task-card");
      if (card) card.classList.toggle("is-selected", radio.checked);
    });

    paramGroups.forEach(function (group) {
      var active = group.getAttribute("data-task-params") === activeKey;
      group.hidden = !active;
      group.disabled = !active;
    });

    if (dataFieldset) {
      dataFieldset.hidden = !task.requiresData;
      dataFieldset.disabled = !task.requiresData;
    }
    if (dataHintEl) dataHintEl.textContent = task.dataHint;
    if (sampleRow && sampleCheckbox) {
      sampleRow.hidden = !task.supportsSample;
      sampleCheckbox.disabled = !task.supportsSample;
      if (!task.supportsSample) sampleCheckbox.checked = false;
    }
    clearFormError();
  }

  function setFieldError(input, message) {
    if (!input) return;
    var errId = input.getAttribute("data-error");
    var errEl = errId ? document.getElementById(errId) : null;
    var ids = (input.getAttribute("aria-describedby") || "").split(/\s+/).filter(function (id) {
      return id && id !== errId;
    });
    if (message) {
      input.setAttribute("aria-invalid", "true");
      input.classList.add("user-invalid-fallback");
      if (errEl) {
        errEl.textContent = "Error: " + message;
        errEl.hidden = false;
        ids.push(errId);
      }
    } else {
      input.setAttribute("aria-invalid", "false");
      input.classList.remove("user-invalid-fallback");
      if (errEl) {
        errEl.textContent = "";
        errEl.hidden = true;
      }
    }
    if (ids.length) input.setAttribute("aria-describedby", ids.join(" "));
    else input.removeAttribute("aria-describedby");
  }

  function describeValidity(input) {
    if (input.validity.valueMissing) return "Completá este campo.";
    if (input.validity.rangeUnderflow) return "Ingresá un valor mayor o igual a " + input.min + ".";
    if (input.validity.rangeOverflow) return "Ingresá un valor menor o igual a " + input.max + ".";
    if (input.validity.stepMismatch) return "Ajustá el incremento permitido.";
    return input.validationMessage || "Valor inválido.";
  }

  function syncInputValidation(input, show) {
    if (!input || !input.matches || !input.matches("input, select, textarea") || input.disabled) return true;
    var ok = input.checkValidity();
    if (!ok && show) {
      setFieldError(input, describeValidity(input));
      return false;
    }
    if (ok) setFieldError(input, "");
    return ok;
  }

  function clearFormError() {
    state.error = "";
    if (formErrorEl) {
      formErrorEl.textContent = "";
      formErrorEl.hidden = true;
    }
  }

  function showFormError(msg) {
    state.error = msg;
    if (formErrorEl) {
      formErrorEl.textContent = msg;
      formErrorEl.hidden = false;
    }
    announce(msg);
  }

  function captureSnapshot() {
    var values = {};
    Array.prototype.slice.call(form.elements).forEach(function (field) {
      if (!field.name || field.name === "apikey" || field.type === "file") return;
      if (field.type === "radio") {
        if (field.checked) values[field.name] = field.value;
      } else if (field.type === "checkbox") {
        values[field.name] = field.checked;
      } else {
        values[field.name] = field.value;
      }
    });
    return {
      values: values,
      phase: state.phase,
      result: state.result ? JSON.parse(JSON.stringify(state.result)) : null,
      error: state.error,
    };
  }

  function restoreSnapshot(snap) {
    if (!snap) return;
    Array.prototype.slice.call(form.elements).forEach(function (field) {
      if (!field.name || !(field.name in snap.values)) return;
      if (field.type === "radio") {
        field.checked = field.value === snap.values[field.name];
      } else if (field.type === "checkbox") {
        field.checked = Boolean(snap.values[field.name]);
      } else {
        field.value = snap.values[field.name];
      }
      setFieldError(field, "");
    });
    syncTaskPanels();
    state.phase = snap.phase;
    state.result = snap.result;
    state.error = snap.error;
    if (snap.error) showFormError(snap.error);
    else clearFormError();
    renderInspector();
  }

  function updateBranchChrome() {
    var inBranch = state.branch === "isolated";
    if (branchIndicator) {
      branchIndicator.textContent = inBranch ? "Rama aislada" : "Base";
      branchIndicator.className = inBranch ? "chip note mono" : "chip mono";
    }
    if (branchReturnBtn) branchReturnBtn.hidden = !inBranch;
  }

  function enterIsolatedBranch() {
    if (state.branch === "isolated") return;
    state.baseSnapshot = captureSnapshot();
    state.branch = "isolated";
    updateBranchChrome();
    renderInspector();
    announce("Rama exploratoria aislada activa. La decisión base quedó protegida.");
  }

  function returnToBase() {
    if (state.branch !== "isolated") return;
    var active = document.activeElement;
    var focusInInspector = Boolean(active && inspectorBody && inspectorBody.contains(active));
    var snap = state.baseSnapshot;
    state.branch = "base";
    state.baseSnapshot = null;
    if (briefInput) {
      briefInput.value = "";
      setFieldError(briefInput, "");
    }
    if (briefAuto) briefAuto.checked = false;
    updateBranchChrome();
    restoreSnapshot(snap);
    if (focusInInspector && inspectorTitle) inspectorTitle.focus();
    else if (active === branchReturnBtn && branchNewBtn) branchNewBtn.focus();
    announce("Volviste a la decisión base sin cambios aplicados desde la rama.");
  }

  function openApoyo() {
    if (!apoyoWrapper || !briefDrawer || !briefToggle) return;
    briefDrawer.hidden = false;
    apoyoWrapper.setAttribute("data-apoyo", "abierto");
    briefToggle.setAttribute("aria-expanded", "true");
    if (briefTitle) briefTitle.focus();
    briefToggle.hidden = true;
  }

  function closeApoyo() {
    if (!apoyoWrapper || !briefDrawer || !briefToggle) return;
    briefToggle.hidden = false;
    apoyoWrapper.setAttribute("data-apoyo", "cerrado");
    briefToggle.setAttribute("aria-expanded", "false");
    briefToggle.focus();
    briefDrawer.hidden = true;
  }

  function safeDownloadHref(url) {
    var raw = String(url || "");
    if (raw.indexOf("/jobs-output/") === 0) return raw;
    return null;
  }

  function statusMeta(status) {
    var map = {
      ok: { cls: "ok", tag: "[OK]", label: "ok" },
      needs_data: { cls: "note", tag: "[!]", label: "faltan datos" },
      needs_clarification: { cls: "note", tag: "[!]", label: "aclarar" },
      qa_failed: { cls: "alert", tag: "[X]", label: "QA falló" },
      error: { cls: "alert", tag: "[X]", label: "error" },
    };
    return map[status] || { cls: "note", tag: "[!]", label: String(status || "estado").replace(/_/g, " ") };
  }

  function renderGuidedOptions(options) {
    if (!Array.isArray(options) || options.length === 0) return null;
    var items = options.slice(0, 3).map(function (opt) {
      return el(
        "li",
        { class: "guided-card" + (opt.recommended ? " rec" : "") },
        el(
          "div",
          { class: "guided-top" },
          el("span", { class: "guided-title" }, opt.label || "Opción"),
          opt.recommended ? el("span", { class: "chip ok" }, "Recomendado") : null
        ),
        opt.summary ? el("p", { class: "guided-meta" }, opt.summary) : null,
        opt.tradeoffs ? el("p", { class: "guided-meta" }, "Trade-off: " + opt.tradeoffs) : null
      );
    });
    return el("div", null, el("h3", { class: "section-h3" }, "Caminos acotados (máx. 3)"), el("ul", { class: "guided-list" }, items));
  }

  function renderGuidedSection(guided) {
    if (!guided) return null;
    var nodes = [];
    if (guided.escalation) {
      var esc = guided.escalation;
      nodes.push(
        el(
          "div",
          { class: "guided-card" },
          el("div", { class: "guided-top" }, el("span", { class: "guided-title" }, "Escalamiento requerido"), el("span", { class: "chip alert" }, esc.sla || "SLA pendiente")),
          el("p", { class: "guided-meta" }, "Derivar a: " + (esc.route_to || "aprobador")),
          esc.reason ? el("p", { class: "guided-meta" }, "Motivo: " + esc.reason) : null,
          esc.recommendation ? el("p", { class: "guided-meta" }, "Recomendación: " + esc.recommendation) : null
        )
      );
      if (Array.isArray(esc.options) && esc.options.length) {
        nodes.push(renderGuidedOptions(esc.options));
      }
    } else if (Array.isArray(guided.options) && guided.options.length) {
      nodes.push(renderGuidedOptions(guided.options));
    }
    if (Array.isArray(guided.handoffs) && guided.handoffs.length) {
      guided.handoffs.forEach(function (hf) {
        var steps = Array.isArray(hf.steps) && hf.steps.length
          ? el("ol", { class: "plain-list" }, hf.steps.map(function (st) { return el("li", null, st); }))
          : null;
        nodes.push(
          el(
            "div",
            { class: "guided-card" },
            el("div", { class: "guided-top" }, el("span", { class: "guided-title" }, hf.title || "Siguiente paso operativo"), hf.deadline ? el("span", { class: "chip note" }, hf.deadline) : null),
            steps,
            hf.risk_if_skipped ? el("p", { class: "guided-meta" }, "Riesgo si se omite: " + hf.risk_if_skipped) : null
          )
        );
      });
    }
    return nodes.length ? el("div", { class: "guided-stack" }, nodes) : null;
  }

  function renderEvidenceDetails(data) {
    var sections = [];
    function addList(title, list) {
      if (!Array.isArray(list) || !list.length) return;
      sections.push(
        el("div", null, el("h3", { class: "section-h3" }, title), el("ul", { class: "plain-list" }, list.map(function (x) { return el("li", { class: "mono" }, String(x)); })))
      );
    }
    addList("Fuentes L3", data.citations);
    addList("Aclaraciones pedidas", data.clarifications);
    addList("Incidencias QA", data.qa_issues);
    addList("Parámetros ignorados (superficie pública)", data.ignored_params);
    addList("Avisos de base de conocimiento", data.kb_warnings);
    if (!sections.length) return null;
    return el("details", { class: "evidence" }, el("summary", null, "Nivel 3 · Evidencia técnica y trazabilidad"), el("div", { class: "evidence-body" }, sections));
  }

  function renderInspector() {
    inspectorBody.textContent = "";

    if (state.branch === "isolated") {
      var bannerBtn = el("button", { type: "button", class: "btn sm" }, "Volver a base");
      bannerBtn.addEventListener("click", returnToBase);
      inspectorBody.appendChild(
        el("div", { class: "branch-banner" }, el("span", null, "Rama aislada · sin sobrescribir la decisión base."), bannerBtn)
      );
    }

    if (state.phase === "running") {
      inspectorPhase.textContent = "Ejecutando";
      inspectorPhase.className = "chip accent mono";
      inspectorBody.appendChild(
        el(
          "div",
          { class: "empty-state" },
          el("progress", { "aria-label": "Ejecutando análisis determinista en el servidor" }),
          el("p", null, "Validando parámetros, ejecutando el motor determinista y verificando QA...")
        )
      );
      return;
    }

    if (state.phase !== "done" || !state.result) {
      inspectorPhase.textContent = "Listo";
      inspectorPhase.className = "chip mono";
      inspectorBody.appendChild(
        el(
          "div",
          { class: "empty-state" },
          el("p", null, "Elegí una capacidad, ajustá los parámetros deterministas y ejecutá. El orquestador valida QA, adjunta citas y devuelve caminos acotados sin texto libre.")
        )
      );
      return;
    }

    var data = state.result;
    var meta = statusMeta(data.status);
    inspectorPhase.textContent = meta.label;
    inspectorPhase.className = "chip " + meta.cls + " mono";

    var confPct = Math.round((Number(data.confidence) || 0) * 100) + " %";
    inspectorBody.appendChild(
      el(
        "div",
        { class: "result-head" },
        el("span", { class: "chip " + meta.cls }, meta.tag + " " + meta.label),
        el("span", { class: "chip accent mono" }, data.tool || "sin herramienta"),
        el("span", { class: "conf mono" }, "confianza " + confPct)
      )
    );

    inspectorBody.appendChild(el("p", { class: "summary-box" }, data.summary || "Sin resumen."));
    inspectorBody.appendChild(
      el("p", { class: "rule7-note" }, "Regla operativa: esta consola solo propone y entrega reportes; toda firma o escritura en ERP (T2) pasa por /cockpit o /tower.")
    );

    var dlMap = data.download_urls || {};
    var dlKeys = Object.keys(dlMap).filter(function (k) { return safeDownloadHref(dlMap[k]) !== null; });
    if (dlKeys.length) {
      inspectorBody.appendChild(
        el(
          "div",
          null,
          el("h3", { class: "section-h3" }, "Entregables generados"),
          el(
            "ul",
            { class: "dl-list" },
            dlKeys.map(function (k) {
              return el(
                "li",
                null,
                el(
                  "a",
                  { class: "dl-link", href: safeDownloadHref(dlMap[k]), target: "_blank", rel: "noopener" },
                  el("span", { class: "mono" }, k),
                  el("span", { class: "mono" }, "abrir")
                )
              );
            })
          )
        )
      );
    }

    var guidedNode = renderGuidedSection(data.guided);
    if (guidedNode) inspectorBody.appendChild(guidedNode);

    var evidenceNode = renderEvidenceDetails(data);
    if (evidenceNode) inspectorBody.appendChild(evidenceNode);
  }

  async function executeJob(opts) {
    clearFormError();
    var valid = true;
    var firstInvalid = null;
    Array.prototype.slice.call(form.elements).forEach(function (field) {
      if (!syncInputValidation(field, true)) {
        valid = false;
        if (!firstInvalid) firstInvalid = field;
      }
    });
    if (!valid) {
      showFormError("Revisá los parámetros marcados antes de ejecutar.");
      if (firstInvalid) firstInvalid.focus();
      return;
    }

    if (opts.isBranch) {
      var briefVal = briefInput ? briefInput.value.trim() : "";
      if (!briefVal) {
        setFieldError(briefInput, "Escribí una consulta o ajuste antes de ejecutar en rama aislada.");
        briefInput.focus();
        announce("Falta texto en el brief exploratorio.");
        return;
      }
      setFieldError(briefInput, "");
      enterIsolatedBranch();
    }

    var selectedFile = fileInput && fileInput.files && fileInput.files[0] ? fileInput.files[0] : null;
    var fd = tasksApi.buildJobFormData({
      taskKey: currentTaskKey(),
      form: form,
      file: selectedFile,
      useSample: Boolean(sampleCheckbox && sampleCheckbox.checked),
      briefOverride: opts.isBranch && briefInput ? briefInput.value.trim() : "",
      allowAutoJob: Boolean(opts.isBranch && briefAuto && briefAuto.checked),
    });

    var apiKey = apiKeyInput ? apiKeyInput.value.trim() : "";
    var headers = apiKey ? { "X-API-Key": apiKey } : undefined;

    if (state.inflight) state.inflight.abort();
    var controller = new AbortController();
    state.inflight = controller;

    runBtn.disabled = true;
    if (branchRunBtn) branchRunBtn.disabled = true;
    state.phase = "running";
    state.result = null;
    renderInspector();

    try {
      var res = await fetch("/api/jobs", { method: "POST", body: fd, headers: headers, signal: controller.signal });
      var data = await res.json().catch(function () { return {}; });
      if (!res.ok) {
        var msg = res.status === 401
          ? "API key inválida o faltante. Ingresala en la sección 4 y volvé a intentar."
          : (data && data.detail) || ("Error " + res.status + " del servidor.");
        state.phase = "idle";
        state.result = null;
        showFormError(typeof msg === "string" ? msg : JSON.stringify(msg));
        renderInspector();
        return;
      }
      state.phase = "done";
      state.result = data;
      renderInspector();
      announce("Corrida completada con estado " + (data.status || "listo") + ".");
    } catch (err) {
      if (err && err.name === "AbortError") return;
      state.phase = "idle";
      state.result = null;
      showFormError("Fallo de red: " + ((err && err.message) || err));
      renderInspector();
    } finally {
      state.inflight = null;
      runBtn.disabled = false;
      if (branchRunBtn) branchRunBtn.disabled = false;
    }
  }

  function init() {
    var savedKey = "";
    try { savedKey = localStorage.getItem(API_KEY_STORAGE) || ""; } catch (e) {}
    if (apiKeyInput && savedKey) apiKeyInput.value = savedKey;

    if (apiKeyInput) {
      apiKeyInput.addEventListener("input", function () {
        try { localStorage.setItem(API_KEY_STORAGE, apiKeyInput.value || ""); } catch (e) {}
      });
    }

    if (apiKeyToggle && apiKeyInput) {
      apiKeyToggle.addEventListener("click", function () {
        var show = apiKeyInput.type === "password";
        apiKeyInput.type = show ? "text" : "password";
        apiKeyToggle.setAttribute("aria-pressed", show ? "true" : "false");
        apiKeyToggle.setAttribute("aria-label", show ? "Ocultar API key" : "Mostrar API key");
        apiKeyToggle.textContent = show ? "Ocultar" : "Mostrar";
      });
    }

    taskRadios.forEach(function (radio) {
      radio.addEventListener("change", syncTaskPanels);
    });

    form.addEventListener("blur", function (e) { syncInputValidation(e.target, true); }, true);
    form.addEventListener("input", function (e) {
      if (e.target.getAttribute && e.target.getAttribute("aria-invalid") === "true") {
        syncInputValidation(e.target, true);
      }
    });
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      executeJob({ isBranch: false });
    });

    if (briefToggle) briefToggle.addEventListener("click", openApoyo);
    if (briefClose) briefClose.addEventListener("click", closeApoyo);
    if (branchNewBtn) branchNewBtn.addEventListener("click", enterIsolatedBranch);
    if (branchReturnBtn) branchReturnBtn.addEventListener("click", returnToBase);
    if (branchRunBtn) branchRunBtn.addEventListener("click", function () { executeJob({ isBranch: true }); });
    if (briefInput) {
      briefInput.addEventListener("input", function () {
        if (briefInput.value.trim()) setFieldError(briefInput, "");
      });
    }
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && apoyoWrapper && apoyoWrapper.getAttribute("data-apoyo") === "abierto") {
        closeApoyo();
      }
    });

    syncTaskPanels();
    updateBranchChrome();
    renderInspector();
  }

  init();
})();
