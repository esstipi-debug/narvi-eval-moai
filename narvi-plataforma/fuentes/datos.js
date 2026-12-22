/* Lee los datos congelados y los deja listos para dibujar.
   Dos fuentes: la corrida del módulo de inventario (corrida.json) y el catálogo de Narvi
   (modulos.json). Las cifras de la corrida no se recalculan: se ordenan y se rotulan.
   Lo único que Narvi calcula acá es el CRUCE entre fuentes, y lo dice donde lo muestra. */
window.NARVI = (function () {
  "use strict";
  var U = window.NU;
  var D = JSON.parse(document.getElementById("datos").textContent);
  var C = D.corrida, CAT = D.modulos;

  var SEV = {
    high: { t: "alta", st: "alert", r: 0, g: U.G.high },
    medium: { t: "media", st: "note", r: 1, g: U.G.medium },
    low: { t: "baja", st: "", r: 2, g: U.G.low }
  };
  // Qué mira cada monitor: resumido de los docstrings de scm_agent/monitors.py.
  var TIPOS = {
    stockout_projected: {
      n: "Quiebre proyectado", corto: "Quiebre", t: "Quiebre de stock inminente", orden: 0, fuentes: ["stock", "politica", "en_transito"],
      mira: "Avisa cuando un producto está en su punto de reorden o debajo y, además, le quedan menos días de cobertura que el umbral crítico.",
      regla: "cobertura = stock ÷ demanda diaria",
      i: U.ico('<path d="M4 8l8-4 8 4v8l-8 4-8-4z"/><path d="M4 8l8 4 8-4M12 12v8"/>')
    },
    rop_breach: {
      n: "Punto de reorden", corto: "Reorden", t: "Llegó al punto de reorden", orden: 1, fuentes: ["stock", "politica", "en_transito"],
      mira: "Avisa cuando el stock está en el punto de reorden o debajo, pero la cobertura todavía supera el umbral crítico.",
      regla: "stock ≤ punto de reorden, con cobertura sobre el umbral",
      i: U.ico('<path d="M6 21V4M6 5h11l-2.6 3.5L17 12H6"/>')
    },
    forecast_error_out_of_band: {
      n: "Pronóstico fuera de banda", corto: "Pronóstico", t: "La venta se alejó del pronóstico", orden: 2, fuentes: ["pronostico", "demanda"],
      mira: "Avisa cuando la demanda real se aleja del pronóstico más de lo que admite la banda.",
      regla: "error = (real − pronóstico) ÷ pronóstico",
      i: U.ico('<path d="M3 15c3 0 3-8 6-8s3 10 6 10 3-6 6-6"/>')
    },
    excess_growing: {
      n: "Exceso creciendo", corto: "Exceso", t: "Exceso de inventario creciendo", orden: 3, fuentes: ["stock"],
      mira: "Avisa cuando la cobertura supera el techo de exceso y, además, creció desde la foto anterior.",
      regla: "cobertura sobre el techo, y subiendo",
      i: U.ico('<path d="M4 9l8-4 8 4-8 4z"/><path d="M4 13l8 4 8-4M4 17l8 4 8-4"/>')
    },
    lead_time_drift: {
      n: "Deriva de lead time", corto: "Lead time", t: "El lead time se alejó de la base", orden: 4, fuentes: ["lead_time"],
      mira: "Compara el lead time medido en las últimas recepciones contra la base del proveedor.",
      regla: "deriva = (medido − base) ÷ base",
      i: U.ico('<circle cx="12" cy="12" r="8"/><path d="M12 7.5V12l3 2"/>')
    }
  };
  var HERR = {
    inventory_optimization: "Política de inventario", forecast: "Pronóstico",
    excess_obsolete: "Exceso y obsoletos", price_intelligence: "Inteligencia de precios"
  };
  var ESTADOS = {
    pending: { t: "Espera firma", st: "note" }, acknowledged: { t: "Firmada", st: "ok" },
    auto_executed: { t: "Ejecutada sola", st: "ok" }, escalated: { t: "Escalada", st: "alert" },
    expired: { t: "Vencida", st: "alert" }, rejected: { t: "Rechazada", st: "" },
    applying: { t: "Aplicando", st: "note" }, applied: { t: "Aplicada", st: "ok" }
  };
  var NIVELES = {
    T1: { n: "Se ejecuta sola", que: "T1 es lo que se ejecuta solo: la herramienta corre, pasa su control de calidad y deja un registro. Nada se hace en silencio." },
    T2: { n: "Firma con un clic", que: "T2 es firma con un clic: el análisis ya corrió, pero el resultado queda retenido hasta que una persona lo aprueba, dentro de una ventana de tiempo." },
    T3: { n: "Escala a una persona", que: "T3 es escalamiento: el caso va completo a una persona. Nunca se da por hecho ni se anuncia solo." }
  };

  var critico = C.umbrales.cobertura_critica_dias, techo = C.umbrales.exceso_dias;
  // Las alertas de falta (quiebre y punto de reorden) se cruzan con lo que viene en camino; el exceso, no.
  function esFalta(v) { return v.tipo === "stockout_projected" || v.tipo === "rop_breach"; }
  var regPorEvento = {}, skuInfo = {};
  C.registros.forEach(function (r) { regPorEvento[r.evento] = r; });
  C.skus.forEach(function (s) { skuInfo[s.sku] = s; });
  function serieDe(sku, clave) { return (C.series[sku] && C.series[sku][clave]) || []; }
  function decima(x) { return Math.round(x * 10) / 10; }
  /* Punto de reorden: la regla compara el stock con el punto de reorden, con la cobertura todavía
     sobre el umbral crítico. Su evidencia es esa resta, semana a semana, contra cero; dibujar la
     cobertura contra el umbral mostraría una línea que la regla ya dejó atrás. */
  function margenReorden(v, a) {
    var st = serieDe(a.sku, "stock"), rp = serieDe(a.sku, "reorden");
    var ys = st.map(function (x, i) { return x == null || rp[i] == null ? null : decima(x - rp[i]); });
    var ult = a.stock != null && a.reorden != null ? decima(a.stock - a.reorden) : ys[ys.length - 1];
    v.valor = ult;
    v.valorTxt = ult == null ? "—" : (ult >= 0 ? "+" : "−") + U.num(Math.abs(ult), 0);
    v.unidad = "u";
    v.rotulo = "vs. reorden";
    v.leyenda = ult == null ? "" : ult < 0 ? "debajo del punto de reorden" : "en el punto de reorden";
    v.vozLinea = "el stock está " + U.num(Math.abs(ult || 0), 0) + " unidades " + (ult < 0 ? "por debajo del" : "en el") + " punto de reorden";
    // Rótulo corto: en la tarjeta chica de Evidencia tiene que caber con el código del producto.
    v.serie = { ys: ys, etq: "Stock − reorden", unidad: "u", dec: 0, umbral: { v: 0, etq: "Punto de reorden" } };
  }
  // Exceso: la cobertura contra el techo de exceso, no contra el umbral crítico de la falta.
  function excesoSobreTecho(v, a) {
    v.leyenda = "sobre el techo de " + U.num(techo, 0) + " d";
    v.vozLinea = "tiene " + U.num(a.cobertura_dias || 0, 0) + " días de cobertura, sobre el techo de " + U.num(techo, 0);
    v.serie = { ys: serieDe(a.sku, "cobertura"), etq: "Cobertura", unidad: "d", dec: 1, umbral: { v: techo, etq: "Techo " + U.num(techo, 0) + " d" } };
    v.prio = [v.sv.r, 2, -(a.cobertura_dias || 0)];
  }

  // ---------- alertas ----------
  var alertas = C.alertas.map(function (a) {
    var d = a.detalle || {};
    var v = {
      id: a.id, tipo: a.tipo, sku: a.sku, sev: a.gravedad, a: a,
      sv: SEV[a.gravedad] || SEV.low,
      tp: TIPOS[a.tipo] || { n: a.tipo, corto: a.tipo, t: a.tipo, mira: "", regla: "", orden: 9, fuentes: [], i: U.ico('<circle cx="12" cy="12" r="8"/>') },
      reg: regPorEvento[a.id] || null,
      ruta: C.rutas[a.tipo] || null,
      info: skuInfo[a.sku] || null,
      esPron: a.tipo === "forecast_error_out_of_band"
    };
    v.titulo = v.tp.n + " · " + a.sku;
    if (v.esPron) {
      var err = d.relative_error * 100;
      v.valor = err;
      v.valorTxt = (err >= 0 ? "+" : "−") + U.num(Math.abs(err), 0);
      v.unidad = "%";
      v.rotulo = "error";
      v.linea = "Real " + U.num(d.actual_qty, 0) + " u · pronóstico " + U.num(d.forecast_qty, 1) + " u · banda ±" + U.num(d.band_width * 100, 0) + " %";
      v.leyenda = "fuera de la banda de ±" + U.num(d.band_width * 100, 0) + " %";
      v.vozLinea = "la venta real fue " + U.num(d.actual_qty, 0) + " unidades contra un pronóstico de " + U.num(d.forecast_qty, 0);
      v.serie = { ys: serieDe(a.sku, "demanda"), etq: "Demanda semanal", unidad: "u", dec: 0, umbral: { v: d.forecast_qty, etq: "Pronóstico " + U.num(d.forecast_qty, 1) + " u" } };
      v.prio = [v.sv.r, 1, -err];
    } else {
      v.valor = a.cobertura_dias;
      v.valorTxt = a.cobertura_dias == null ? "—" : U.num(a.cobertura_dias, 1);
      v.unidad = "d";
      v.rotulo = "cobertura";
      v.linea = "Stock " + U.num(a.stock, 0) + " u · punto de reorden " + U.num(a.reorden, 0) + " u · demanda " + U.num(a.demanda_diaria, 1) + " u/día";
      v.leyenda = a.tipo === "stockout_projected" ? "bajo el umbral de " + U.num(critico, 0) + " d" : "en el punto de reorden o debajo";
      v.vozLinea = "le quedan " + U.num(a.cobertura_dias || 0, 1) + " días de cobertura";
      v.serie = { ys: serieDe(a.sku, "cobertura"), etq: "Cobertura", unidad: "d", dec: 1, umbral: { v: critico, etq: "Umbral " + U.num(critico, 0) + " d" } };
      // El motor lo dice en el mensaje de cada alerta: el estado no trae lo que viene en camino.
      v.sinNetear = /sin netear/.test(a.mensaje || "");
      v.prio = [v.sv.r, 0, a.cobertura_dias == null ? 1e9 : a.cobertura_dias, -(a.demanda_diaria || 0)];
      v.coberturaTxt = v.valorTxt;
      if (a.tipo === "rop_breach") margenReorden(v, a);
      else if (a.tipo === "excess_growing") excesoSobreTecho(v, a);
    }
    v.signo = v.esPron || a.tipo === "rop_breach";
    return v;
  });
  alertas.sort(function (x, y) {
    for (var i = 0; i < Math.max(x.prio.length, y.prio.length); i++) {
      var p = (x.prio[i] || 0) - (y.prio[i] || 0);
      if (p) return p;
    }
    return x.sku < y.sku ? -1 : 1;
  });
  var porId = {};
  alertas.forEach(function (v) { porId[v.id] = v; });
  function buscar(sku, tipo) {
    for (var i = 0; i < alertas.length; i++) if (alertas[i].sku === sku && (!tipo || alertas[i].tipo === tipo)) return alertas[i];
    return null;
  }
  function claves(lista) {
    return (lista || []).map(function (k) { var p = k.split("|"); return { sku: p[0], tipo: p[1], tp: TIPOS[p[1]] || { n: p[1] }, alerta: buscar(p[0], p[1]) }; });
  }
  function contar(fn) { var n = 0; alertas.forEach(function (v) { if (fn(v)) n++; }); return n; }

  var niveles = ["T1", "T2", "T3"].map(function (k) {
    var regs = C.registros.filter(function (r) { return r.nivel === k; });
    return { k: k, n: NIVELES[k].n, que: NIVELES[k].que, total: regs.length,
      espera: regs.filter(function (r) { return r.estado === "pending"; }).length };
  });
  var rutasT = {};
  Object.keys(C.rutas).forEach(function (t) { rutasT[C.rutas[t].nivel] = (rutasT[C.rutas[t].nivel] || 0) + 1; });

  // ---------- retraso de cada fuente (semanas del reloj simulado) ----------
  var fuentes = {}, listaFuentes = C.retraso.fuentes.map(function (f) {
    var r = f.retraso_semanas;
    var x = { clave: f.clave, nombre: f.nombre, semana: f.semana, retraso: r, nota: f.nota,
      st: r == null ? "alert" : r === 0 ? "ok" : r < 3 ? "note" : "alert",
      txt: r == null ? "sin dato" : r === 0 ? "al día" : r + " sem. de retraso" };
    fuentes[f.clave] = x;
    return x;
  });
  // La peor fuente de un conjunto: sin dato pesa más que cualquier retraso medido.
  function peorFuente(clavesF) {
    var peor = null;
    (clavesF || []).forEach(function (k) {
      var f = fuentes[k];
      if (!f) return;
      var peso = f.retraso == null ? 1e6 : f.retraso;
      if (!peor || peso > peor.peso) peor = { f: f, peso: peso };
    });
    return peor ? peor.f : null;
  }
  var conDato = listaFuentes.filter(function (f) { return f.retraso != null; });
  var retraso = {
    fuentes: listaFuentes, porClave: fuentes, peor: peorFuente,
    maximo: Math.max.apply(null, conDato.map(function (f) { return f.retraso; }).concat([0])),
    sinDato: listaFuentes.filter(function (f) { return f.retraso == null; }),
    edadPlan: C.retraso.edad_plan_por_semana
  };

  // ---------- pedidos en camino y cruce ----------
  var enCaminoDe = {};
  C.en_camino.forEach(function (p) { (enCaminoDe[p.sku] = enCaminoDe[p.sku] || []).push(p); });
  /* CRUCE: esto lo calcula Narvi, no el motor. Junta cada alerta de stock con sus pedidos en
     camino y compara la cobertura con lo que falta para la fecha prometida. */
  function cruzar() {
    return alertas.filter(esFalta).map(function (v) {
      var ps = (enCaminoDe[v.sku] || []).slice().sort(function (a, b) { return (b.vencido_semanas - a.vencido_semanas) || (a.semanas_para_lo_prometido - b.semanas_para_lo_prometido); });
      var total = 0, vencido = 0;
      ps.forEach(function (p) { total += p.unidades; vencido = Math.max(vencido, p.vencido_semanas); });
      var x = { v: v, pedidos: ps, unidades: total, vencido: vencido, proximo: ps[0] || null };
      // «corta» es la misma lectura para la tabla angosta del Centro
      if (!ps.length) { x.st = "alert"; x.lectura = "sin pedido en camino"; x.corta = "sin pedido"; x.clase = "sin"; }
      else if (vencido) { x.st = "alert"; x.lectura = "pedido vencido hace " + vencido + " sem."; x.corta = "vencido " + vencido + " sem."; x.clase = "vencido"; }
      else {
        var sem = ps[0].semanas_para_lo_prometido, dias = sem * 7, cob = v.a.cobertura_dias || 0;
        var cuando = sem ? "en " + sem + " sem." : "esta semana";
        if (cob <= 0) { x.st = "alert"; x.lectura = "sin stock hoy; lo prometido llega " + cuando; x.corta = "sin stock · " + (sem ? sem + " sem." : "esta sem."); x.clase = "tarde"; }
        else if (cob >= dias) { x.st = "ok"; x.lectura = "alcanza hasta que llegue"; x.corta = "alcanza"; x.clase = "alcanza"; }
        else {
          // Con menos de un día de diferencia, «0 d antes» no dice nada: se dice que es menos de un día.
          var hueco = dias - cob, dCorto = hueco < 1 ? "< 1 d" : U.num(hueco, 0) + " d", dLargo = hueco < 1 ? "menos de 1 d" : dCorto;
          x.st = "note"; x.lectura = "quiebra " + dLargo + " antes de lo prometido"; x.corta = "quiebra " + dCorto + " antes"; x.clase = "tarde";
        }
      }
      return x;
    });
  }
  // Primero lo que el cruce cambia: un pedido vencido se reclama, no se vuelve a comprar.
  var ORDEN_CRUCE = { vencido: 0, sin: 1, tarde: 2, alcanza: 3 };
  var cruce = cruzar().map(function (x, i) { return { x: x, i: i }; })
    .sort(function (a, b) { return (ORDEN_CRUCE[a.x.clase] - ORDEN_CRUCE[b.x.clase]) || (b.x.vencido - a.x.vencido) || (a.i - b.i); })
    .map(function (p) { return p.x; });
  var resumenCruce = {
    total: cruce.length,
    conPedido: cruce.filter(function (x) { return x.pedidos.length; }).length,
    vencidos: cruce.filter(function (x) { return x.clase === "vencido"; }).length,
    sinPedido: cruce.filter(function (x) { return x.clase === "sin"; }).length,
    alcanza: cruce.filter(function (x) { return x.clase === "alcanza"; }).length,
    tarde: cruce.filter(function (x) { return x.clase === "tarde"; }).length
  };

  // ---------- lo que propone el motor en cada pendiente ----------
  /* Sale de los campos del informe de Kern (corrida.json, «propuesta»), sin montos. El cruce con lo
     que viene en camino lo hace Narvi: el motor no lo vio. */
  var POLITICA = { provisional_cover: "cobertura provisoria", insufficient_history: "sin historia suficiente para una política" };
  var PRON = {
    auto_per_segment: { t: "un método por segmento", d: "AutoETS para la demanda regular y TSB para la intermitente: la mejor precisión, con una puesta a punto." },
    global_ses: { t: "un suavizado simple (SES) para todo", d: "Un solo modelo para todos los productos: el más simple de operar, pero sobrepronostica la demanda intermitente o irregular." },
    review_lumpy: { t: "automático, con revisión para la demanda irregular", d: "Lo pronosticable va solo; la demanda irregular pasa a revisión del planificador." }
  };
  var SESGO = { under: "se queda corto", over: "se pasa", in_band: "dentro de la banda", undefined: "sin medir" };
  function propInventario(v, p, x) {
    var ps = enCaminoDe[v.sku] || [], tot = 0, venc = 0, prov = p.politica === "provisional_cover", sinVer = p.en_camino_visto == null;
    ps.forEach(function (q) { tot += q.unidades; venc = Math.max(venc, q.vencido_semanas); });
    x.titular = p.pedir_ahora === true ? "Pedir " + U.num(p.cantidad_ahora, 0) + " u ahora" : p.pedir_ahora === false ? "No pedir ahora" : "Sin indicación de pedido";
    x.lineas.push(["Objetivo", "llevar la posición a " + U.num(p.hasta, 0) + " u"]);
    x.lineas.push(["Posición que vio", U.num(p.posicion, 0) + " u" + (sinVer ? ", sin lo que viene en camino" : "")]);
    x.lineas.push(["Política", (POLITICA[p.politica] || p.politica) + (prov && p.media_observada != null
      ? ": venta media de " + U.num(p.media_observada, 1) + " u × " + U.num(p.periodos_cubiertos, 0) + " períodos" : "")]);
    x.lineas.push(["Historia que vio", p.periodos_de_historia + " períodos"]);
    if (prov) x.avisos.push("Sin stock de seguridad: según el motor, una cobertura así queda corta cerca de la mitad de las veces.");
    if (sinVer) x.avisos.push("Sin netear: no vio los pedidos en camino y pide revisarlos a mano antes de pedir.");
    if (v.a.reorden != null && p.hasta != null && p.hasta < v.a.reorden) {
      x.avisos.push("La alerta usó el punto de reorden del plan (" + U.num(v.a.reorden, 0) + " u); con " + p.periodos_de_historia + " períodos, la herramienta fija un objetivo menor (" + U.num(p.hasta, 0) + " u).");
    }
    if (p.estado_motor === "review") x.avisos.push("La deja marcada para revisión.");
    if (ps.length) {
      var con = (p.posicion || 0) + tot;
      x.cruce = { st: venc ? "alert" : con >= p.hasta ? "note" : "",
        txt: "Ve " + U.num(tot, 0) + " u en camino" + (venc ? ", con un pedido vencido hace " + venc + " sem." : ", prometidas para " + ps[0].prometido_en + ".") +
          " Contándolas, la posición sería " + U.num(con, 0) + " u, contra un objetivo de " + U.num(p.hasta, 0) + " u." +
          (venc ? " Un pedido vencido se reclama antes de volver a comprar." : "") };
    } else x.cruce = { st: "", txt: "No ve pedidos en camino para este producto." };
    x.corta = p.pedir_ahora === true
      ? "Propone pedir " + U.num(p.cantidad_ahora, 0) + " u ahora" + (prov ? ", sin stock de seguridad" : "") +
        (sinVer ? (prov ? " y" : ",") + " sin contar lo que viene en camino" + (tot ? " (Narvi ve " + U.num(tot, 0) + " u)" : "") : "") + "."
      : p.pedir_ahora === false
        ? "Propone no pedir: la posición que vio (" + U.num(p.posicion, 0) + " u) ya supera su objetivo (" + U.num(p.hasta, 0) + " u)."
        : "Propone llevar la posición a " + U.num(p.hasta, 0) + " u, sin decir si hay que pedir ahora.";
  }
  function propPronostico(p, x) {
    var pol = PRON[p.politica_recomendada] || null, nombre = pol ? pol.t : (p.politica_recomendada || "el método que recomienda");
    x.titular = "Pronosticar con " + nombre;
    x.lineas.push(["Pronóstico nuevo", U.num(p.pronostico, 1) + " u por semana"]);
    x.lineas.push(["Método evaluado", p.metodo + " · MASE " + U.num(p.mase, 2) + (p.le_gana_al_ingenuo ? ", le gana al ingenuo" : ", no le gana al ingenuo")]);
    x.lineas.push(["Sesgo", SESGO[p.sesgo] || p.sesgo]);
    x.lineas.push(["Historia que vio", p.periodos_de_historia + " períodos"]);
    if (pol) x.lineas.push(["Qué implica", pol.d]);
    if (!p.le_gana_al_ingenuo) x.avisos.push("El método evaluado no le gana al pronóstico ingenuo (repetir el último período).");
    if (p.sesgo === "under" || p.sesgo === "over") x.avisos.push("Sesgo sostenido: el pronóstico " + SESGO[p.sesgo] + ".");
    x.corta = "Propone pronosticar con " + nombre + (p.le_gana_al_ingenuo ? "" : "; el método evaluado no le gana al ingenuo") + ".";
  }
  var CLASE_EO = { excess: "exceso", dead: "sin venta (muerto)", healthy: "sano" };
  function propExceso(v, p, x) {
    var ps = enCaminoDe[v.sku] || [], tot = 0, accion = p.accion || "sin acción";
    ps.forEach(function (q) { tot += q.unidades; });
    x.titular = accion.charAt(0).toUpperCase() + accion.slice(1).split(";")[0];
    x.lineas.push(["Qué recomienda", accion]);
    x.lineas.push(["En mano", U.num(p.en_mano, 0) + " u"]);
    x.lineas.push(["Cobertura", U.num(p.cobertura_dias, 0) + " d, contra un objetivo de " + U.num(p.cobertura_objetivo_dias, 0) + " d"]);
    x.lineas.push(["Unidades de más", U.num(p.unidades_de_mas, 0) + " u"]);
    x.lineas.push(["Clasificación", CLASE_EO[p.clasificacion] || p.clasificacion]);
    if (p.clasificacion === "dead") x.avisos.push("Más de " + U.num(p.dias_para_muerto, 0) + " d de cobertura: el motor lo da por muerto.");
    x.cruce = ps.length ? { st: "note", txt: "Ve " + U.num(tot, 0) + " u en camino: cuando lleguen, se suman al exceso." }
      : { st: "", txt: "No ve pedidos en camino que agranden el exceso." };
    x.corta = "Propone " + accion + " (sobran " + U.num(p.unidades_de_mas, 0) + " u).";
  }
  alertas.forEach(function (v) {
    var p = v.reg && v.reg.propuesta;
    v.prop = null;
    if (!p || p.sin_linea || p.sin_campos) return;
    var x = { tipo: p.tipo, titular: "", lineas: [], avisos: [], cruce: null, corta: "" };
    if (p.tipo === "inventario") propInventario(v, p, x);
    else if (p.tipo === "pronostico") propPronostico(p, x);
    else if (p.tipo === "exceso") propExceso(v, p, x);
    else return;
    v.prop = x;
  });

  // ---------- módulos de Narvi (del catálogo) ----------
  // La etiqueta corta y el ícono son de esta pantalla; el resto sale del catálogo tal cual.
  var MOD = {
    "Kern": { f: "Inventario y compra", i: U.ico('<path d="M4 8l8-4 8 4v8l-8 4-8-4z"/><path d="M4 8l8 4 8-4M12 12v8"/>'), conectado: true },
    "Mellon": { f: "Adopción en planta", i: U.ico('<rect x="6" y="4" width="12" height="17" rx="2"/><path d="M9 4h6v3H9zM9 12h6M9 16h4"/>') },
    "Cockpit": { f: "Comparar y firmar", i: U.ico('<path d="M4 18c3 0 3-9 6-9s2 7 4 7 2-4 6-4"/><path d="M4 21h16"/>') },
    "Núcleo común": { f: "Aprobación y registro", i: U.ico('<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z"/><circle cx="12" cy="12" r="3"/>') },
    "Narya": { f: "Andon de piso", i: U.ico('<path d="M6 9a6 6 0 0 1 12 0c0 6 2.5 7 2.5 7h-17S6 15 6 9z"/><path d="M10 20a2.2 2.2 0 0 0 4 0"/>') },
    "CaE": { f: "Cumplimiento ISO", i: U.ico('<path d="M12 3l7 3v5c0 4.4-2.9 8.3-7 10-4.1-1.7-7-5.6-7-10V6z"/><path d="M9 12l2.2 2.2L15.5 10"/>') },
    "Costura de compras": { f: "Compras sobre el ERP", i: U.ico('<path d="M9 15l6-6"/><path d="M11 6l1.5-1.5a4.2 4.2 0 0 1 6 6L17 12M7 12l-1.5 1.5a4.2 4.2 0 0 0 6 6L13 18"/>') },
    "Sting": { f: "Fricción mal puesta", i: U.ico('<path d="M13 3L5 13h6l-1 8 8-10h-6z"/>') },
    "FDS 2.0": { f: "Despliegue (servicio)", i: U.ico('<circle cx="9" cy="8" r="3"/><path d="M3 20c0-3.3 2.7-6 6-6s6 2.7 6 6"/><path d="M16 5a3 3 0 0 1 0 6M18 14c2 .8 3 2.6 3 5"/>') }
  };
  var PALABRA = { IMPL: "construido", IMPL_PARCIAL: "a medias", SPEC: "en papel", EN_CURSO: "en curso" };
  // Lo que cada ventana le dice a quien opera (modulos_textos.json; lo lee también el cerebro de Gobernanza).
  var TXT = (D.textos_modulos && D.textos_modulos.modulos) || {};
  // Muestras de los flujos de eventos de los módulos, ya verificadas con el contrato común (eventos.json).
  var EV = D.eventos || { flujos: [], sobres: [] };
  function flujoDe(nombre) {
    var clave = (TXT[nombre] || {}).flujo;
    var f = clave && EV.flujos.filter(function (x) { return x.productor + "/" + x.flujo === clave; })[0];
    if (!f) return null;
    return { clave: clave, desde: f.desde, hasta: f.hasta, total: f.sobres,
      sobres: EV.sobres.filter(function (s) { return s.productor + "/" + s.flujo === clave; }) };
  }
  // El texto del catálogo sin referencias internas: rutas de archivos y líneas de documentos.
  function limpio(t) {
    return String(t || "").replace(/\s*\((?:[A-Z]:\\|src\/|blueprint|[^)]*\.md\b)[^)]*\)/g, "")
      .replace(/\s+([.,;])/g, function (_, signo) { return signo; });
  }
  var modulos = CAT.modulos.map(function (m) {
    var x = MOD[m.nombre] || { f: "", i: U.ico('<circle cx="12" cy="12" r="8"/>') }, t = TXT[m.nombre] || {};
    return { nombre: m.nombre, funcion: t.funcion || x.f, i: x.i, conectado: !!x.conectado, estado: m.estado, palabra: PALABRA[m.estado] || m.estado,
      paraQue: t.para_que || limpio(m.que_hace), completaria: t.completaria || null, flujo: flujoDe(m.nombre),
      queHace: limpio(m.que_hace), modalidad: m.modalidad, visibilidad: m.visibilidad, licencia: m.licencia, repo: m.repo,
      empaquetado: m.empaquetado || "" };
  });

  // ---------- de dónde salen los datos y en qué modo está la página ----------
  /* «vivo» lo pone servir.py al armar la página; con doble clic no está, la página es una foto y no
     llama a nadie. El reloj de la firma corre solo cuando los datos salen de una corrida en vivo. */
  var PROC = C.procedencia, M5 = PROC.m5 || null, VIVO = D.vivo || null;
  var enVivo = !!(VIVO && VIVO.fuente === "vivo");
  var mundo = M5
    ? { m5: true, corto: "demanda M5", largo: "la demanda real de M5 (ventas públicas de una cadena minorista de EE.UU.) y el resto simulado" }
    : { m5: false, corto: "mundo simulado", largo: "un mundo simulado con semilla" };
  var etiqueta = enVivo ? "corrida de las " + U.hhmm(PROC.congelada_utc) : "corrida congelada";
  /** Minutos que le quedan a una firma; null cuando el reloj no corre (foto). Negativo: vencida. */
  function minutosParaVencer(reg) {
    if (!enVivo || !reg || !reg.vence) return null;
    return Math.floor((Date.parse(reg.vence) - Date.now()) / 60000);
  }

  return {
    C: C, CAT: CAT.catalogo, SEV: SEV, TIPOS: TIPOS, HERR: HERR, ESTADOS: ESTADOS, NIVELES: NIVELES,
    mundo: mundo, m5: M5, vivo: VIVO, enVivo: enVivo, publicada: !!D.publicada, etiqueta: etiqueta, minutosParaVencer: minutosParaVencer, esFalta: esFalta,
    alertas: alertas, porId: porId, buscar: buscar,
    pendientes: alertas.filter(function (v) { return v.reg && v.reg.estado === "pending"; }),
    niveles: niveles, rutasPorNivel: rutasT, totalRutas: Object.keys(C.rutas).length,
    semanas: C.semanas, ultimaSemana: C.semanas[C.semanas.length - 1],
    porSemana: C.alertas_por_semana,
    cambios: { nuevas: claves(C.cambios.nuevas), cerradas: claves(C.cambios.cerradas), siguen: C.cambios.siguen },
    cuenta: {
      altas: contar(function (v) { return v.sev === "high"; }),
      medias: contar(function (v) { return v.sev === "medium"; }),
      sinStock: contar(function (v) { return !v.esPron && v.a.stock === 0; }),
      porTipo: function (t) { return contar(function (v) { return v.tipo === t; }); }
    },
    critico: critico,
    ventanaMin: Math.round(C.umbrales.ventana_firma_segundos / 60),
    periodos: [8, 12, C.semanas.length].filter(function (p, i, a) { return p <= C.semanas.length && a.indexOf(p) === i; }),
    retraso: retraso,
    enCamino: C.en_camino, enCaminoDe: enCaminoDe, cruce: cruce, resumenCruce: resumenCruce,
    proveedores: C.proveedores, skuInfo: skuInfo,
    modulos: modulos,
    portada: CAT.portada || null,
    sobres: EV.sobres || [],
    flujos: EV.flujos || [],
    flotaAgentes: EV.flota_agentes || [],
    vigilanciaControles: EV.vigilancia_controles || null,
    limitesGobernanza: EV.limites_gobernanza || null
  };
})();
