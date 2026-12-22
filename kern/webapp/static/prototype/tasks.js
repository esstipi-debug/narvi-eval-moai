/* Catalogo declarativo de tareas guiadas y mapeador determinista hacia POST /api/jobs.
   Sin calculos en el navegador ni llamadas a LLM: todo calculo ocurre en el motor. */
(function (global) {
  "use strict";

  var TASKS = {
    inventory_optimization: {
      key: "inventory_optimization",
      title: "Politicas de inventario",
      tag: "(s,Q) / (R,S)",
      description: "Calcula punto de reorden, stock de seguridad y asignacion bajo presupuesto.",
      canonicalBrief: "set up reorder points and safety stock",
      requiresData: true,
      supportsSample: true,
      dataHint: "CSV o Excel con columnas date, product_id, quantity (opcionales unit_cost, lead_time_days). Maximo 25 MB.",
      buildParams: function (form) {
        var params = {
          period: readValue(form, "inv_period", "W"),
          service_level: readNumber(form, "inv_service_level", 0.95),
          holding_rate: readNumber(form, "inv_holding_rate", 0.25),
          order_cost: readNumber(form, "inv_order_cost", 75),
          differentiate_by_class: readChecked(form, "inv_diff_class"),
        };
        var budget = readOptionalNumber(form, "inv_budget");
        if (budget !== null) params.budget = budget;
        return params;
      },
    },
    abc_xyz: {
      key: "abc_xyz",
      title: "Clasificacion ABC-XYZ",
      tag: "Matriz 9 celdas",
      description: "Segmenta SKUs por valor anual (Pareto) y variabilidad de demanda.",
      canonicalBrief: "run abc xyz classification across skus",
      requiresData: true,
      supportsSample: true,
      dataHint: "CSV o Excel con columnas product_id, quantity, unit_cost. Maximo 25 MB.",
      buildParams: function (form) {
        return {
          abc_thresholds: parsePair(readValue(form, "abc_thresholds", "0.80,0.95"), [0.8, 0.95]),
          cv_cuts: parsePair(readValue(form, "abc_cv_cuts", "0.5,1.0"), [0.5, 1.0]),
        };
      },
    },
    pricing: {
      key: "pricing",
      title: "Elasticidad y precio optimo",
      tag: "Margen por SKU",
      description: "Estima elasticidad por SKU y propone ajuste de precio determinista.",
      canonicalBrief: "what price maximizes profit",
      requiresData: true,
      supportsSample: false,
      dataHint: "Requiere archivo propio con columnas date, product_id, quantity, price. Maximo 25 MB.",
      buildParams: function (form) {
        return {
          period: readValue(form, "price_period", "W"),
          cost_ratio: readNumber(form, "price_cost_ratio", 0.6),
        };
      },
    },
    financial_kpis: {
      key: "financial_kpis",
      title: "KPIs financieros",
      tag: "Rotacion / DIO / GMROI",
      description: "Mide rotacion, dias de inventario, GMROI y ciclo de conversion de caja.",
      canonicalBrief: "evaluate inventory financial kpis gmroi and turns",
      requiresData: true,
      supportsSample: false,
      dataHint: "Requiere archivo propio con columnas product_id, cogs, avg_inventory_value. Maximo 25 MB.",
      buildParams: function (form) {
        var params = {};
        var dso = readOptionalNumber(form, "fin_dso");
        var dpo = readOptionalNumber(form, "fin_dpo");
        if (dso !== null) params.dso = dso;
        if (dpo !== null) params.dpo = dpo;
        return params;
      },
    },
    leadership_chain: {
      key: "leadership_chain",
      title: "Liderazgo CHAIN",
      tag: "Sin archivo",
      description: "Evalua perfil C-H-A-I-N (0 a 4), arquetipo y palanca prioritaria.",
      canonicalBrief: "evaluate our SC leadership using the chain model",
      requiresData: false,
      supportsSample: false,
      dataHint: "No requiere subir archivo; los 5 puntajes CHAIN son suficientes.",
      buildParams: function (form) {
        var dims = ["chain_c", "chain_h", "chain_a", "chain_i", "chain_n"];
        var scores = dims.map(function (name) {
          return String(readNumber(form, name, 2));
        }).join(" ");
        var params = { scores: scores };
        var teamName = String(readValue(form, "chain_name", "")).trim();
        if (teamName) params.name = teamName;
        return params;
      },
    },
  };

  function fieldEl(form, name) {
    return form && form.elements ? form.elements.namedItem(name) : null;
  }

  function readValue(form, name, fallback) {
    var el = fieldEl(form, name);
    if (!el || el.disabled) return fallback;
    return el.value === "" ? fallback : el.value;
  }

  function readNumber(form, name, fallback) {
    var raw = readValue(form, name, "");
    var n = Number(raw);
    return raw !== "" && Number.isFinite(n) ? n : fallback;
  }

  function readOptionalNumber(form, name) {
    var el = fieldEl(form, name);
    if (!el || el.disabled) return null;
    var raw = String(el.value || "").trim();
    if (!raw) return null;
    var n = Number(raw);
    return Number.isFinite(n) ? n : null;
  }

  function readChecked(form, name) {
    var el = fieldEl(form, name);
    return Boolean(el && !el.disabled && el.checked);
  }

  function parsePair(raw, fallback) {
    var parts = String(raw || "").split(",").map(Number);
    if (parts.length === 2 && Number.isFinite(parts[0]) && Number.isFinite(parts[1])) {
      return parts;
    }
    return fallback;
  }

  function buildJobFormData(opts) {
    var task = TASKS[opts.taskKey] || TASKS.inventory_optimization;
    var fd = new FormData();
    var overrideBrief = String(opts.briefOverride || "").trim();
    var brief = overrideBrief || task.canonicalBrief;
    fd.append("brief", brief);
    if (!opts.allowAutoJob) {
      fd.append("job_type", task.key);
    }
    fd.append("params", JSON.stringify(task.buildParams(opts.form)));
    if (task.requiresData) {
      if (opts.file) {
        fd.append("file", opts.file);
      } else if (task.supportsSample && opts.useSample) {
        fd.append("use_sample", "true");
      }
    }
    return fd;
  }

  global.KernConsoleTasks = {
    TASKS: TASKS,
    ORDER: ["inventory_optimization", "abc_xyz", "pricing", "financial_kpis", "leadership_chain"],
    buildJobFormData: buildJobFormData,
  };
})(window);
