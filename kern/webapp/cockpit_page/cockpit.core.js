"use strict";
/* Narvi Decision Cockpit: estado, llamadas al servidor y acciones.
   La pagina no calcula ningun numero del negocio: muestra lo que devuelve
   /api/cockpit/* (webapp/cockpit.py). Sin servidor, repite una corrida real
   del motor que viene congelada en el propio archivo, y lo dice. */

const $ = (selector) => document.querySelector(selector);

/** Crea un elemento. Todo texto entra como nodo de texto, nunca como HTML. */
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.className = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

const numberFormat = new Intl.NumberFormat("es-CL", { maximumFractionDigits: 2, useGrouping: "always" });
const isBlank = (value) => value === null || value === undefined || value === "";
const num = (value) => (isBlank(value) ? "s/d" : numberFormat.format(value));
const money = (value) => (isBlank(value) ? "sin costo" : numberFormat.format(value));
const cellText = (value) => (isBlank(value) ? "vacía" : typeof value === "number" ? numberFormat.format(value) : String(value));
const shortHash = (value) => (value ? value.slice(0, 12) + "…" + value.slice(-6) : "s/d");
const when = (iso) => (iso ? new Date(iso).toLocaleString("es-CL", { dateStyle: "medium", timeStyle: "short" }) : "s/d");

class ApiError extends Error {
  constructor(status, detail) {
    super(detail);
    this.status = status;
  }
}

function readSnapshot() {
  try {
    return JSON.parse($("#narvi-snapshot").textContent);
  } catch (error) {
    return null;
  }
}

const snapshot = readSnapshot();
const UNDO_HIGHLIGHT_MS = 15000;
const BOOT_TIMEOUT_MS = 4000;
const LOCAL_HOSTS = ["localhost", "127.0.0.1", "[::1]"];
/** La decision que arma el paso 3 al llegar: la de siempre, la bandeja (config/decision_intents.yaml). */
const DEFAULT_INTENT = "reponer_planilla";
/** Lo que la persona puede tipear para la tarjeta de compra. Lo demas sale de la planilla. */
const TYPED_KEYS = ["ventas_anual", "periodos_por_anio", "cogs_anual", "monto_compra", "inventario_actual_valor",
  "lead_time_dias"];

const state = {
  mode: "server", // "server" | "snapshot"
  apiKey: "",
  needsKey: false,
  samples: [],
  signing: null,
  limits: null,
  sampleId: null,
  step: 1,
  busy: "",
  error: "",
  intake: null,
  params: null,
  committedParams: null,
  plan: null,
  overrides: {},
  selected: null,
  filter: "todas",
  showAllRows: false,
  decision: null,
  undoHot: false,
  undone: false,
  signer: "",
  twinHash: "",
  pendingSample: null,
  draft: { sku: null, qty: "", reason: "" }, // lo que la persona esta escribiendo en el ajuste de una linea
  inspectorLevel: 1, // 1: Panorama, 2: Causas y cruces, 3: Decision
  apoyoOpen: false,
  branch: null, // { params, overrides, plan, error } para simulacion en rama aislada
  intent: DEFAULT_INTENT,
  intents: [], // el catalogo, como lo devuelve /vista
  vista: null,
  vistaError: "",
  intentText: "",
  intentMiss: null, // la frase no eligio una decision: el motivo y las candidatas
  cardInputs: {}, // lo que la persona tipea para la tarjeta de compra
};
let undoTimer = null;
let apoyoWired = false;

function describeDetail(detail, status) {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return detail.map((item) => item.msg || JSON.stringify(item)).join("; ");
  return "El servidor respondió " + status + ".";
}

async function server(path, { method = "GET", json, form } = {}) {
  const headers = {};
  if (state.apiKey) headers["X-API-Key"] = state.apiKey;
  if (json) headers["Content-Type"] = "application/json";
  let response;
  try {
    response = await fetch("/api/cockpit" + path, { method, headers, body: json ? JSON.stringify(json) : form });
  } catch (error) {
    throw new ApiError(0, "No se pudo llegar al servidor del cockpit.");
  }
  if (!response.ok) {
    let detail = null;
    try {
      detail = (await response.json()).detail;
    } catch (error) {
      detail = null; // el cuerpo no era JSON: queda el codigo de estado
    }
    throw new ApiError(response.status, describeDetail(detail, response.status));
  }
  return response;
}

const DEFAULT_KEYS = ["cover_periods", "order_up_to_factor"];

/** Sin servidor: devuelve lo que respondio el motor cuando se congelo la corrida. */
function frozen(path, { json, form } = {}) {
  if (path === "/samples") return snapshot.samples;
  if (path === "/intake") {
    const id = form && form.get("sample");
    if (!id || !snapshot.runs[id]) throw new ApiError(0, "Sin servidor no se puede leer un archivo: elegí una muestra.");
    state.sampleId = id;
    return snapshot.runs[id].intake;
  }
  const run = snapshot.runs[state.sampleId];
  if (path === "/solve") {
    const defaults = run.intake.defaults;
    const changed = DEFAULT_KEYS.some((key) => json[key] !== defaults[key]) || Object.keys(json.overrides || {}).length > 0;
    if (changed) throw new ApiError(0, "Sin servidor no se recalcula: el plan que ves es el de la corrida congelada.");
    return run.solve;
  }
  if (path === "/approve-t2") {
    if (run.approve_error) throw new ApiError(run.approve_error.status, run.approve_error.detail);
    return run.approve;
  }
  if (path === "/rollback") return run.rollback;
  if (path === "/simulate") {
    throw new ApiError(0, "Sin servidor no se simula una rama nueva: abrí el cockpit con python scripts/run_cockpit.py.");
  }
  if (path.startsWith("/vista?")) return frozenVista(run, new URLSearchParams(path.slice("/vista?".length)));
  throw new ApiError(0, "Sin servidor no se genera el archivo.");
}

function frozenVista(run, query) {
  if (query.get("texto")) throw new ApiError(0, "Sin servidor no se lee una frase: elegí una decisión de la lista.");
  if (TYPED_KEYS.some((key) => query.has(key))) {
    throw new ApiError(0, "Sin servidor no se calcula la tarjeta: abrí el cockpit con python scripts/run_cockpit.py.");
  }
  const vista = (run.vistas || {})[query.get("intencion")];
  if (!vista) throw new ApiError(0, "Esta vista no está en la corrida congelada.");
  return vista;
}

async function call(path, options) {
  if (state.mode === "snapshot") return frozen(path, options);
  return (await server(path, options)).json();
}

function say(text) {
  $("#live").textContent = text;
}

/** Corre una accion mostrando que esta en curso y dejando el error a la vista. */
async function run(name, action) {
  if (state.busy) return;
  // Mientras dura la accion los botones quedan deshabilitados y el foco se cae al
  // documento. Se recuerda donde estaba para devolverlo al terminar.
  const focusId = document.activeElement && document.activeElement.id;
  state.busy = name;
  state.error = "";
  render();
  try {
    await action();
  } catch (error) {
    state.error = error instanceof ApiError ? error.message : "Error inesperado en la página: " + error.message;
    if (error instanceof ApiError && error.status === 401) state.needsKey = true;
    if (error instanceof ApiError && error.status === 404 && state.intake) {
      state.error += " Volvé al paso 1.";
    }
    say(state.error);
  } finally {
    state.busy = "";
    render();
    const target = focusId && document.getElementById(focusId);
    if (target && !target.disabled && document.activeElement === document.body) target.focus({ preventScroll: true });
  }
}

function resetSession() {
  clearTimeout(undoTimer);
  if (state.apoyoOpen && typeof closeApoyo === "function") closeApoyo(true);
  Object.assign(state, {
    intake: null, params: null, committedParams: null, plan: null, overrides: {}, selected: null, filter: "todas",
    showAllRows: false, decision: null, undoHot: false, undone: false, twinHash: "", sampleId: null, step: 1, error: "",
    pendingSample: null, draft: { sku: null, qty: "", reason: "" },
    inspectorLevel: 1, apoyoOpen: false, branch: null,
    intent: DEFAULT_INTENT, vista: null, vistaError: "", intentText: "", intentMiss: null, cardInputs: {},
  });
}

function intake(form, label) {
  return run("intake", async () => {
    try {
      const data = await call("/intake", { method: "POST", form });
      resetSession();
      if (form.get("sample")) state.sampleId = form.get("sample");
      state.intake = data;
      state.params = { ...data.defaults };
      state.step = 2;
      say("Planilla leída: " + label + ".");
    } finally {
      state.pendingSample = null;
    }
  });
}

function loadSample(sample) {
  const form = new FormData();
  form.set("sample", sample.id);
  state.pendingSample = sample.id;
  return intake(form, sample.title);
}

function loadFile(file) {
  if (!file) return null;
  if (state.mode === "snapshot") {
    state.error = "Sin servidor no se puede leer un archivo: elegí una muestra.";
    return render();
  }
  const form = new FormData();
  form.set("file", file);
  return intake(form, file.name);
}

function isPlanStale() {
  if (!state.plan || !state.committedParams || !state.params) return false;
  return DEFAULT_KEYS.some((key) => state.params[key] !== state.committedParams[key]);
}

function syncDraftForSku(sku, forceReset) {
  if (!state.plan || !sku) {
    state.draft = { sku: null, qty: "", reason: "" };
    return;
  }
  const line = state.plan.lines.find((item) => item.sku === sku);
  if (!line) {
    state.draft = { sku: null, qty: "", reason: "" };
    return;
  }
  if (forceReset || state.draft.sku !== line.sku) {
    state.draft = { sku: line.sku, qty: String(line.restock_qty), reason: line.reason || "" };
  }
}

function planBody(useCommitted) {
  const activeParams = useCommitted && state.committedParams ? state.committedParams : state.params;
  return { session: state.intake.session, ...activeParams, overrides: state.overrides };
}

async function refreshPlan(useCommitted) {
  const sentParams = useCommitted && state.committedParams ? { ...state.committedParams } : { ...state.params };
  state.plan = await call("/solve", { method: "POST", json: planBody(useCommitted) });
  state.committedParams = sentParams;
  const known = state.plan.lines.some((line) => line.sku === state.selected);
  if (!known) state.selected = state.plan.exceptions[0] || (state.plan.lines[0] && state.plan.lines[0].sku) || null;
  syncDraftForSku(state.selected, false);
}

// ---- vista por intencion (paso 3) ------------------------------------------------------

function vistaPath(extra) {
  return "/vista?" + new URLSearchParams({ session: state.intake.session, ...extra }).toString();
}

/** Lo tipeado para la tarjeta, solo si es un numero. El servidor valida el resto. */
function typedValues() {
  const typed = {};
  for (const key of TYPED_KEYS) {
    const value = state.cardInputs[key];
    if (typeof value === "number" && Number.isFinite(value)) typed[key] = String(value);
  }
  return typed;
}

async function refreshVista() {
  const data = await call(vistaPath({ intencion: state.intent, ...typedValues() }));
  state.vista = data;
  state.intents = data.intenciones;
}

/** Si la vista no carga, el paso 3 sigue: se muestra la bandeja y se dice por que. */
async function loadVista() {
  try {
    await refreshVista();
    state.vistaError = "";
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    state.vista = null;
    state.vistaError = error.message;
  }
}

const vistaHas = (tipo) => Boolean(state.vista && state.vista.bloques.some((block) => block.tipo === tipo));

function intentQuestion(id) {
  const found = state.intents.find((item) => item.id === id);
  return found ? found.pregunta : id;
}

function chooseIntent(id) {
  return run("vista", async () => {
    const before = { intent: state.intent, vista: state.vista };
    state.intent = id;
    state.intentMiss = null;
    try {
      await refreshVista();
    } catch (error) {
      Object.assign(state, before);
      throw error;
    }
    say("Vista: " + intentQuestion(id));
  });
}

/** Una frase se lee por reglas en el servidor. Si no coincide o empata, no elige: muestra candidatas. */
function readIntent() {
  const text = state.intentText.trim();
  if (!text) return null;
  return run("vista", async () => {
    const data = await call(vistaPath({ texto: text }));
    state.intents = data.intenciones;
    if (!data.elegida) {
      state.intentMiss = { motivo: data.motivo, candidatas: data.candidatas };
      say(data.motivo);
      return;
    }
    state.intent = data.elegida;
    state.intentMiss = null;
    state.vista = data;
    if (Object.keys(typedValues()).length) await refreshVista(); // con lo ya tipeado, la tarjeta no se pierde
    say("Vista: " + intentQuestion(data.elegida));
  });
}

function computeCard() {
  return run("card", async () => {
    await refreshVista();
    const block = state.vista.bloques.find((item) => item.tipo === "tarjeta_compra");
    say(block && block.tarjeta ? "Tarjeta de compra calculada." : "Todavía faltan datos para la tarjeta.");
  });
}

function solve() {
  return run("solve", async () => {
    await refreshPlan();
    await loadVista();
    state.step = 3;
    say("Plan calculado: " + state.plan.totals.n_restock + " líneas bajo su objetivo.");
  });
}

/** Guarda, cambia o quita el ajuste de una linea y recalcula. Si falla, el ajuste no queda. */
function adjust(sku, override) {
  return run("adjust", async () => {
    const before = state.overrides;
    const next = { ...before };
    if (override) next[sku] = override;
    else delete next[sku];
    state.overrides = next;
    try {
      await refreshPlan(true);
    } catch (error) {
      state.overrides = before;
      throw error;
    }
    syncDraftForSku(state.selected, true);
    if (vistaHas("tarjeta_compra")) await loadVista(); // el monto de la compra cambio con el ajuste
    say(override ? "Ajuste guardado para " + sku + "." : "La línea " + sku + " volvió al número del motor.");
  });
}

async function syncDecisionState() {
  if (state.mode === "snapshot" || !state.intake || !state.intake.session) return;
  try {
    const snap = await call("/session?" + new URLSearchParams({ session: state.intake.session }).toString());
    if (!snap || !snap.decision) return;
    if (snap.plan) {
      const serverParams = {};
      for (const key of DEFAULT_KEYS) {
        if (snap.plan[key] !== undefined) serverParams[key] = snap.plan[key];
      }
      state.committedParams = { ...serverParams };
      state.params = { ...serverParams };
      state.overrides = { ...(snap.plan.overrides || {}) };
    }
    if (snap.decision.state === "aprobado") {
      const writes = state.plan && state.plan.changeset ? state.plan.changeset.writes.length : 0;
      state.decision = { ...snap.decision, writes: snap.decision.writes != null ? snap.decision.writes : writes };
      state.undone = false;
    } else if (snap.decision.state === "deshecho") {
      clearTimeout(undoTimer);
      state.decision = null;
      state.undoHot = false;
      state.undone = true;
    } else {
      state.decision = null;
      state.undone = false;
    }
  } catch (err) {
    // Si la resincronizacion no responde, se preserva el mensaje original del fallo.
  }
}

function approve() {
  return run("approve", async () => {
    const changeset = state.plan.changeset;
    try {
      state.decision = await call("/approve-t2", {
        method: "POST",
        json: { session: state.intake.session, changeset_key: changeset.key, content_hash: changeset.content_hash,
                approved_by: state.signer.trim() || "operador" },
      });
    } catch (error) {
      if (error instanceof ApiError && (error.status === 503 || error.status === 409)) {
        await syncDecisionState();
      }
      throw error;
    }
    state.undone = false;
    state.undoHot = true;
    clearTimeout(undoTimer);
    undoTimer = setTimeout(() => {
      state.undoHot = false;
      render();
    }, UNDO_HIGHLIGHT_MS);
    say("Plan aplicado en la copia de trabajo. Podés deshacerlo.");
  });
}

function undo() {
  return run("undo", async () => {
    try {
      await call("/rollback", { method: "POST", json: { session: state.intake.session } });
    } catch (error) {
      if (error instanceof ApiError && (error.status === 503 || error.status === 409)) {
        await syncDecisionState();
        if (!state.decision && state.undone) await refreshPlan(true);
      }
      throw error;
    }
    clearTimeout(undoTimer);
    state.decision = null;
    state.undoHot = false;
    state.undone = true;
    await refreshPlan(true);
    if (vistaHas("tarjeta_compra")) await loadVista();
    say("Plan deshecho: la copia de trabajo volvió a como estaba.");
  });
}

/** El nombre que manda el servidor. Con acentos llega como filename*=utf-8''... (RFC 5987). */
function downloadName(disposition) {
  const encoded = /filename\*=utf-8''([^;]+)/i.exec(disposition);
  if (encoded) {
    try {
      return decodeURIComponent(encoded[1]);
    } catch (error) {
      return "narvi.xlsx"; // secuencia mal codificada: un nombre fijo antes que uno roto
    }
  }
  const plain = /filename="([^"]+)"/.exec(disposition);
  return plain ? plain[1] : "narvi.xlsx";
}

function download(variant) {
  return run("download-" + variant, async () => {
    if (state.mode === "snapshot") throw new ApiError(0, "Sin servidor no se genera el archivo.");
    const query = new URLSearchParams({ session: state.intake.session, variant });
    const response = await server("/export-twin?" + query.toString());
    const name = downloadName(response.headers.get("content-disposition") || "");
    const link = h("a", { href: URL.createObjectURL(await response.blob()), download: name });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    if (variant === "gemelo") state.twinHash = response.headers.get("x-narvi-sha256") || "";
    say("Archivo descargado.");
  });
}

function goTo(step) {
  if (step > maxStep()) return;
  state.step = step;
  state.error = "";
  render();
  window.scrollTo({ top: 0 });
}

function maxStep() {
  if (!state.intake) return 1;
  return state.plan ? 4 : 2;
}

function enterSnapshot() {
  state.mode = "snapshot";
  state.samples = snapshot.samples.samples;
  state.signing = snapshot.samples.signing;
  state.limits = snapshot.samples.limits;
}

async function connect() {
  const timeout = new Promise((_, reject) => setTimeout(() => reject(new ApiError(0, "sin respuesta")), BOOT_TIMEOUT_MS));
  const data = await Promise.race([server("/samples").then((response) => response.json()), timeout]);
  state.mode = "server";
  state.needsKey = false;
  state.samples = data.samples;
  state.signing = data.signing;
  state.limits = data.limits;
}

async function boot() {
  if (location.protocol === "file:" && snapshot) {
    enterSnapshot();
    return render();
  }
  try {
    await connect();
  } catch (error) {
    const status = error instanceof ApiError ? error.status : 0;
    // Solo se cae a la corrida congelada si no hay cockpit del otro lado (sin
    // respuesta, o un servidor que no tiene estas direcciones). Un servidor que
    // contesta con otro error tiene un problema, y taparlo con datos viejos lo esconderia.
    if (status === 401) state.needsKey = true;
    else if (snapshot && (status === 0 || status === 404)) enterSnapshot();
    else state.error = status ? error.message : "No hay servidor del cockpit y este archivo no trae una corrida congelada.";
  }
  return render();
}

function setInspectorLevel(level) {
  const next = Math.max(1, Math.min(3, Number(level) || 1));
  if (state.inspectorLevel === next) return;
  state.inspectorLevel = next;
  render();
}

function choosePath(sku, pathEntry) {
  if (!pathEntry) return null;
  if (pathEntry.kind === "rama") {
    openApoyo();
    startBranch();
    return null;
  }
  if (pathEntry.override === null || pathEntry.override === undefined) return adjust(sku, null);
  const reason = (state.draft.sku === sku ? state.draft.reason : "") || pathEntry.override.reason || "";
  return adjust(sku, { qty: pathEntry.override.qty, reason: reason.trim() });
}

function openApoyo() {
  const root = $("#apoyo-root");
  const toggle = $("#apoyo-toggle");
  const drawer = $("#apoyo-drawer");
  if (!root || !toggle || !drawer) return;
  state.apoyoOpen = true;
  root.setAttribute("data-apoyo", "abierto");
  drawer.hidden = false;
  toggle.setAttribute("aria-expanded", "true");
  if (typeof renderApoyo === "function") renderApoyo();
  const focusTarget = document.getElementById("apoyo-close") || document.getElementById("apoyo-title");
  if (focusTarget) focusTarget.focus({ preventScroll: true });
  toggle.hidden = true;
}

function closeApoyo(silent) {
  const root = $("#apoyo-root");
  const toggle = $("#apoyo-toggle");
  const drawer = $("#apoyo-drawer");
  if (!root || !toggle || !drawer) return;
  state.apoyoOpen = false;
  toggle.hidden = false;
  root.setAttribute("data-apoyo", "cerrado");
  toggle.setAttribute("aria-expanded", "false");
  if (!silent && document.activeElement && drawer.contains(document.activeElement)) {
    toggle.focus({ preventScroll: true });
  }
  drawer.hidden = true;
}

function startBranch() {
  if (!state.plan || !state.intake) return;
  state.branch = {
    params: { ...(state.committedParams || state.params) },
    overrides: { ...state.overrides },
    plan: null,
    error: "",
  };
  render();
  if (typeof renderApoyo === "function") renderApoyo();
  say("Rama aislada abierta: simulá sin alterar la sesión base.");
}

function runBranchSimulation() {
  if (!state.branch || !state.intake) return null;
  return run("simulate", async () => {
    state.branch.error = "";
    try {
      state.branch.plan = await call("/simulate", {
        method: "POST",
        json: {
          session: state.intake.session,
          ...state.branch.params,
          overrides: state.branch.overrides,
        },
      });
      say("Simulación en rama aislada lista.");
    } catch (error) {
      state.branch.error = error instanceof ApiError ? error.message : String(error.message || error);
      throw error;
    }
  });
}

function exitBranch() {
  state.branch = null;
  render();
  if (typeof renderApoyo === "function") renderApoyo();
  say("Volviste a la sesión base sin cambios.");
}

function useKey(key) {
  state.apiKey = key.trim();
  return run("key", connect);
}
