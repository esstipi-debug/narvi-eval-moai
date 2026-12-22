/* Ayer y sus repercusiones + navegador progresivo acotado a 3 niveles (Capa 2).
   Separa explícitamente cambios de la corrida simulada y sobres verificados event-envelope/1. */
window.REPERCUSIONES = (function () {
  "use strict";
  var U = window.NU, N = window.NARVI, C = N.C;
  var el = U.el;

  var MAX_NIVELES = 3;
  var GRAVE = { stockout_projected: 0, rop_breach: 1, excess_growing: 2 };
  var CLASE_SOBRE = {
    record: "registro", alert: "alerta", proposal: "propuesta",
    signature: "firma", execution: "ejecución", undo: "marcha atrás"
  };

  function clampNivel(n) {
    var x = Number(n);
    if (!isFinite(x)) return 1;
    return U.clamp(Math.trunc(x), 1, MAX_NIVELES);
  }

  function chip(st, texto, glifo) {
    var c = el("span", "gd-status");
    if (st) c.dataset.st = st;
    if (glifo) c.appendChild(U.glifo(glifo));
    c.appendChild(document.createTextNode(texto));
    return c;
  }

  function boton(texto, fn, cls) {
    var b = el("button", "gd-btn" + (cls ? " " + cls : ""), texto);
    b.type = "button";
    b.addEventListener("click", fn);
    return b;
  }

  function dl(pares) {
    var d = el("dl", "dl");
    pares.forEach(function (p) {
      d.appendChild(el("dt", null, p[0]));
      d.appendChild(el("dd", p[2] ? "mono" : null, p[1]));
    });
    return d;
  }

  function normalizarEntidad(idRaw) {
    var s = String(idRaw || "").trim();
    if (!s) return "";
    s = s.replace(/^erp:/i, "");
    var slash = s.indexOf("/");
    if (slash > 0) s = s.slice(0, slash);
    return s;
  }

  function fechaUtc(iso) {
    if (!iso) return "—";
    var f = new Date(iso);
    if (isNaN(f.getTime())) return String(iso);
    return f.toLocaleString("es-CL", {
      day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "UTC"
    }) + " UTC";
  }

  function cambiosPorSku() {
    var c = N.cambios || { nuevas: [], cerradas: [], siguen: 0 };
    var porSku = {};
    (c.cerradas || []).forEach(function (x) {
      porSku[x.sku] = porSku[x.sku] || { cerradas: [], nuevas: [] };
      porSku[x.sku].cerradas.push(x);
    });
    (c.nuevas || []).forEach(function (x) {
      porSku[x.sku] = porSku[x.sku] || { cerradas: [], nuevas: [] };
      porSku[x.sku].nuevas.push(x);
    });
    return porSku;
  }

  function construirSemanal() {
    var porSku = cambiosPorSku();
    var out = [];
    Object.keys(porSku).sort().forEach(function (sku) {
      var g = porSku[sku];
      var n0 = g.nuevas[0] || null;
      var c0 = g.cerradas[0] || null;
      if (n0 && c0) {
        var rN = GRAVE[n0.tipo] == null ? 9 : GRAVE[n0.tipo];
        var rC = GRAVE[c0.tipo] == null ? 9 : GRAVE[c0.tipo];
        var empeoro = rN < rC;
        var a = n0.alerta || N.buscar(sku);
        out.push({
          id: "sem:" + sku,
          sku: sku,
          alertaId: a ? a.id : null,
          origen: "Corrida simulada · cambio semanal",
          origenCorto: "Corrida simulada",
          estadoTxt: empeoro ? "Empeoró" : "Mejoró",
          st: empeoro ? "alert" : "ok",
          g: empeoro ? U.G.high : U.G.ok,
          titulo: sku + ": " + c0.tp.corto + " → " + n0.tp.corto,
          repercusion: a
            ? (empeoro ? "Subió urgencia a " + a.tp.n.toLowerCase() + " (" + a.valorTxt + " " + a.unidad + ")."
              : "Bajó presión a " + a.tp.n.toLowerCase() + " (" + a.valorTxt + " " + a.unidad + ").")
            : "Pasó de " + c0.tp.n.toLowerCase() + " a " + n0.tp.n.toLowerCase() + "."
        });
        return;
      }
      if (n0) {
        var al = n0.alerta || N.buscar(sku);
        out.push({
          id: "sem:n:" + sku,
          sku: sku,
          alertaId: al ? al.id : null,
          origen: "Corrida simulada · cambio semanal",
          origenCorto: "Corrida simulada",
          estadoTxt: "Nueva alerta",
          st: "alert",
          g: U.G.high,
          titulo: sku + ": entró " + n0.tp.corto,
          repercusion: al ? al.linea + "." : "Abierta en esta semana."
        });
      }
      if (c0) {
        var fallback = N.buscar(sku);
        out.push({
          id: "sem:c:" + sku,
          sku: sku,
          alertaId: fallback ? fallback.id : null,
          origen: "Corrida simulada · cambio semanal",
          origenCorto: "Corrida simulada",
          estadoTxt: "Cerrada",
          st: "ok",
          g: U.G.ok,
          titulo: sku + ": cerró " + c0.tp.corto,
          repercusion: "Dejó de disparar esa alerta respecto a la semana anterior."
        });
      }
    });
    out.sort(function (a, b) {
      var pa = a.st === "alert" ? 0 : 1, pb = b.st === "alert" ? 0 : 1;
      return pa - pb || (a.sku < b.sku ? -1 : 1);
    });
    return out;
  }

  function clasificarCadenaEntidad(entidad, sobres) {
    var tipos = sobres.map(function (s) { return s.tipo || ""; });
    var tieneUndo = sobres.some(function (s) { return s.clase === "undo" || /deshecha/.test(s.tipo || ""); });
    var tieneBloq = tipos.some(function (t) { return /blocked_overwrite/.test(t); });
    var tieneRech = tipos.some(function (t) { return /rechazada/.test(t); });
    var tieneLock = tipos.some(function (t) { return /intervention_lock/.test(t); });
    var tieneT1 = tipos.some(function (t) { return /\.t1$/.test(t); });
    var estadoTxt = "Trazabilidad", st = "note", g = U.G.medium;
    if (tieneUndo || tieneBloq) {
      estadoTxt = tieneUndo && tieneBloq ? "Reversión + bloqueo" : tieneUndo ? "Escritura deshecha" : "Sobrescritura bloqueada";
      st = "alert";
      g = U.G.high;
    } else if (tieneRech) {
      estadoTxt = tieneLock ? "Rechazo + candado" : "Propuesta rechazada";
      st = "note";
      g = U.G.medium;
    } else if (tieneT1) {
      estadoTxt = "Autonomía T1";
      st = "ok";
      g = U.G.ok;
    }
    var primero = sobres[0], ultimo = sobres[sobres.length - 1];
    var rep = sobres.length === 1
      ? primero.resumen
      : primero.resumen.replace(/\.$/, "") + " → " + ultimo.resumen;
    return {
      id: "cad:" + entidad,
      entidad: entidad,
      origen: "Sobres verificados · event-envelope/1",
      origenCorto: "event-envelope/1",
      estadoTxt: estadoTxt,
      st: st,
      g: g,
      titulo: entidad + " · " + sobres.length + (sobres.length === 1 ? " sobre" : " sobres"),
      repercusion: rep,
      sobres: sobres
    };
  }

  function construirCadenas() {
    var relevantes = (N.sobres || []).filter(function (s) {
      if (s.clase === "signature" || s.clase === "execution" || s.clase === "undo") return true;
      var t = s.tipo || "";
      return /^governance\.(intervention_lock|deployment_level)\./.test(t);
    });
    var niveles = [];
    var porEntidad = {};
    relevantes.forEach(function (s) {
      if (/^governance\.deployment_level\./.test(s.tipo || "")) {
        niveles.push(s);
        return;
      }
      var ent = "";
      if (s.objetos && s.objetos.length) ent = normalizarEntidad(s.objetos[0].id);
      if (!ent) ent = s.productor + "-" + s.seq;
      (porEntidad[ent] = porEntidad[ent] || []).push(s);
    });

    var out = Object.keys(porEntidad).sort().map(function (ent) {
      var xs = porEntidad[ent].slice().sort(function (a, b) { return (a.seq || 0) - (b.seq || 0); });
      return clasificarCadenaEntidad(ent, xs);
    });

    if (niveles.length) {
      niveles.sort(function (a, b) { return (a.seq || 0) - (b.seq || 0); });
      var hayDeg = niveles.some(function (s) { return /\.demoted$/.test(s.tipo || ""); });
      var deg = niveles.filter(function (s) { return /\.demoted$/.test(s.tipo || ""); }).length;
      var asc = niveles.filter(function (s) { return /\.promoted$/.test(s.tipo || ""); }).length;
      var top = niveles.filter(function (s) { return /\.capped$/.test(s.tipo || ""); }).length;
      out.push({
        id: "cad:autonomia-l0-l5",
        entidad: "Autonomía L0–L5",
        origen: "Sobres verificados · event-envelope/1",
        origenCorto: "event-envelope/1",
        estadoTxt: "Peldaños L0–L5",
        st: hayDeg ? "alert" : "note",
        g: hayDeg ? U.G.high : U.G.medium,
        titulo: "Gobernanza L0–L5 · " + niveles.length + " eventos",
        repercusion: deg + " degradado, " + asc + " ascendido y " + top + " topado por tasa de reversión o ciclos limpios.",
        sobres: niveles
      });
    }

    out.sort(function (a, b) {
      var r = { alert: 0, note: 1, ok: 2 };
      return (r[a.st] - r[b.st]) || (a.id < b.id ? -1 : 1);
    });
    return out;
  }

  function construirRepercusiones() {
    var regs = (C && C.registros) || [];
    var firmadas = regs.filter(function (r) { return r.estado === "acknowledged" || r.estado === "applied"; }).length;
    var nSem = Number(String(N.ultimaSemana || "").replace(/^S/i, ""));
    return {
      semanal: construirSemanal(),
      cadenas: construirCadenas(),
      resumenSimulacion: {
        firmadas: firmadas,
        pendientes: (N.pendientes || []).length,
        siguen: (N.cambios && N.cambios.siguen) || 0,
        semanaAnterior: isFinite(nSem) && nSem > 1 ? "S" + (nSem - 1) : "semana anterior"
      }
    };
  }

  function buscarCadena(id) {
    var cadenas = construirRepercusiones().cadenas;
    for (var i = 0; i < cadenas.length; i++) if (cadenas[i].id === id) return cadenas[i];
    return null;
  }

  function cambioDeSku(sku) {
    var g = cambiosPorSku()[sku];
    if (!g) return null;
    var n0 = g.nuevas[0] || null, c0 = g.cerradas[0] || null;
    if (n0 && c0) {
      var rN = GRAVE[n0.tipo] == null ? 9 : GRAVE[n0.tipo];
      var rC = GRAVE[c0.tipo] == null ? 9 : GRAVE[c0.tipo];
      return {
        clase: rN < rC ? "empeoro" : "mejoro",
        texto: (rN < rC ? "Empeoró" : "Mejoró") + " desde " + c0.tp.n.toLowerCase() + " a " + n0.tp.n.toLowerCase() + "."
      };
    }
    if (n0) return { clase: "nueva", texto: "Alerta nueva en esta semana (" + n0.tp.n.toLowerCase() + ")." };
    if (c0) return { clase: "cerrada", texto: "Cerró " + c0.tp.n.toLowerCase() + " respecto a la semana anterior." };
    return null;
  }

  function renderFranjaRepercusiones(cb) {
    var datos = construirRepercusiones();
    var sec = el("section", "mesa-rep");
    sec.id = "repercusiones";
    sec.setAttribute("aria-label", "Ayer y sus repercusiones");

    var head = el("div", "mesa-pro-h");
    head.appendChild(el("h2", null, "Ayer y sus repercusiones"));
    var rs = datos.resumenSimulacion;
    head.appendChild(el("span", "micro",
      rs.firmadas + " firmas en corrida simulada · " + rs.pendientes + " esperan firma · " + rs.siguen + " alertas siguen desde " + rs.semanaAnterior));
    sec.appendChild(head);

    var grid = el("div", "mesa-rep-grid");
    datos.semanal.forEach(function (it) {
      var card = el("button", "mesa-rcard");
      card.type = "button";
      card.dataset.origen = "corrida";
      card.dataset.repId = it.id;
      var top = el("div", "mesa-rcard-top");
      top.appendChild(chip(it.st, it.estadoTxt, it.g));
      top.appendChild(chip("", it.origenCorto));
      card.appendChild(top);
      card.appendChild(el("strong", null, it.titulo));
      card.appendChild(el("span", "mesa-pcard-r", it.repercusion));
      card.addEventListener("click", function () {
        if (cb && cb.alElegirCambioSku) cb.alElegirCambioSku(it);
      });
      grid.appendChild(card);
    });

    datos.cadenas.forEach(function (cad) {
      var card = el("button", "mesa-rcard");
      card.type = "button";
      card.dataset.origen = "sobres";
      card.dataset.cadenaId = cad.id;
      var top = el("div", "mesa-rcard-top");
      top.appendChild(chip(cad.st, cad.estadoTxt, cad.g));
      top.appendChild(chip("note", cad.origenCorto));
      card.appendChild(top);
      card.appendChild(el("strong", null, cad.titulo));
      card.appendChild(el("span", "mesa-pcard-r", cad.repercusion));
      card.addEventListener("click", function () {
        if (cb && cb.alElegirCadena) cb.alElegirCadena(cad);
      });
      grid.appendChild(card);
    });

    sec.appendChild(grid);
    return sec;
  }

  function barraRuta(nivelActual, pasos, alCambiarNivel) {
    var niv = clampNivel(nivelActual);
    var lista = (pasos && pasos.length ? pasos : [
      { n: 1, label: "1. Panorama" },
      { n: 2, label: "2. Causas y cruces" },
      { n: 3, label: "3. Decisión" }
    ]).slice(0, MAX_NIVELES);

    var nav = el("nav", "mesa-ruta");
    nav.setAttribute("aria-label", "Ruta de análisis");
    nav.dataset.nivel = String(niv);
    nav.dataset.maxNiveles = String(MAX_NIVELES);

    lista.forEach(function (p, idx) {
      var num = clampNivel(p.n || (idx + 1));
      var b = el("button", "mesa-paso", p.label);
      b.type = "button";
      b.dataset.nivel = String(num);
      if (num === niv) b.setAttribute("aria-current", "step");
      b.addEventListener("click", function () {
        if (alCambiarNivel) alCambiarNivel(num);
      });
      nav.appendChild(b);
    });
    return nav;
  }

  function ramasKern(v) {
    var pedidos = N.enCaminoDe[v.sku] || [];
    var x = N.cruce.filter(function (f) { return f.v.sku === v.sku; })[0] || null;
    var info = N.skuInfo[v.sku] || null;
    var prov = info ? N.proveedores.filter(function (pv) { return pv.nombre === info.proveedor; })[0] || null : null;
    var peor = N.retraso.peor(v.tp.fuentes);
    var cam = cambioDeSku(v.sku);

    var rDem = {
      clave: "demanda",
      titulo: "Demanda y serie histórica",
      st: v.sv.st,
      chipTxt: v.valorTxt + " " + v.unidad,
      resumen: v.linea + (cam ? " · " + cam.texto : "")
    };

    var transitoTxt = "Sin pedidos en camino.";
    var transitoSt = N.esFalta(v) ? "alert" : "";
    var transitoChip = "0 en camino";
    if (pedidos.length) {
      var tot = 0, venc = 0;
      pedidos.forEach(function (q) { tot += q.unidades; venc = Math.max(venc, q.vencido_semanas); });
      transitoChip = venc ? "vencido " + venc + " sem." : U.num(tot, 0) + " u";
      transitoSt = venc ? "alert" : (x ? x.st : "note");
      transitoTxt = x ? x.lectura + " (" + U.num(tot, 0) + " u, " + (info ? info.proveedor : pedidos[0].proveedor) + ")."
        : U.num(tot, 0) + " u prometidas para " + pedidos[0].prometido_en + ".";
    } else if (prov) {
      transitoTxt = "Sin pedidos en camino. " + prov.nombre + ": " + prov.a_tiempo + "/" + prov.entregas + " entregas a tiempo.";
    }

    var rTran = {
      clave: "transito",
      titulo: "Tránsito y proveedor",
      st: transitoSt,
      chipTxt: transitoChip,
      resumen: transitoTxt
    };

    var polSt = peor && peor.st === "alert" ? "alert" : (v.prop && v.prop.avisos && v.prop.avisos.length ? "note" : "ok");
    var polChip = peor ? (peor.retraso == null ? "sin dato" : peor.retraso === 0 ? "al día" : "retraso " + peor.retraso + " sem.") : (v.reg ? v.reg.nivel : "regla");
    var polTxt = (v.prop ? v.prop.corta : "Sin propuesta cargada en este registro.") +
      (peor && peor.retraso !== 0 ? " Dato más viejo: " + peor.nombre.toLowerCase() + "." : "");

    var rPol = {
      clave: "politica",
      titulo: "Política y retraso del dato",
      st: polSt,
      chipTxt: polChip,
      resumen: polTxt
    };

    return [rDem, rTran, rPol];
  }

  function renderCadenaInspector(inspEl, cad, nivelActual, cb) {
    var niv = clampNivel(nivelActual);
    inspEl.textContent = "";

    var head = el("div", "mesa-insp-h"), hl = el("div");
    hl.appendChild(el("p", "micro", cad.origen));
    hl.appendChild(el("h2", null, "Repercusiones · " + cad.entidad));
    head.appendChild(hl);
    var chips = el("div", "vt-chips");
    chips.appendChild(chip(cad.st, cad.estadoTxt, cad.g));
    chips.appendChild(chip("", cad.sobres.length + (cad.sobres.length === 1 ? " sobre" : " sobres")));
    head.appendChild(chips);
    inspEl.appendChild(head);

    inspEl.appendChild(barraRuta(niv, [
      { n: 1, label: "1. Panorama" },
      { n: 2, label: "2. Cronología y efectos" },
      { n: 3, label: "3. Acción acotada" }
    ], function (nuevo) { cb.alCambiarNivel(nuevo); }));

    if (niv === 1) {
      var box = el("div", "mesa-prop");
      box.appendChild(el("p", "dec-tit", cad.repercusion));
      box.appendChild(el("p", "nota", "Cadena construida desde sobres verificados bajo contrato event-envelope/1. No mezcla números de la corrida simulada."));
      inspEl.appendChild(box);

      inspEl.appendChild(el("p", "micro vt-grupo", "Hitos marcables de la cadena"));
      var rgrid = el("div", "mesa-ramas");
      cad.sobres.slice(0, 3).forEach(function (s) {
        var card = el("button", "mesa-rama-card");
        card.type = "button";
        var top = el("div", "mesa-rcard-top");
        top.appendChild(chip(s.clase === "undo" || s.clase === "alert" ? "alert" : s.clase === "signature" ? "note" : "ok",
          (CLASE_SOBRE[s.clase] || s.clase) + " #" + s.seq));
        top.appendChild(el("span", "mesa-pcard-go", "Profundizar →"));
        card.appendChild(top);
        card.appendChild(el("strong", null, s.tipo));
        card.appendChild(el("span", "mesa-pcard-r", s.resumen));
        card.addEventListener("click", function () { cb.alCambiarNivel(2); });
        rgrid.appendChild(card);
      });
      inspEl.appendChild(rgrid);

      var foot1 = el("div", "mesa-gate");
      var ac1 = el("div", "acciones");
      ac1.appendChild(boton("Ver cronología completa →", function () { cb.alCambiarNivel(2); }, "gd-btn--pri"));
      ac1.appendChild(boton("Ir a acciones →", function () { cb.alCambiarNivel(3); }));
      foot1.appendChild(ac1);
      inspEl.appendChild(foot1);
      return;
    }

    if (niv === 2) {
      inspEl.appendChild(el("p", "micro vt-grupo", "Cronología ordenada por secuencia (#seq)"));
      var ol = el("ol", "mesa-cadena");
      cad.sobres.forEach(function (s) {
        var li = el("li", "mesa-cadena-item");
        var st = s.clase === "undo" || s.clase === "alert" || /demoted|blocked_overwrite/.test(s.tipo || "")
          ? "alert" : s.clase === "signature" ? "note" : "ok";
        li.dataset.st = st;
        var top = el("div", "mesa-rcard-top");
        top.appendChild(chip(st, "#" + s.seq + " · " + (CLASE_SOBRE[s.clase] || s.clase)));
        top.appendChild(el("span", "micro", fechaUtc(s.cuando)));
        li.appendChild(top);
        li.appendChild(el("strong", null, s.resumen));
        li.appendChild(el("span", "mesa-pcard-r",
          "Tipo: " + s.tipo + " · Rol: " + (s.rol || "—") + (s.firma ? " · Firma: " + s.firma : " · Sin firma")));
        ol.appendChild(li);
      });
      inspEl.appendChild(ol);

      var foot2 = el("div", "mesa-gate");
      var ac2 = el("div", "acciones");
      ac2.appendChild(boton("← Volver a Panorama", function () { cb.alCambiarNivel(1); }));
      ac2.appendChild(boton("Pasar a acción →", function () { cb.alCambiarNivel(3); }, "gd-btn--pri"));
      foot2.appendChild(ac2);
      inspEl.appendChild(foot2);
      return;
    }

    var gate = el("div", "mesa-gate");
    gate.appendChild(el("p", "mesa-gate-res", "Acciones acotadas sobre esta cadena (event-envelope/1, solo lectura en prototipo):"));
    var ac3 = el("div", "acciones");
    ac3.appendChild(boton("Ver límites en Plataforma", function () { cb.ir("plataforma"); }, "gd-btn--pri"));
    ac3.appendChild(boton("Ver módulo en Procedencia", function () { cb.irAModulo("Kern"); }));
    ac3.appendChild(boton("Consultar en rama aislada", function () {
      cb.simularRama(cad.entidad, "¿Qué pasó en la cadena de " + cad.entidad + "?");
    }));
    ac3.appendChild(boton("← Volver a cronología", function () { cb.alCambiarNivel(2); }));
    gate.appendChild(ac3);
    gate.appendChild(el("p", "vt-nota", "La compuerta de escritura real (writeback y reversión) vive en Kern / Núcleo común. Este prototipo no escribe en el ERP."));
    inspEl.appendChild(gate);
  }

  function renderDetalleRamaKern(v, rama, ctxRef, notaP) {
    var wrap = el("div", "mesa-rama-det");
    var host = null;
    if (rama === "demanda") {
      var evBox = el("div", "mesa-evid");
      host = el("div");
      evBox.appendChild(host);
      if (notaP) evBox.appendChild(notaP);
      ctxRef.marca(evBox, v.tp.fuentes);
      wrap.appendChild(evBox);

      var demBox = el("div", "mesa-prop");
      demBox.appendChild(el("p", "dec-tit", v.tp.n + " · " + v.sku));
      var paresDem = [
        ["Medición actual", v.valorTxt + " " + v.unidad + " (" + v.rotulo + ")", true],
        ["Regla del monitor", v.tp.regla],
        ["Lectura de serie", v.linea]
      ];
      var cam = cambioDeSku(v.sku);
      if (cam) paresDem.push(["Cambio semanal", cam.texto]);
      demBox.appendChild(dl(paresDem));
      wrap.appendChild(demBox);
      return { nodo: wrap, host: host };
    }

    if (rama === "transito") {
      var pedidos = N.enCaminoDe[v.sku] || [];
      var info = N.skuInfo[v.sku] || null;
      var prov = info ? N.proveedores.filter(function (pv) { return pv.nombre === info.proveedor; })[0] || null : null;
      var trBox = el("div", "mesa-prop");
      trBox.appendChild(el("p", "dec-tit", "Tránsito, cruce Narvi y proveedor"));
      if (v.prop && v.prop.cruce) {
        var pc = el("p", "vt-p dec-cruce", v.prop.cruce.txt);
        if (v.prop.cruce.st) pc.dataset.st = v.prop.cruce.st;
        trBox.appendChild(pc);
      }
      var paresTr = [];
      if (pedidos.length) {
        pedidos.forEach(function (q, idx) {
          paresTr.push([
            "Pedido " + (idx + 1),
            U.num(q.unidades, 0) + " u · pedido " + q.pedido_en + " · prometido " + q.prometido_en +
              (q.vencido_semanas ? " (vencido " + q.vencido_semanas + " sem.)" : " (faltan " + q.semanas_para_lo_prometido + " sem.)"),
            true
          ]);
        });
      } else {
        paresTr.push(["Pedidos en camino", "Sin órdenes abiertas en tránsito en esta corrida."]);
      }
      if (info) paresTr.push(["Proveedor asignado", info.proveedor + " · lead prometido " + info.lead_prometido_semanas + " sem."]);
      if (prov) {
        paresTr.push([
          "Cumplimiento histórico",
          prov.a_tiempo + " de " + prov.entregas + " a tiempo · atraso medio " +
            (prov.atraso_medio_semanas == null ? "sin dato" : U.num(prov.atraso_medio_semanas, 1) + " sem.")
        ]);
      }
      trBox.appendChild(dl(paresTr));
      wrap.appendChild(trBox);
      return { nodo: wrap, host: null };
    }

    var p = v.prop;
    if (p) {
      var propBox = el("div", "mesa-prop");
      propBox.appendChild(el("p", "dec-tit", p.titular));
      propBox.appendChild(dl(p.lineas));
      if (p.avisos && p.avisos.length) {
        propBox.appendChild(el("p", "micro vt-grupo", "Lo que advierte el motor"));
        var ul = el("ul", "dec-avisos");
        p.avisos.forEach(function (t) { ul.appendChild(el("li", null, t)); });
        propBox.appendChild(ul);
      }
      wrap.appendChild(propBox);
    }

    var retBox = el("div", "mesa-prop");
    retBox.appendChild(el("p", "dec-tit", "Frescura del dato y gobernanza"));
    var paresPol = (v.tp.fuentes || []).map(function (k) {
      var f = N.retraso.porClave[k];
      return f ? [f.nombre, f.txt + (f.semana ? " (" + f.semana + ")" : ""), false] : [k, "sin fuente", false];
    });
    var sobSku = (N.sobres || []).filter(function (s) {
      return (s.objetos || []).some(function (o) { return normalizarEntidad(o.id) === v.sku; });
    });
    paresPol.push([
      "Sobres event-envelope/1",
      sobSku.length ? sobSku.map(function (s) { return "#" + s.seq + " " + s.tipo; }).join(", ")
        : "Sin sobres específicos vinculados a " + v.sku + "."
    ]);
    retBox.appendChild(dl(paresPol));
    wrap.appendChild(retBox);
    return { nodo: wrap, host: null };
  }

  function renderKernNivel1(inspEl, v, rec, ctxRef, notaP, cb) {
    var evN1 = el("div", "mesa-evid");
    evN1.appendChild(notaP);
    ctxRef.marca(evN1, v.tp.fuentes);
    inspEl.appendChild(evN1);

    inspEl.appendChild(el("p", "micro vt-grupo", "Profundizar por ángulo (clic para entrar al Nivel 2)"));
    var rgrid = el("div", "mesa-ramas");
    ramasKern(v).forEach(function (rm) {
      var card = el("button", "mesa-rama-card");
      card.type = "button";
      card.dataset.rama = rm.clave;
      var top = el("div", "mesa-rcard-top");
      top.appendChild(chip(rm.st, rm.chipTxt));
      top.appendChild(el("span", "mesa-pcard-go", "Profundizar →"));
      card.appendChild(top);
      card.appendChild(el("strong", null, rm.titulo));
      card.appendChild(el("span", "mesa-pcard-r", rm.resumen));
      card.addEventListener("click", function () { cb.irNivel(2, rm.clave); });
      rgrid.appendChild(card);
    });
    inspEl.appendChild(rgrid);

    var gate1 = el("div", "mesa-gate");
    gate1.appendChild(el("p", "mesa-gate-res", rec.etiqueta + " (Recomendado): " + rec.titulo));
    var ac1 = el("div", "acciones");
    ac1.appendChild(boton("Ir a los 3 caminos y decidir →", function () { cb.irNivel(3); }, "gd-btn--pri"));
    ac1.appendChild(boton("Abrir ficha", function () { cb.abrirFicha(); }));
    gate1.appendChild(ac1);
    inspEl.appendChild(gate1);
  }

  function renderKernNivel2(inspEl, v, ramaActual, ctxRef, notaP, cb) {
    var subtabs = el("div", "mesa-subtabs");
    subtabs.setAttribute("role", "group");
    subtabs.setAttribute("aria-label", "Ángulo de análisis");
    ramasKern(v).forEach(function (rm) {
      var b = boton(rm.titulo, function () { cb.irNivel(2, rm.clave); }, "gd-btn--s");
      b.dataset.rama = rm.clave;
      b.setAttribute("aria-pressed", String(rm.clave === ramaActual));
      subtabs.appendChild(b);
    });
    inspEl.appendChild(subtabs);

    var det = renderDetalleRamaKern(v, ramaActual, ctxRef, notaP);
    inspEl.appendChild(det.nodo);

    var gate2 = el("div", "mesa-gate"), ac2 = el("div", "acciones");
    ac2.appendChild(boton("← Volver a Panorama", function () { cb.irNivel(1); }));
    ac2.appendChild(boton("Pasar a los 3 caminos →", function () { cb.irNivel(3); }, "gd-btn--pri"));
    gate2.appendChild(ac2);
    inspEl.appendChild(gate2);
    return det.host;
  }

  function renderSobreInspector(inspEl, s, nivelActual, cb) {
    var niv = clampNivel(nivelActual);
    inspEl.textContent = "";
    var head = el("div", "mesa-insp-h"), hl = el("div");
    hl.appendChild(el("p", "micro", s.modulo + " · event-envelope/1 verificado"));
    hl.appendChild(el("h2", null, s.tipo));
    head.appendChild(hl);
    head.appendChild(chip(s.st, s.clase === "alert" ? "Alerta verificada" : "Propuesta verificada", s.g));
    inspEl.appendChild(head);

    inspEl.appendChild(barraRuta(niv, [
      { n: 1, label: "1. Panorama" },
      { n: 2, label: "2. Evidencia del sobre" },
      { n: 3, label: "3. Acción acotada" }
    ], function (nuevo) { cb.irNivel(nuevo); }));

    if (niv === 1) {
      var box = el("div", "mesa-prop"), chips = el("div", "vt-chips");
      chips.appendChild(chip("", "productor: " + s.productorNombre));
      chips.appendChild(chip("", "sobre #" + s.seq));
      if (s.rol && s.rol !== "—") chips.appendChild(chip("note", "rol: " + s.rol));
      box.appendChild(chips);
      box.appendChild(el("p", "dec-tit", s.resumen));
      inspEl.appendChild(box);
      var f1 = el("div", "mesa-gate"), ac1 = el("div", "acciones");
      ac1.appendChild(boton("Ver evidencia y objetos →", function () { cb.irNivel(2); }, "gd-btn--pri"));
      ac1.appendChild(boton("Ir a acciones →", function () { cb.irNivel(3); }));
      f1.appendChild(ac1);
      inspEl.appendChild(f1);
      return;
    }

    if (niv === 2) {
      var objs = s.objetos && s.objetos.length ? s.objetos.map(function (o) { return (o.type ? o.type + ": " : "") + o.id; }).join(", ") : "—";
      var det = el("div", "mesa-prop");
      det.appendChild(dl([
        ["Módulo origen", s.modulo],
        ["Fecha del sobre", s.cuando ? s.cuando.replace("T", " ").replace("Z", " UTC") : "—", true],
        ["Objetos vinculados", objs, true],
        ["Rol", s.rol || "—"],
        ["Contrato", "event-envelope/1 sin sellos de escritura"]
      ]));
      inspEl.appendChild(det);
      var f2 = el("div", "mesa-gate"), ac2 = el("div", "acciones");
      ac2.appendChild(boton("← Volver a Panorama", function () { cb.irNivel(1); }));
      ac2.appendChild(boton("Pasar a acción →", function () { cb.irNivel(3); }, "gd-btn--pri"));
      f2.appendChild(ac2);
      inspEl.appendChild(f2);
      return;
    }

    var gate = el("div", "mesa-gate");
    gate.appendChild(el("p", "mesa-gate-res", "Acciones acotadas sobre este hallazgo multi-módulo:"));
    var ac = el("div", "acciones");
    if (s.modulo) ac.appendChild(boton("Ver módulo en Procedencia", function () { cb.irAModulo(s.modulo); }, "gd-btn--pri"));
    if (s.productor === "mesa-de-negociacion" || s.productor === "kern") ac.appendChild(boton("Abrir Ensayo", function () { cb.ir("ensayo"); }));
    ac.appendChild(boton("Consultar en rama aislada", function () {
      cb.simularRama(s.modulo + " · #" + s.seq, "¿Qué reportó " + s.modulo + " en «" + s.tipo + "»?");
    }));
    ac.appendChild(boton("← Volver a evidencia", function () { cb.irNivel(2); }));
    gate.appendChild(ac);
    inspEl.appendChild(gate);
  }

  return {
    MAX_NIVELES: MAX_NIVELES,
    clampNivel: clampNivel,
    construirRepercusiones: construirRepercusiones,
    buscarCadena: buscarCadena,
    cambioDeSku: cambioDeSku,
    renderFranjaRepercusiones: renderFranjaRepercusiones,
    barraRuta: barraRuta,
    ramasKern: ramasKern,
    renderCadenaInspector: renderCadenaInspector,
    renderDetalleRamaKern: renderDetalleRamaKern,
    renderKernNivel1: renderKernNivel1,
    renderKernNivel2: renderKernNivel2,
    renderSobreInspector: renderSobreInspector
  };
})();
