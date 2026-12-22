/* Vista Plataforma: Narvi y sus módulos, el retraso de cada dato y lo que Gobernanza hace
   en la pantalla. La composición (tarjeta grande con serie viva, consola, anillos, barras y
   franja de piezas con borde que sigue al puntero) parte del Tech Stack Bento de themeocean
   (21st.dev), rehecha desde su descripción pública: no es su código. */
window.PLATAFORMA = (function () {
  "use strict";
  var U = window.NU, N = window.NARVI, C = N.C;
  var $ = U.$, el = U.el;
  var bitacora = [], MAX_LINEAS = 60;

  // ---------- consola: lo que hizo la corrida y lo que hace Gobernanza ----------
  function anotar(tipo, texto) {
    // La misma línea dos veces seguidas se cuenta, no se repite.
    var ult = bitacora[bitacora.length - 1];
    if (ult && ult.t === tipo && ult.base === texto) {
      ult.n = (ult.n || 1) + 1;
      ult.txt = texto + " (×" + ult.n + ")";
    } else bitacora.push({ t: tipo, txt: texto, base: texto });
    if (bitacora.length > MAX_LINEAS) bitacora.shift();
    pintarConsola();
  }
  function pintarConsola() {
    var caja = $("#consola");
    if (!caja) return;
    caja.textContent = "";
    bitacora.forEach(function (l) {
      var p = el("p", "cl cl--" + l.t);
      p.appendChild(el("span", "cl-s", l.t === "ok" ? "✓" : l.t === "cmd" ? "$" : "›"));
      p.appendChild(el("span", null, l.txt));
      caja.appendChild(p);
    });
    caja.scrollTop = caja.scrollHeight;
  }
  (function sembrar() {
    var p = C.procedencia, m = p.mundo, planes = Object.keys(p.replanificaciones);
    var bien = planes.filter(function (k) { return p.replanificaciones[k] === "ok"; }).length;
    bitacora.push({ t: "cmd", txt: N.etiqueta + " del módulo de inventario" });
    bitacora.push({ t: "ok", txt: N.m5 ? "demanda real de M5: " + m.skus + " productos de la tienda " + N.m5.tienda + " × " + m.semanas + " semanas; el resto, simulado con semilla " + m.semilla
      : "mundo simulado: " + m.skus + " SKU × " + m.semanas + " semanas, semilla " + m.semilla });
    bitacora.push({ t: "ok", txt: bien + " de " + planes.length + " replanificaciones bien" });
    bitacora.push({ t: "ok", txt: N.alertas.length + " alertas, " + C.registros.length + " ruteadas a " + N.niveles.filter(function (x) { return x.total; }).map(function (x) { return x.k; }).join(", ") });
    bitacora.push({ t: p.kern_intacto ? "ok" : "info", txt: p.kern_intacto ? "repo del motor sin cambios" : "el repo del motor cambió: revisar" });
    bitacora.push({ t: "info", txt: N.modulos.length + " módulos en el catálogo, " + N.modulos.filter(function (x) { return x.conectado; }).length + " con datos acá" });
    if (N.limitesGobernanza && N.limitesGobernanza.resumen && N.limitesGobernanza.resumen.total_eventos) {
      var lr = N.limitesGobernanza.resumen;
      bitacora.push({ t: lr.alertas_activas ? "info" : "ok", txt: "límites de gobernanza: " + (lr.workflows_degradados || 0) +
        " degradaciones, " + ((lr.turnos_saturados || 0) + (lr.turnos_frenados || 0)) + " turnos con freno, " +
        (lr.candados_activos || 0) + " candados activos (" + (lr.sobrescrituras_bloqueadas || 0) + " sobrescrituras bloqueadas)" });
    }
    bitacora.push({ t: "cmd", txt: "Gobernanza lista: pedile que abra, busque o cruce" });
  })();

  function tarjeta(cls) { return el("section", "gd-card" + (cls ? " " + cls : "")); }
  function chip(st, texto) { var c = el("span", "gd-status", texto); if (st) c.dataset.st = st; return c; }
  function recorte(arr, n) { return arr.slice(-n); }

  // ---------- retraso del dato ----------
  function tRetraso(periodo) {
    var t = tarjeta("plat-retraso"), r = N.retraso;
    var h = el("div", "panel-h");
    h.appendChild(el("h2", null, "Retraso del dato"));
    h.appendChild(chip("", "reloj simulado"));
    t.appendChild(h);
    var hero = el("div", "plat-hero");
    hero.appendChild(el("span", "fig", String(r.maximo)));
    var hm = el("div", "plat-hero-m");
    hm.appendChild(el("span", "plat-u", "sem. la fuente más vieja"));
    var tarde = N.enCamino.filter(function (x) { return x.vencido_semanas; }).length;
    hm.appendChild(el("span", "plat-s", r.sinDato.length + (r.sinDato.length === 1 ? " fuente sin dato" : " fuentes sin dato") + " · " +
      tarde + (tarde === 1 ? " pedido pasó" : " pedidos pasaron") + " su fecha prometida"));
    hero.appendChild(hm);
    t.appendChild(hero);
    var plot = el("div", "plat-plot");
    plot.id = "plat-plot";
    plot.tabIndex = 0;
    plot.setAttribute("role", "img");
    t.appendChild(plot);
    var ul = el("ul", "plat-fuentes");
    r.fuentes.forEach(function (f) {
      var li = el("li"), i = el("i");
      i.dataset.st = f.st;
      li.appendChild(i);
      li.appendChild(el("span", "pf-n", f.nombre));
      li.appendChild(el("span", "pf-v", f.retraso == null ? "sin dato" : f.retraso === 0 ? "al día" : f.retraso + " sem."));
      li.title = (f.semana ? "Último dato: " + f.semana + ". " : "") + f.nota;
      ul.appendChild(li);
    });
    t.appendChild(ul);
    var ac = el("div", "acciones");
    var b = el("button", "gd-btn gd-btn--s", "Ver datos y entregas");
    b.type = "button";
    b.addEventListener("click", function () { window.VENTANAS.retraso(); anotar("ok", "ventana: retraso de datos y entregas"); });
    ac.appendChild(b);
    t.appendChild(ac);
    return t;
  }
  // Edad del plan del motor, semana a semana: sube uno por semana y vuelve a cero al replanificar.
  function pintarEdad(periodo) {
    var plot = $("#plat-plot");
    if (!plot) return;
    plot.textContent = "";
    var ys = recorte(N.retraso.edadPlan, periodo), xs = recorte(N.semanas, periodo), n = ys.length;
    var W = plot.clientWidth || 360, H = plot.clientHeight || 120;
    var x0 = 8, x1 = W - 8, y0 = 12, y1 = H - 20, tope = Math.max(3, Math.max.apply(null, ys.map(function (v) { return v || 0; })));
    function X(i) { return x0 + (x1 - x0) * i / n; }
    function Y(v) { return y1 - (y1 - y0) * (v || 0) / tope; }
    var raiz = U.svg("svg", { viewBox: "0 0 " + W + " " + H, "aria-hidden": "true" });
    var defs = U.svg("defs", {}), gr = U.svg("linearGradient", { id: "edadg", x1: 0, y1: 0, x2: 0, y2: 1 });
    [[0, 0.42], [1, 0.02]].forEach(function (s) { var st = U.svg("stop", { offset: s[0], "stop-opacity": s[1] }); st.style.stopColor = "var(--note)"; gr.appendChild(st); });
    defs.appendChild(gr);
    raiz.appendChild(defs);
    for (var g = 0; g <= tope; g++) raiz.appendChild(U.svg("line", { "class": "plat-grid", x1: x0, x2: x1, y1: Math.round(Y(g)) + 0.5, y2: Math.round(Y(g)) + 0.5 }));
    // escalones: el relleno baja hasta el eje; el trazo solo recorre los escalones
    var d = "M" + X(0).toFixed(1) + "," + y1, linea = "";
    for (var i = 0; i < n; i++) {
      var yy = Y(ys[i]).toFixed(1), xf = X(i + 1).toFixed(1);
      d += "V" + yy + "H" + xf;
      linea += (i ? "V" + yy : "M" + X(0).toFixed(1) + "," + yy) + "H" + xf;
    }
    var area = U.svg("path", { d: d + "V" + y1 + "Z", fill: "url(#edadg)" });
    var trazo = U.svg("path", { d: linea, fill: "none", "stroke-width": 2, "stroke-linejoin": "round" });
    trazo.style.stroke = "var(--note)";
    raiz.appendChild(area);
    raiz.appendChild(trazo);
    [[x0, xs[0], "start"], [x1, xs[n - 1], "end"]].forEach(function (e) {
      var tx = U.svg("text", { "class": "plat-eje", x: e[0], y: H - 5, "text-anchor": e[2] });
      tx.textContent = e[1];
      raiz.appendChild(tx);
    });
    var cruz = U.svg("line", { "class": "pk-cruz", y1: y0, y2: y1, visibility: "hidden" });
    raiz.appendChild(cruz);
    plot.appendChild(raiz);
    plot.setAttribute("aria-label", "Edad del plan del motor por semana, de " + xs[0] + " a " + xs[n - 1] + ": sube una semana por semana y vuelve a cero al replanificar. Hoy tiene " + (ys[n - 1] == null ? "sin plan" : ys[n - 1] + " semanas") + ".");
    var foco = -1;
    function ver(i) {
      if (i < 0) { foco = -1; cruz.setAttribute("visibility", "hidden"); U.tipHide(); return; }
      foco = i = U.clamp(i, 0, n - 1);
      var x = (X(i) + X(i + 1)) / 2, r = plot.getBoundingClientRect();
      cruz.setAttribute("x1", x);
      cruz.setAttribute("x2", x);
      cruz.setAttribute("visibility", "visible");
      U.tipShow(r.left + x, r.top + Y(ys[i]), function (caja) {
        caja.appendChild(el("div", "tv", ys[i] == null ? "sin plan todavía" : ys[i] === 0 ? "plan nuevo" : "plan de hace " + ys[i] + " sem."));
        caja.appendChild(el("div", null, xs[i] + " · pronóstico y punto de reorden"));
      });
    }
    plot.onpointermove = function (e) { var r = plot.getBoundingClientRect(); ver(Math.floor((e.clientX - r.left - x0) / (x1 - x0) * n)); };
    plot.onpointerleave = function () { ver(-1); };
    plot.onkeydown = function (e) {
      if (e.key === "ArrowLeft" || e.key === "ArrowRight") { e.preventDefault(); ver((foco < 0 ? n - 1 : foco) + (e.key === "ArrowLeft" ? -1 : 1)); }
      else if (e.key === "Escape") ver(-1);
    };
    plot.onblur = function () { ver(-1); };
  }

  // ---------- consola ----------
  function tConsola() {
    var t = tarjeta("plat-log");
    var h = el("div", "panel-h");
    h.appendChild(el("h2", null, "Gobernanza en la pantalla"));
    var luces = el("span", "cl-luces");
    luces.setAttribute("aria-hidden", "true");
    luces.appendChild(el("i"));
    luces.appendChild(el("i"));
    luces.appendChild(el("i"));
    h.appendChild(luces);
    t.appendChild(h);
    t.appendChild(el("p", "sub", "Cada pestaña que mueve, ventana que abre y cruce que hace queda escrito acá."));
    var caja = el("div", "consola");
    caja.id = "consola";
    caja.setAttribute("role", "log");
    caja.setAttribute("aria-label", "Acciones de Gobernanza");
    caja.tabIndex = 0;
    t.appendChild(caja);
    return t;
  }

  // ---------- salud de la corrida: cuatro proporciones ----------
  function tSalud() {
    var t = tarjeta("plat-salud"), p = C.procedencia.replanificaciones, planes = Object.keys(p);
    var stock = N.alertas.filter(function (v) { return !v.esPron; });
    var ms = [
      { k: "Planes", a: planes.filter(function (x) { return p[x] === "ok"; }).length, b: planes.length, que: "replanificaciones bien", ir: function () { window.VISTAS.ir("procedencia"); } },
      { k: "Ruteo", a: C.ruteo.filter(function (x) { return x.estado === "ok"; }).length, b: C.ruteo.length, que: "alertas con herramienta y nivel", ir: function () { window.VISTAS.ir("registro"); } },
      { k: "Firmadas", a: C.registros.filter(function (x) { return x.estado === "acknowledged" || x.estado === "applied"; }).length, b: C.registros.length, que: "propuestas firmadas", ir: function () { window.VISTAS.ir("registro"); } },
      { k: "Neteadas", a: stock.filter(function (v) { return !v.sinNetear; }).length, b: stock.length, que: "alertas de stock que descuentan lo que viene en camino", ir: function () { window.VENTANAS.cruce(); } }
    ];
    t.appendChild(el("h2", null, "Salud de la corrida"));
    var fila = el("div", "anillos");
    ms.forEach(function (m) {
      var v = m.b ? m.a / m.b : 0, pct = Math.round(v * 100), st = pct >= 90 ? "ok" : pct >= 50 ? "note" : "alert";
      var b = el("button", "anillo");
      b.type = "button";
      b.setAttribute("aria-label", m.k + ": " + m.a + " de " + m.b + " " + m.que + ".");
      b.title = m.a + " de " + m.b + " " + m.que;
      var r = 21, c = 2 * Math.PI * r;
      var s = U.svg("svg", { viewBox: "0 0 52 52", "aria-hidden": "true" });
      var pista = U.svg("circle", { cx: 26, cy: 26, r: r, fill: "none", "stroke-width": 5, opacity: 0.2 });
      pista.style.stroke = "var(--" + st + ")";
      s.appendChild(pista);
      if (pct > 0) {
        var arco = U.svg("circle", { cx: 26, cy: 26, r: r, fill: "none", "stroke-width": 5, "stroke-linecap": "round", transform: "rotate(-90 26 26)", "stroke-dasharray": (c * v).toFixed(1) + " " + c.toFixed(1) });
        arco.style.stroke = "var(--" + st + ")";
        s.appendChild(arco);
      }
      var tx = U.svg("text", { x: 26, y: 27, "text-anchor": "middle", "dominant-baseline": "middle", "class": "anillo-n" });
      tx.textContent = String(pct);
      s.appendChild(tx);
      b.appendChild(s);
      b.appendChild(el("span", "anillo-k", m.k));
      b.addEventListener("click", m.ir);
      fila.appendChild(b);
    });
    t.appendChild(fila);
    return t;
  }

  // ---------- alertas abiertas ----------
  function tAlertas() {
    var t = tarjeta("plat-alertas");
    var h = el("div", "panel-h");
    h.appendChild(el("h2", null, "Alertas abiertas"));
    h.appendChild(chip("", "semana " + N.ultimaSemana.slice(1)));
    t.appendChild(h);
    t.appendChild(el("span", "fig plat-n", String(N.alertas.length)));
    var bs = el("div", "minibarras");
    bs.id = "minibarras";
    t.appendChild(bs);
    return t;
  }
  function pintarMini(periodo) {
    var bs = $("#minibarras");
    if (!bs) return;
    bs.textContent = "";
    var datos = recorte(N.porSemana, periodo), mx = 1;
    datos.forEach(function (w) { mx = Math.max(mx, w.alta + w.media + w.baja); });
    bs.setAttribute("role", "img");
    bs.setAttribute("aria-label", "Alertas de stock por semana, de " + datos[0].semana + " a " + datos[datos.length - 1].semana + ".");
    datos.forEach(function (w, i) {
      var b = el("i"), tot = w.alta + w.media + w.baja;
      b.style.height = Math.max(4, Math.round(tot / mx * 100)) + "%";
      if (i === datos.length - 1) b.className = "hoy";
      b.title = w.semana + ": " + tot;
      bs.appendChild(b);
    });
  }

  // ---------- módulos de Narvi (Opción A: puerta única + 4 capacidades) ----------
  function tModulos() {
    var t = tarjeta("plat-mods");
    var h = el("div", "panel-h");
    var hl = el("div");
    var portada = N.portada && Array.isArray(N.portada.capacidades) && N.portada.capacidades.length ? N.portada : null;
    hl.appendChild(el("h2", null, portada ? "Narvi · Puerta única y cuatro capacidades" : "Módulos de Narvi"));
    h.appendChild(hl);
    h.appendChild(chip("", "catálogo " + N.CAT.commit));
    t.appendChild(h);
    var desc = el("p", "mod-desc");
    desc.id = "mod-desc";
    function decir(m) {
      desc.textContent = "";
      if (!m) { desc.textContent = "Pasá por una pieza para ver qué hace; tocá para abrir su ficha."; return; }
      desc.appendChild(el("b", null, m.nombre + (m.funcion ? " · " + m.funcion : "")));
      desc.appendChild(document.createTextNode(": " + (m.paraQue.length > 150 ? m.paraQue.slice(0, 148).replace(/\s+\S*$/, "") + "…" : m.paraQue)));
    }
    function crearBoton(m) {
      var b = el("button", "mod");
      b.type = "button";
      b.dataset.con = m.conectado ? "1" : "0";
      var ic = el("span", "mod-i");
      ic.appendChild(U.glifo(m.i));
      b.appendChild(ic);
      b.appendChild(el("span", "mod-n", m.nombre));
      b.appendChild(el("span", "mod-e", m.conectado ? "con datos" : m.palabra));
      b.setAttribute("aria-label", m.nombre + (m.funcion ? ", " + m.funcion : "") + ". Estado: " + m.palabra + (m.conectado ? ", con datos en esta pantalla" : ", sin conectar todavía") + ". Abrir su ficha.");
      b.addEventListener("pointerenter", function () { decir(m); });
      b.addEventListener("focus", function () { decir(m); });
      // La consola anota lo que hace Gobernanza; abrir un módulo con un clic es de la persona y no se anota.
      b.addEventListener("click", function () { window.VENTANAS.modulo(m); });
      b.addEventListener("pointermove", function (e) {
        var r = b.getBoundingClientRect();
        b.style.setProperty("--mx", (e.clientX - r.left) + "px");
        b.style.setProperty("--my", (e.clientY - r.top) + "px");
      });
      return b;
    }

    if (portada) {
      var porNombre = {};
      N.modulos.forEach(function (m) { porNombre[m.nombre] = m; });
      var grid = el("div", "cap-grid");
      portada.capacidades.forEach(function (cap, idx) {
        var card = el("div", "cap-card");
        var ch = el("div", "cap-h");
        ch.appendChild(el("span", "cap-t", cap.titulo));
        ch.appendChild(chip("", "Capacidad " + (idx + 1)));
        card.appendChild(ch);
        var mods = el("div", "cap-mods");
        (cap.modulos || []).forEach(function (nombre) {
          if (porNombre[nombre]) mods.appendChild(crearBoton(porNombre[nombre]));
        });
        card.appendChild(mods);
        grid.appendChild(card);
      });
      t.appendChild(grid);

      var grupos = [
        { titulo: "Infraestructura interna oculta", nombres: portada.plumbing_oculto || [] },
        { titulo: "Hoja de ruta sin código", nombres: portada.roadmap_spec || [] },
        { titulo: "Vertical independiente", nombres: portada.vertical_aparte || [] }
      ].filter(function (g) { return g.nombres.some(function (n) { return !!porNombre[n]; }); });
      if (grupos.length) {
        var det = el("details", "plat-aparte");
        det.appendChild(el("summary", null, "Infraestructura interna, hoja de ruta y vertical aparte"));
        var wrap = el("div", "plat-aparte-c");
        grupos.forEach(function (gr) {
          var gbox = el("div", "plat-aparte-g");
          gbox.appendChild(el("span", "plat-aparte-k", gr.titulo));
          var gm = el("div", "cap-mods");
          gr.nombres.forEach(function (nombre) {
            if (porNombre[nombre]) gm.appendChild(crearBoton(porNombre[nombre]));
          });
          gbox.appendChild(gm);
          wrap.appendChild(gbox);
        });
        det.appendChild(wrap);
        t.appendChild(det);
      }
      t.addEventListener("pointerleave", function () { decir(null); });
    } else {
      var g = el("div", "mods");
      N.modulos.forEach(function (m) { g.appendChild(crearBoton(m)); });
      g.addEventListener("pointerleave", function () { decir(null); });
      t.appendChild(g);
    }
    decir(null);
    t.appendChild(desc);
    return t;
  }

  // ---------- flota de agentes y controles (Regla 7 · event-envelope/1) ----------
  function tFlotaAgentes() {
    var t = tarjeta("plat-flota"), flota = N.flotaAgentes || [], ctrl = N.vigilanciaControles || null;
    var h = el("div", "panel-h");
    h.appendChild(el("h2", null, "Flota de agentes y controles"));
    h.appendChild(chip(flota.some(function (f) { return f.alerta; }) ? "alert" : "ok", "Regla 7 · event-envelope/1"));
    t.appendChild(h);
    if (!flota.length) {
      t.appendChild(el("p", "sub", "Sin sobres de flota de agentes en esta foto verificada."));
      return t;
    }
    var ul = el("ul", "flota-lista");
    flota.forEach(function (f) {
      var li = el("li", "flota-row");
      li.appendChild(el("b", null, f.agent_id + " (" + f.productor + ")"));
      li.appendChild(el("span", null, f.propuestas + " prop. · acept. " + Math.round(f.aceptacion_bps / 100) +
        " % · override " + Math.round(f.override_bps / 100) + " % · rev. " + Math.round(f.reversion_bps / 100) +
        " % · " + f.tokens + " tok · " + f.latencia_media_ms + " ms"));
      li.appendChild(chip(f.alerta || f.presupuesto_excedido ? "alert" : "ok",
        f.presupuesto_excedido ? "tope superado" : f.alerta ? "revisar" : "en banda"));
      ul.appendChild(li);
    });
    t.appendChild(ul);
    if (ctrl) {
      var bar = el("div", "flota-ctrl");
      if (ctrl.irb12_score != null) bar.appendChild(chip(ctrl.irb12_score <= 50 ? "ok" : ctrl.irb12_score <= 70 ? "note" : "alert", "IRB-12: " + ctrl.irb12_score));
      bar.appendChild(chip(ctrl.canarios_perdidos ? "alert" : "ok", "Canarios: " + Math.round(ctrl.canarios_tasa_bps / 100) + " % (" + ctrl.canarios_perdidos + " perd.)"));
      if (ctrl.captura_min_bps != null) bar.appendChild(chip(ctrl.captura_min_bps >= 8000 ? "ok" : "note", "Captura mín.: " + Math.round(ctrl.captura_min_bps / 100) + " %"));
      bar.appendChild(chip("ok", "PDF hostiles bloqueados: " + ctrl.docs_bloqueados));
      bar.appendChild(chip(ctrl.pausas_cobranza ? "note" : "ok", "Pausas cobranza: " + ctrl.pausas_cobranza));
      t.appendChild(bar);
    }
    return t;
  }

  // ---------- límites de gobernanza en vivo (despliegue L0-L5, carga por turno y candados) ----------
  var PELDANOS = ["L0 · Sin mapear", "L1 · Sin IA", "L2 · Tarea asistida", "L3 · Flujo asistido", "L4 · Supervisado", "L5 · Solo excepciones"];
  var MOTIVOS_GOV = {
    pending_t2_saturation_threshold: "cola T2 en saturación",
    ttl_expiry_saturation_threshold: "vencimientos en saturación",
    pending_t2_above_budget: "cola T2 sobre presupuesto",
    hourly_review_rate_above_budget: "ritmo horario sobre presupuesto",
    ttl_expiry_rate_above_budget: "vencimientos sobre presupuesto",
    after_hours_share_above_budget: "derrame fuera de horario",
    deployment_at_max_allowed_level: "en el máximo permitido",
    deployment_l5_not_permitted: "L5 no habilitado",
    deployment_promotion_requires_signature: "ascenso requiere firma",
    deployment_insufficient_clean_cycles: "ciclos limpios insuficientes",
    deployment_unwind_rate_exceeded: "tasa de reversión excedida",
    unwind_rate_exceeded: "tasa de reversión excedida",
    deployment_level_blocks_write: "peldaño bloquea escritura externa",
    deployment_level_capped_to_t2: "peldaño limita a T2",
    unwind_spike: "alza de reversiones",
    canary_miss: "canario perdido",
    clean_cycles_verified: "ciclos limpios verificados",
    floor_stock_discrepancy: "discrepancia de stock en piso",
    supplier_lead_time_hold: "retención por plazo del proveedor",
    manual_override: "criterio manual humano",
    human_override: "criterio humano fijado",
    dispute_hold: "retención por disputa",
    supplier_exception: "excepción de proveedor"
  };
  var TURNO_NOMBRE = { day: "día", night: "noche" };
  function entero(v, def) {
    if (typeof v === "boolean" || v == null || v === "") return def == null ? 0 : def;
    var n = Number(v);
    return isFinite(n) ? Math.trunc(n) : (def == null ? 0 : def);
  }
  function bpsTexto(bps) {
    var v = Math.max(0, entero(bps, 0));
    var ent = Math.floor(v / 100), dec = v % 100;
    var pct = dec ? ent + "," + (dec < 10 ? "0" + dec : String(dec)) : String(ent);
    return pct + " % (" + U.num(v, 0) + " bps)";
  }
  function motivoGov(cod) {
    var c = String(cod || "").trim();
    if (!c) return "sin motivo";
    return MOTIVOS_GOV[c] || c.replace(/_/g, " ");
  }
  function formatearFechaUtc(iso, epoch) {
    var s = String(iso || "").trim();
    if (!s && epoch != null && isFinite(Number(epoch)) && Number(epoch) > 0) {
      var d = new Date(Math.trunc(Number(epoch)) * 1000);
      if (!isNaN(d.getTime())) s = d.toISOString();
    }
    if (!s) return "sin vencimiento";
    var f = new Date(s);
    if (isNaN(f.getTime())) return s;
    return f.toLocaleString("es-CL", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "UTC" }) + " UTC";
  }
  function subPanelGov(clave, titulo, badgeSt, badgeTxt, nota) {
    var p = el("section", "gov-panel");
    p.dataset.gov = clave;
    var h = el("div", "gov-panel-h");
    h.appendChild(el("h3", null, titulo));
    h.appendChild(chip(badgeSt, badgeTxt));
    p.appendChild(h);
    if (nota) p.appendChild(el("p", "gov-nota", nota));
    return p;
  }
  function tGovDespliegue(lista) {
    var hayDeg = lista.some(function (w) { return w.accion === "demoted"; });
    var hayTope = lista.some(function (w) { return w.topado; });
    var p = subPanelGov("despliegue", "Nivel de despliegue (L0–L5)",
      hayDeg ? "alert" : hayTope ? "note" : "ok",
      hayDeg ? "degradación activa" : hayTope ? "tope activo" : lista.length ? "en banda" : "sin datos",
      "Peldaño actual frente al techo L0–L5 por flujo.");
    if (!lista.length) {
      p.appendChild(el("p", "gov-nota", "Sin sobres de nivel de despliegue en esta foto verificada."));
      return p;
    }
    var ul = el("ul", "gov-lista");
    lista.forEach(function (w) {
      var actual = U.clamp(entero(w.peldano_actual, 0), 0, 5);
      var maximo = U.clamp(entero(w.peldano_maximo, 0), 0, 5);
      var st = w.accion === "demoted" ? "alert" : w.topado ? "note" : "ok";
      var li = el("li", "gov-item");
      li.dataset.st = st;
      var top = el("div", "gov-item-top");
      top.appendChild(el("b", null, w.workflow_id + " (" + (w.productor || "kern") + ")"));
      top.appendChild(chip(st, w.accion === "demoted" ? "Degradado" : w.accion === "capped" ? "Topado" : "Ascendido"));
      li.appendChild(top);
      var rungs = el("div", "gov-rungs");
      rungs.setAttribute("aria-label", "Peldaños L0 a L5: actual L" + actual + ", máximo L" + maximo);
      for (var i = 0; i <= 5; i++) {
        var r = el("span", "gov-rung", "L" + i);
        if (i === actual) r.dataset.estado = w.accion === "demoted" ? "degradado" : "actual";
        else if (i < actual) r.dataset.estado = "activo";
        else if (i <= maximo) r.dataset.estado = "tope";
        else r.dataset.estado = "bloqueado";
        rungs.appendChild(r);
      }
      li.appendChild(rungs);
      li.appendChild(el("div", "gov-meta",
        "Actual: " + PELDANOS[actual] + " · Máx.: L" + maximo +
        " · Degradaciones: " + U.num(entero(w.degradaciones, 0), 0) +
        " · Topes: " + U.num(entero(w.topes, 0), 0) +
        " · Motivo: " + motivoGov(w.motivo)));
      ul.appendChild(li);
    });
    p.appendChild(ul);
    return p;
  }
  function tGovTurnos(lista) {
    var haySat = lista.some(function (t) { return t.estado === "SATURATED_PAUSE"; });
    var hayFreno = lista.some(function (t) { return t.estado === "THROTTLED_DIGEST"; });
    var p = subPanelGov("turnos", "Carga por turno (solo turno)",
      haySat ? "alert" : hayFreno ? "note" : "ok",
      haySat ? "SATURATED_PAUSE" : hayFreno ? "THROTTLED_DIGEST" : lista.length ? "normal" : "sin datos",
      "Agregado por clase y turno · nunca por persona (BetrVG §87).");
    if (!lista.length) {
      p.appendChild(el("p", "gov-nota", "Sin sobres de carga por turno en esta foto verificada."));
      return p;
    }
    var ul = el("ul", "gov-lista");
    lista.forEach(function (t) {
      var st = t.estado === "SATURATED_PAUSE" ? "alert" : t.estado === "THROTTLED_DIGEST" ? "note" : "ok";
      var li = el("li", "gov-item");
      li.dataset.st = st;
      var top = el("div", "gov-item-top");
      top.appendChild(el("b", null, t.workflow_class + " · turno " + (TURNO_NOMBRE[t.shift_id] || t.shift_id)));
      top.appendChild(chip(st, t.estado === "SATURATED_PAUSE" ? "SATURATED_PAUSE · Pausa"
        : t.estado === "THROTTLED_DIGEST" ? "THROTTLED_DIGEST · Digesto" : "Normal"));
      li.appendChild(top);
      li.appendChild(el("div", "gov-meta",
        "Cola T2: " + U.num(entero(t.cola_pendiente, 0), 0) +
        " · Rev./h: " + U.num(entero(t.revisiones_hora, 0), 0) +
        " · Vencimientos: " + bpsTexto(t.vencimientos_bps) +
        " · Fuera de horario: " + bpsTexto(t.fuera_horario_bps)));
      if (t.motivos && t.motivos.length) {
        li.appendChild(el("div", "gov-meta", "Disparadores: " + t.motivos.map(motivoGov).join(", ")));
      }
      ul.appendChild(li);
    });
    p.appendChild(ul);
    return p;
  }
  function tGovCandados(lista) {
    var bloq = 0, act = 0;
    lista.forEach(function (c) { bloq += entero(c.intentos_bloqueados, 0); if (c.activo) act += 1; });
    var p = subPanelGov("candados", "Candados de intervención",
      bloq > 0 ? "alert" : act > 0 ? "note" : "ok",
      bloq > 0 ? U.num(bloq, 0) + (bloq === 1 ? " sobrescritura bloqueada" : " sobrescrituras bloqueadas")
        : act > 0 ? U.num(act, 0) + (act === 1 ? " activo" : " activos")
        : lista.length ? "liberados" : "sin datos",
      "Bloquean sobrescrituras automáticas tras criterio humano.");
    if (!lista.length) {
      p.appendChild(el("p", "gov-nota", "Sin sobres de candados de intervención en esta foto verificada."));
      return p;
    }
    var ul = el("ul", "gov-lista");
    lista.forEach(function (c) {
      var intentos = entero(c.intentos_bloqueados, 0);
      var st = intentos > 0 ? "alert" : c.activo ? "note" : "ok";
      var li = el("li", "gov-item");
      li.dataset.st = st;
      var top = el("div", "gov-item-top");
      top.appendChild(el("b", null, c.target + ":" + c.entity_id + "." + c.campo));
      var chips = el("div", "gov-chips");
      if (intentos > 0) chips.appendChild(chip("alert", "Sobrescritura bloqueada ×" + U.num(intentos, 0)));
      chips.appendChild(chip(c.activo ? "note" : "ok", c.activo ? "Candado activo" : "Liberado"));
      top.appendChild(chips);
      li.appendChild(top);
      li.appendChild(el("div", "gov-meta",
        "ID: " + c.lock_id +
        " · Motivo: " + motivoGov(c.motivo) +
        " · Deber: " + String(c.deber || "").toUpperCase() +
        " · Rol: " + (c.rol || "—") +
        " · Vence: " + formatearFechaUtc(c.vence_utc, c.vence_epoch)));
      ul.appendChild(li);
    });
    p.appendChild(ul);
    return p;
  }
  function tLimitesGobernanza() {
    var t = tarjeta("plat-gov");
    var lim = N.limitesGobernanza || { despliegue: [], turnos: [], candados: [], resumen: {} };
    var res = lim.resumen || {};
    var alertas = entero(res.alertas_activas, 0);
    var total = entero(res.total_eventos, 0);
    var h = el("div", "panel-h"), hl = el("div");
    hl.appendChild(el("h2", null, "Límites de gobernanza en vivo"));
    hl.appendChild(el("p", "sub", "Techos L0–L5 por flujo, carga agregada por turno (sin personas) y candados de intervención."));
    h.appendChild(hl);
    h.appendChild(chip(alertas > 0 ? "alert" : total > 0 ? "ok" : "",
      alertas > 0 ? U.num(alertas, 0) + (alertas === 1 ? " alerta activa" : " alertas activas")
        : total > 0 ? "en banda · event-envelope/1" : "sin sobres de límites"));
    t.appendChild(h);
    var bar = el("div", "gov-resumen");
    bar.appendChild(chip(entero(res.workflows_degradados) ? "alert" : "ok", "Degradaciones: " + U.num(entero(res.workflows_degradados), 0)));
    bar.appendChild(chip(entero(res.workflows_topados) ? "note" : "ok", "Topes L0–L5: " + U.num(entero(res.workflows_topados), 0)));
    bar.appendChild(chip(entero(res.turnos_saturados) ? "alert" : "ok", "Turnos en pausa: " + U.num(entero(res.turnos_saturados), 0)));
    bar.appendChild(chip(entero(res.turnos_frenados) ? "note" : "ok", "Turnos en digesto: " + U.num(entero(res.turnos_frenados), 0)));
    bar.appendChild(chip(entero(res.candados_activos) ? "note" : "ok", "Candados activos: " + U.num(entero(res.candados_activos), 0)));
    bar.appendChild(chip(entero(res.sobrescrituras_bloqueadas) ? "alert" : "ok", "Sobrescrituras bloqueadas: " + U.num(entero(res.sobrescrituras_bloqueadas), 0)));
    t.appendChild(bar);
    var grid = el("div", "gov-grid");
    grid.appendChild(tGovDespliegue(lim.despliegue || []));
    grid.appendChild(tGovTurnos(lim.turnos || []));
    grid.appendChild(tGovCandados(lim.candados || []));
    t.appendChild(grid);
    return t;
  }

  function vista(montar, ctx) {
    var raiz = el("div", "v-plat");
    var a = tRetraso(ctx.periodo), b = tConsola(), c = tSalud(), d = tAlertas(), e = tModulos(), f = tFlotaAgentes(), g = tLimitesGobernanza();
    ctx.marca(d, ["stock", "politica"]);
    ctx.marca(c, ["politica", "en_transito"]);
    [a, b, c, d, e, f, g].forEach(function (x) { raiz.appendChild(x); });
    montar(function () { pintarEdad(ctx.periodo); pintarMini(ctx.periodo); pintarConsola(); });
    return raiz;
  }
  function periodo(p) { pintarEdad(p); pintarMini(p); }

  return { vista: vista, periodo: periodo, anotar: anotar };
})();
