/* Mesa fija por capas (Capa 2): perspectiva única activa a la vez, barra de cambio de perspectiva,
   inspector anclado con giros sugeridos, 3 caminos y cajón secundario colapsable. */
window.MESA = (function () {
  "use strict";
  var U = window.NU, N = window.NARVI;
  var $ = U.$, el = U.el;

  var perspectivaActual = "firmas";
  var filtroActual = "pendientes";
  var sobreSelId = null;
  var cadenaSelId = null;
  var repSelId = null;
  var preguntaActivaId = null;
  var nivelActual = 1;
  var ramaActual = "demanda";
  var pendienteNivel = null;
  var caminoPorId = {};
  var mesaPico = null;
  var ctxRef = null;
  var barraPerspEl = null;
  var cuerpoEl = null;
  var inspEl = null;
  var colaUl = null;
  var filtroBtns = {};

  function P() { return window.PERSPECTIVAS; }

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

  function sobrePorId(id) {
    var xs = P().sobresAccionables();
    for (var i = 0; i < xs.length; i++) if (xs[i].id === id) return xs[i];
    return null;
  }

  function itemsPorFiltro(clave) {
    if (clave === "cruce") {
      return N.cruce.filter(function (x) { return x.clase !== "alcanza"; }).map(function (x) { return x.v; });
    }
    if (clave === "modulos") return P().sobresAccionables();
    if (clave === "todas") return N.alertas;
    return N.pendientes;
  }

  function etiquetaFocoActual() {
    if (cadenaSelId) {
      var cad = window.REPERCUSIONES.buscarCadena(cadenaSelId);
      if (cad) return cad.entidad + " · " + cad.estadoTxt;
    }
    if (sobreSelId) {
      var s = sobrePorId(sobreSelId);
      if (s) return s.modulo + " · " + s.tipo;
    }
    var id = ctxRef && ctxRef.estado ? ctxRef.estado.sel : (N.pendientes[0] && N.pendientes[0].id);
    var v = id && N.porId[id];
    return v ? v.sku + " · " + v.tp.corto : "Sin excepción activa";
  }

  function irNivel(n, rama) {
    nivelActual = window.REPERCUSIONES.clampNivel(n);
    if (rama) ramaActual = rama;
    pintarInspector();
  }

  function enfocarCadena(cadId, nivel) {
    sobreSelId = null;
    repSelId = null;
    cadenaSelId = cadId;
    nivelActual = window.REPERCUSIONES.clampNivel(nivel || 1);
    sincronizarSeleccionCola();
    pintarInspector();
    sincronizarFocoApoyo();
  }

  function sincronizarFocoApoyo() {
    var f = $("#rama-foco");
    if (f) f.textContent = "Foco: " + etiquetaFocoActual();
  }

  function estaApoyoAbierto() {
    var gd = $("#gd");
    return !!(gd && gd.dataset.apoyo === "abierto");
  }

  function abrirApoyo(abrir) {
    var gd = $("#gd"), on = !!abrir;
    if (!gd) return false;
    gd.dataset.apoyo = on ? "abierto" : "cerrado";
    var ask = $("#ask");
    if (ask) ask.setAttribute("aria-expanded", String(on));
    var b = $("#ask-b");
    if (on && b) { b.hidden = true; b.textContent = ""; }
    sincronizarFocoApoyo();
    if (on) {
      setTimeout(function () {
        var q = $("#q");
        if (q && !U.ANGOSTO.matches) q.focus();
      }, 20);
    }
    return on;
  }

  function alternarApoyo() {
    return abrirApoyo(!estaApoyoAbierto());
  }

  function simularRama(etiqueta, preguntaOpcional) {
    abrirApoyo(true);
    if (window.GOB && window.GOB.nuevaRama) window.GOB.nuevaRama(etiqueta || etiquetaFocoActual());
    if (preguntaOpcional && window.GOB && window.GOB.preguntar) window.GOB.preguntar(preguntaOpcional);
  }

  function preguntasProactivas() {
    return P().preguntasProactivas();
  }

  function caminosDe(v) {
    return P().caminosDe(v);
  }

  function destruir() {
    if (mesaPico) {
      mesaPico.destroy();
      mesaPico = null;
    }
  }

  function sincronizarSeleccionCola() {
    if (colaUl) {
      Array.prototype.forEach.call(colaUl.querySelectorAll("[data-id]"), function (b) {
        b.setAttribute("aria-pressed", String(!sobreSelId && !cadenaSelId && ctxRef && b.dataset.id === ctxRef.estado.sel));
      });
      Array.prototype.forEach.call(colaUl.querySelectorAll("[data-sobre-id]"), function (b) {
        b.setAttribute("aria-pressed", String(b.dataset.sobreId === sobreSelId));
      });
    }
    Array.prototype.forEach.call(document.querySelectorAll("#repercusiones [data-cadena-id]"), function (b) {
      b.setAttribute("aria-pressed", String(b.dataset.cadenaId === cadenaSelId));
    });
    Array.prototype.forEach.call(document.querySelectorAll("#repercusiones [data-rep-id]"), function (b) {
      b.setAttribute("aria-pressed", String(!cadenaSelId && b.dataset.repId === repSelId));
    });
    Array.prototype.forEach.call(document.querySelectorAll("#preguntas-clave [data-preg-id]"), function (b) {
      b.setAttribute("aria-pressed", String(b.dataset.pregId === preguntaActivaId));
    });
  }

  function pintarCola() {
    if (!colaUl || !ctxRef || perspectivaActual !== "firmas") return;
    colaUl.textContent = "";
    Object.keys(filtroBtns).forEach(function (k) {
      filtroBtns[k].setAttribute("aria-pressed", String(k === filtroActual));
    });
    var items = itemsPorFiltro(filtroActual);
    if (!items.length) {
      var liV = el("li");
      liV.appendChild(el("p", "nota", "Sin excepciones en este filtro."));
      colaUl.appendChild(liV);
      return;
    }
    if (filtroActual === "modulos") {
      items.forEach(function (s) {
        var li = el("li");
        li.appendChild(P().filaSobre(s, sobreSelId, function (elegido) {
          sobreSelId = elegido.id;
          cadenaSelId = null;
          repSelId = null;
          nivelActual = 1;
          sincronizarSeleccionCola();
          pintarInspector();
          sincronizarFocoApoyo();
        }));
        colaUl.appendChild(li);
      });
      return;
    }
    items.forEach(function (v) {
      var li = el("li");
      var row = ctxRef.filaAlerta(v);
      row.setAttribute("aria-pressed", String(!sobreSelId && !cadenaSelId && v.id === ctxRef.estado.sel));
      row.addEventListener("click", function () { sobreSelId = null; cadenaSelId = null; repSelId = null; });
      li.appendChild(row);
      colaUl.appendChild(li);
    });
  }

  function ejecutarGiro(sug) {
    if (!sug || !ctxRef) return;
    if (sug.accion === "nivel") {
      irNivel(sug.nivel, sug.rama);
      return;
    }
    if (sug.accion === "perspectiva") {
      cambiarPerspectiva(sug.perspectiva);
      return;
    }
    if (sug.accion === "filtro") {
      perspectivaActual = "firmas";
      filtroActual = sug.filtro || "modulos";
      var xs = P().sobresAccionables();
      sobreSelId = filtroActual === "modulos" && xs.length ? xs[0].id : null;
      cadenaSelId = null;
      repSelId = null;
      nivelActual = 1;
      pintarCuerpo();
      return;
    }
    if (sug.accion === "ayer_sku") {
      var repDatos = window.REPERCUSIONES.construirRepercusiones();
      var semHit = repDatos.semanal.filter(function (it) { return it.sku === sug.sku; })[0] || null;
      perspectivaActual = "ayer";
      if (semHit) {
        repSelId = semHit.id;
        cadenaSelId = null;
        sobreSelId = null;
        if (semHit.alertaId && N.porId[semHit.alertaId]) ctxRef.estado.sel = semHit.alertaId;
        nivelActual = 2;
        ramaActual = "demanda";
      } else if (sug.cadenaId) {
        cadenaSelId = sug.cadenaId;
        repSelId = null;
        sobreSelId = null;
        nivelActual = 1;
      }
      pintarCuerpo();
      return;
    }
    if (sug.accion === "enfocar_sku" && sug.alertaId && N.porId[sug.alertaId]) {
      var enPend = N.pendientes.some(function (x) { return x.id === sug.alertaId; });
      perspectivaActual = "firmas";
      filtroActual = enPend ? "pendientes" : "todas";
      sobreSelId = null;
      cadenaSelId = null;
      repSelId = null;
      nivelActual = 1;
      ramaActual = "demanda";
      ctxRef.estado.sel = sug.alertaId;
      pintarCuerpo();
      return;
    }
    if (sug.accion === "cadena" && sug.cadenaId) {
      enfocarCadena(sug.cadenaId, 1);
    }
  }

  function insertarGiros(ctx) {
    if (!inspEl || !P()) return;
    var giros = P().renderSugerenciasPerspectiva(ctx, ejecutarGiro);
    if (!giros) return;
    var ruta = inspEl.querySelector(".mesa-ruta");
    if (ruta && ruta.parentNode === inspEl) inspEl.insertBefore(giros, ruta.nextSibling);
    else inspEl.appendChild(giros);
  }

  function renderKernInspector(v) {
    if (!inspEl || !ctxRef || !v) return;
    var R = window.REPERCUSIONES, niv = R.clampNivel(nivelActual);
    destruir();
    inspEl.textContent = "";

    var herr = v.reg ? (N.HERR[v.reg.herramienta] || v.reg.herramienta) : "sin ruta";
    var head = el("div", "mesa-insp-h"), hl = el("div");
    hl.appendChild(el("p", "micro", v.tp.n + " · " + herr));
    hl.appendChild(el("h2", null, "Decisión · " + v.sku));
    head.appendChild(hl);

    var chips = el("div", "vt-chips");
    chips.appendChild(chip(v.sv.st, "gravedad " + v.sv.t, v.sv.g));
    var quedan = N.minutosParaVencer(v.reg);
    var stVent = quedan != null && quedan < 0 ? "alert" : "note";
    var txtVent = v.reg ? v.reg.nivel + " · " : "";
    if (quedan == null) txtVent += "ventana " + N.ventanaMin + " min";
    else if (quedan >= 0) txtVent += quedan < 1 ? "vence < 1 min" : "vence " + quedan + " min";
    else txtVent += "vencida";
    chips.appendChild(chip(stVent, txtVent));
    head.appendChild(chips);
    inspEl.appendChild(head);

    inspEl.appendChild(R.barraRuta(niv, [
      { n: 1, label: "1. Panorama" },
      { n: 2, label: "2. Causas y cruces" },
      { n: 3, label: "3. Decisión" }
    ], function (nuevo) { irNivel(nuevo); }));

    insertarGiros({
      tipo: "kern",
      v: v,
      nivel: niv,
      rama: ramaActual,
      perspectiva: perspectivaActual,
      filtro: filtroActual,
      sobresCount: P().sobresAccionables().length
    });

    var notaP = P().construirNotaCausal(v);
    var caminos = caminosDe(v);
    var rec = caminos.filter(function (c) { return c.recomendado; })[0] || caminos[0];
    if (!caminoPorId[v.id]) caminoPorId[v.id] = rec.clave;

    if (niv === 1) {
      R.renderKernNivel1(inspEl, v, rec, ctxRef, notaP, {
        irNivel: irNivel,
        abrirFicha: function () { window.VENTANAS.sku(v.sku); }
      });
      return;
    }

    if (niv === 2) {
      var host = R.renderKernNivel2(inspEl, v, ramaActual, ctxRef, notaP, { irNivel: irNivel });
      if (host) mesaPico = window.createPeakChart(host, ctxRef.opcionesPico(v, false));
      return;
    }

    var evN3 = el("div", "mesa-evid");
    evN3.appendChild(notaP);
    ctxRef.marca(evN3, v.tp.fuentes);
    inspEl.appendChild(evN3);

    inspEl.appendChild(el("p", "micro vt-grupo", "Tres caminos acotados"));
    var camWrap = el("div", "mesa-caminos");
    var gateRes = el("p", "mesa-gate-res");
    var motivoWrap = el("div", "mesa-motivo");
    motivoWrap.hidden = true;

    function actualizarCaminoUI() {
      var sel = caminoPorId[v.id];
      var elegido = caminos.filter(function (c) { return c.clave === sel; })[0] || caminos[0];
      Array.prototype.forEach.call(camWrap.querySelectorAll(".mesa-camino"), function (b) {
        var activo = b.dataset.clave === sel;
        b.dataset.sel = activo ? "1" : "0";
        b.setAttribute("aria-pressed", String(activo));
      });
      gateRes.textContent = "Camino elegido: " + elegido.titulo;
      motivoWrap.hidden = sel !== "postergar";
    }

    caminos.forEach(function (c) {
      var b = el("button", "mesa-camino");
      b.type = "button";
      b.dataset.clave = c.clave;
      if (c.recomendado) b.dataset.rec = "1";
      var top = el("div", "mesa-camino-top");
      top.appendChild(el("span", "micro", c.etiqueta));
      if (c.recomendado) top.appendChild(chip("ok", "Recomendado"));
      b.appendChild(top);
      b.appendChild(el("strong", null, c.titulo));
      b.appendChild(el("span", "mesa-camino-d", c.detalle));
      b.addEventListener("click", function () {
        caminoPorId[v.id] = c.clave;
        actualizarCaminoUI();
        if (c.clave === "postergar") { var inp = $("#mesa-motivo-in"); if (inp) inp.focus(); }
      });
      camWrap.appendChild(b);
    });
    inspEl.appendChild(camWrap);

    var gate = el("div", "mesa-gate"), aviso = el("p", "vt-nota");
    gate.appendChild(gateRes);
    aviso.hidden = true;

    var ac = el("div", "acciones");
    ac.appendChild(boton("Firmar en el Cockpit", function () {
      aviso.hidden = false;
      aviso.textContent = "En el producto, esto abre la tarjeta de firma del Cockpit. Este prototipo no firma.";
      if (window.PLATAFORMA) window.PLATAFORMA.anotar("info", "firma pedida para " + v.sku + ": el prototipo no firma");
    }, "gd-btn--pri"));
    ac.appendChild(boton("Simular en rama aislada", function () { simularRama(v.sku, "Explicame la alerta de " + v.sku); }));
    ac.appendChild(boton("No ahora", function () {
      caminoPorId[v.id] = "postergar";
      actualizarCaminoUI();
      var inp = $("#mesa-motivo-in");
      if (inp) inp.focus();
    }));
    ac.appendChild(boton("Abrir ficha", function () { window.VENTANAS.sku(v.sku); }));
    ac.appendChild(boton("← Volver a causas", function () { irNivel(2); }));
    gate.appendChild(ac);
    gate.appendChild(aviso);

    var mForm = el("form", "mesa-motivo-f"), mIn = el("input"), mBtn = el("button", "gd-btn gd-btn--s gd-btn--pri", "Guardar motivo"), mOk = el("p", "vt-nota");
    mIn.id = "mesa-motivo-in"; mIn.type = "text"; mIn.placeholder = "Motivo breve para postergar " + v.sku + "…";
    mIn.setAttribute("aria-label", "Motivo para postergar " + v.sku);
    mBtn.type = "submit"; mOk.hidden = true;
    mForm.appendChild(mIn); mForm.appendChild(mBtn);
    mForm.addEventListener("submit", function (e) {
      e.preventDefault();
      var txt = mIn.value.trim();
      if (!txt) return;
      mIn.value = ""; mOk.hidden = false;
      mOk.textContent = "Motivo registrado junto a " + v.sku + ": «" + txt + "».";
      if (window.PLATAFORMA) window.PLATAFORMA.anotar("info", "motivo en " + v.sku + ": " + txt);
    });
    motivoWrap.appendChild(mForm); motivoWrap.appendChild(mOk);
    gate.appendChild(motivoWrap);
    inspEl.appendChild(gate);
    actualizarCaminoUI();
  }

  function pintarInspector() {
    if (!inspEl || !ctxRef || perspectivaActual === "tendencia") return;
    if (cadenaSelId) {
      var cad = window.REPERCUSIONES.buscarCadena(cadenaSelId);
      if (cad) {
        destruir();
        window.REPERCUSIONES.renderCadenaInspector(inspEl, cad, nivelActual, {
          alCambiarNivel: function (nuevo) { irNivel(nuevo); },
          ir: ctxRef.ir,
          irAModulo: ctxRef.irAModulo,
          simularRama: simularRama
        });
        insertarGiros({ tipo: "cadena", cad: cad, perspectiva: perspectivaActual });
        return;
      }
      cadenaSelId = null;
    }
    if (sobreSelId) {
      var s = sobrePorId(sobreSelId);
      if (s) {
        destruir();
        window.REPERCUSIONES.renderSobreInspector(inspEl, s, nivelActual, {
          irNivel: irNivel, ir: ctxRef.ir, irAModulo: ctxRef.irAModulo, simularRama: simularRama
        });
        insertarGiros({ tipo: "sobre", s: s, perspectiva: perspectivaActual });
        return;
      }
      sobreSelId = null;
    }
    var v = N.porId[ctxRef.estado.sel] || N.pendientes[0] || N.alertas[0];
    if (v) renderKernInspector(v);
    else {
      destruir();
      inspEl.textContent = "";
      inspEl.appendChild(el("p", "nota", "No hay excepciones para mostrar en esta corrida."));
    }
  }

  function actualizarInspector(id) {
    if (!ctxRef) return;
    if (perspectivaActual === "tendencia") perspectivaActual = "firmas";
    if (!inspEl) { pintarCuerpo(); return; }
    sobreSelId = null;
    cadenaSelId = null;
    repSelId = null;
    if (pendienteNivel) {
      nivelActual = window.REPERCUSIONES.clampNivel(pendienteNivel.nivel);
      ramaActual = pendienteNivel.rama;
      pendienteNivel = null;
    } else {
      nivelActual = 1;
    }
    sincronizarSeleccionCola();
    if (id && N.porId[id]) renderKernInspector(N.porId[id]);
    sincronizarFocoApoyo();
  }

  function alCambiarPeriodo() {
    if (!mesaPico || sobreSelId || cadenaSelId || !ctxRef) return;
    var v = N.porId[ctxRef.estado.sel];
    if (v) mesaPico.set(ctxRef.opcionesPico(v, false));
  }

  function construirPanelFirmas() {
    var pCola = el("section", "gd-card mesa-cola");
    var cHead = el("div", "panel-h"), chl = el("div");
    var nPend = N.pendientes.length;
    chl.appendChild(el("h2", null, nPend + (nPend === 1 ? " excepción en mesa" : " excepciones en mesa")));
    chl.appendChild(el("p", "sub", "Ordenadas por gravedad y urgencia de cobertura"));
    cHead.appendChild(chl);
    pCola.appendChild(cHead);

    var filtros = el("div", "mesa-filtros");
    filtros.setAttribute("role", "group");
    filtros.setAttribute("aria-label", "Filtrar excepciones");
    filtroBtns = {};
    [
      ["pendientes", "Pendientes", N.pendientes.length],
      ["cruce", "Cruce crítico", itemsPorFiltro("cruce").length],
      ["modulos", "Otros módulos", P().sobresAccionables().length],
      ["todas", "Todas", N.alertas.length]
    ].forEach(function (f) {
      var b = el("button", "gd-btn gd-btn--s", f[1] + " (" + f[2] + ")");
      b.type = "button";
      b.setAttribute("aria-pressed", String(f[0] === filtroActual));
      b.addEventListener("click", function () {
        filtroActual = f[0];
        if (f[0] === "modulos") {
          var xs = P().sobresAccionables();
          sobreSelId = xs.length ? xs[0].id : null;
        } else {
          sobreSelId = null;
          var list = itemsPorFiltro(f[0]);
          if (list.length && (!ctxRef.estado.sel || !list.some(function (x) { return x.id === ctxRef.estado.sel; }))) {
            ctxRef.estado.sel = list[0].id;
          }
        }
        cadenaSelId = null;
        repSelId = null;
        nivelActual = 1;
        pintarCola();
        pintarInspector();
        sincronizarFocoApoyo();
      });
      filtroBtns[f[0]] = b;
      filtros.appendChild(b);
    });
    pCola.appendChild(filtros);

    colaUl = el("ul", "cola mesa-lista");
    colaUl.setAttribute("aria-label", "Cola de excepciones");
    pCola.appendChild(colaUl);

    var pieCola = el("div", "mesa-cola-pie");
    var acCola = el("div", "acciones");
    acCola.appendChild(boton("Ver las " + N.alertas.length + " en Registro", function () { ctxRef.ir("registro"); }));
    pieCola.appendChild(acCola);
    pieCola.appendChild(el("div", "sep"));
    ctxRef.niveles(pieCola);
    pCola.appendChild(pieCola);
    ctxRef.marca(pCola, ["stock", "politica", "en_transito"]);
    return pCola;
  }

  function aplicarPreguntaEnInspector(q) {
    if (!q || !ctxRef) return;
    preguntaActivaId = q.id;
    sobreSelId = null;
    cadenaSelId = null;
    repSelId = null;
    if (q.sobreId) {
      sobreSelId = q.sobreId;
      nivelActual = 1;
    } else if (q.selId && N.porId[q.selId]) {
      ctxRef.estado.sel = q.selId;
      nivelActual = 2;
      ramaActual = q.id === "vencidos" ? "transito" : q.id === "politica" ? "politica" : "demanda";
    }
    sincronizarSeleccionCola();
    pintarInspector();
    sincronizarFocoApoyo();
  }

  function pulsoResumen(repDatos) {
    var r = N.resumenCruce;
    return repDatos.semanal.length + " cambios ayer · " + r.vencidos + " vencidos · " + r.sinPedido + " sin pedido";
  }

  function pintarCuerpo() {
    if (!cuerpoEl || !ctxRef) return;
    destruir();
    cuerpoEl.textContent = "";
    colaUl = null;
    inspEl = null;

    var repDatos = window.REPERCUSIONES.construirRepercusiones();
    if (barraPerspEl) P().sincronizarBarra(barraPerspEl, perspectivaActual, pulsoResumen(repDatos));

    if (perspectivaActual === "tendencia") {
      var th = el("div", "mesa-tend-h");
      var thl = el("div");
      thl.appendChild(el("h2", null, "Cruce con pedidos y tendencia semanal"));
      thl.appendChild(el("p", "sub", "Pedidos en camino y evolución de alertas sin tapar la bandeja operativa."));
      th.appendChild(thl);
      th.appendChild(boton("← Volver a Para firmar hoy", function () { cambiarPerspectiva("firmas"); }, "gd-btn--s"));
      cuerpoEl.appendChild(th);

      var res = el("div", "mesa-resumen");
      res.appendChild(ctxRef.tCruce());
      res.appendChild(ctxRef.tBarras());
      cuerpoEl.appendChild(res);
      return;
    }

    var grid = el("div", "mesa-grid");

    if (perspectivaActual === "ayer") {
      if (!cadenaSelId && !repSelId) {
        if (repDatos.semanal.length) {
          repSelId = repDatos.semanal[0].id;
          if (repDatos.semanal[0].alertaId && N.porId[repDatos.semanal[0].alertaId]) {
            ctxRef.estado.sel = repDatos.semanal[0].alertaId;
            nivelActual = 2;
            ramaActual = "demanda";
          }
        } else if (repDatos.cadenas.length) {
          cadenaSelId = repDatos.cadenas[0].id;
          nivelActual = 1;
        }
      }
      grid.appendChild(P().renderPanelAyer(repDatos, cadenaSelId, repSelId, {
        alElegirCambioSku: function (it) {
          cadenaSelId = null;
          sobreSelId = null;
          repSelId = it.id;
          if (it.alertaId && N.porId[it.alertaId]) {
            ctxRef.estado.sel = it.alertaId;
            nivelActual = 2;
            ramaActual = "demanda";
          } else {
            nivelActual = 1;
          }
          sincronizarSeleccionCola();
          pintarInspector();
          sincronizarFocoApoyo();
        },
        alElegirCadena: function (cad) {
          enfocarCadena(cad.id, 1);
        }
      }));
    } else if (perspectivaActual === "preguntas") {
      var pregs = preguntasProactivas();
      if (!preguntaActivaId || !pregs.some(function (x) { return x.id === preguntaActivaId; })) {
        if (pregs.length) {
          var q0 = pregs[0];
          preguntaActivaId = q0.id;
          sobreSelId = q0.sobreId || null;
          cadenaSelId = null;
          repSelId = null;
          if (!sobreSelId && q0.selId && N.porId[q0.selId]) {
            ctxRef.estado.sel = q0.selId;
            nivelActual = 2;
            ramaActual = q0.id === "vencidos" ? "transito" : q0.id === "politica" ? "politica" : "demanda";
          } else {
            nivelActual = 1;
          }
        }
      }
      grid.appendChild(P().renderPanelPreguntas(pregs, preguntaActivaId, {
        alElegirPregunta: aplicarPreguntaEnInspector
      }));
    } else {
      grid.appendChild(construirPanelFirmas());
    }

    inspEl = el("section", "gd-card mesa-inspector");
    inspEl.id = "mesa-inspector";
    inspEl.setAttribute("aria-label", "Inspector de decisión");
    grid.appendChild(inspEl);
    cuerpoEl.appendChild(grid);

    if (perspectivaActual === "firmas") pintarCola();
    sincronizarSeleccionCola();
    pintarInspector();
    sincronizarFocoApoyo();
  }

  function cambiarPerspectiva(clave) {
    if (!clave || clave === perspectivaActual) return;
    perspectivaActual = clave;
    if (clave === "firmas") {
      cadenaSelId = null;
      repSelId = null;
      if (filtroActual !== "modulos") sobreSelId = null;
      nivelActual = 1;
    } else if (clave === "ayer") {
      sobreSelId = null;
    }
    pintarCuerpo();
  }

  function vista(montar, ctx) {
    ctxRef = ctx;
    destruir();

    var raiz = el("div", "v-mesa");
    var repDatos = window.REPERCUSIONES.construirRepercusiones();
    var pregs = preguntasProactivas();
    var contadores = {
      firmas: N.pendientes.length,
      ayer: repDatos.semanal.length + repDatos.cadenas.length,
      preguntas: pregs.length,
      tendencia: 0
    };

    barraPerspEl = P().renderBarraPerspectivas(
      perspectivaActual, contadores, pulsoResumen(repDatos), cambiarPerspectiva
    );
    raiz.appendChild(barraPerspEl);

    cuerpoEl = el("div", "mesa-cuerpo");
    cuerpoEl.id = "mesa-cuerpo";
    raiz.appendChild(cuerpoEl);

    montar(function () {
      pintarCuerpo();
    });

    return raiz;
  }

  return {
    vista: vista,
    actualizarInspector: actualizarInspector,
    alCambiarPeriodo: alCambiarPeriodo,
    destruir: destruir,
    abrirApoyo: abrirApoyo,
    alternarApoyo: alternarApoyo,
    estaApoyoAbierto: estaApoyoAbierto,
    simularRama: simularRama,
    preguntasProactivas: preguntasProactivas,
    caminosDe: caminosDe,
    sincronizarFocoApoyo: sincronizarFocoApoyo,
    cambiarPerspectiva: cambiarPerspectiva,
    perspectivaActual: function () { return perspectivaActual; }
  };
})();
