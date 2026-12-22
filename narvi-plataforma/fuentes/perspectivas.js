/* Barra de perspectivas excluyentes, paneles de perspectivas, cálculo de preguntas/caminos
   y botones contextuales para cambiar de perspectiva sin saturar la portada de Centro (Capa 2). */
window.PERSPECTIVAS = (function () {
  "use strict";
  var U = window.NU, N = window.NARVI;
  var el = U.el;

  var DEFINICIONES = [
    { clave: "firmas", etiqueta: "Para firmar hoy" },
    { clave: "ayer", etiqueta: "Ayer y repercusiones" },
    { clave: "preguntas", etiqueta: "Preguntas clave" },
    { clave: "tendencia", etiqueta: "Cruces y tendencia" }
  ];

  var PROD_NOMBRE = {
    "kern": "Kern",
    "costura-de-compras": "Costura de compras",
    "mesa-de-negociacion": "Mesa de Negociación",
    "mellon": "Mellon",
    "narya": "Narya",
    "cae": "CaE"
  };

  function boton(texto, fn, cls) {
    var b = el("button", cls || "gd-btn", texto);
    b.type = "button";
    b.addEventListener("click", fn);
    return b;
  }

  function chip(st, texto, glifo) {
    var c = el("span", "gd-status");
    if (st) c.dataset.st = st;
    if (glifo) c.appendChild(U.glifo(glifo));
    c.appendChild(document.createTextNode(texto));
    return c;
  }

  function crucePorSku() {
    var m = {};
    N.cruce.forEach(function (x) { m[x.v.sku] = x; });
    return m;
  }

  function sobresAccionables() {
    var list = [];
    (N.sobres || []).forEach(function (s, idx) {
      if (s.clase !== "alert" && s.clase !== "proposal") return;
      var esExterno = s.productor !== "kern";
      var esTransversal = /^(sting|doc|collections|governance|agent|lead_time)\./.test(s.tipo || "");
      if (!esExterno && !esTransversal) return;
      var mod = s.productor === "kern" && /^sting\./.test(s.tipo || "") ? "Sting" : (PROD_NOMBRE[s.productor] || s.productor);
      list.push({
        id: "ev:" + idx + ":" + s.productor + ":" + s.seq,
        productor: s.productor,
        productorNombre: PROD_NOMBRE[s.productor] || s.productor,
        modulo: mod,
        clase: s.clase,
        tipo: s.tipo || "evento",
        resumen: s.resumen || "",
        cuando: s.cuando || "",
        objetos: s.objetos || [],
        rol: s.rol || "—",
        seq: s.seq,
        st: s.clase === "alert" ? "alert" : "note",
        g: s.clase === "alert" ? U.G.high : U.G.medium
      });
    });
    return list;
  }

  function preguntasProactivas() {
    var out = [], r = N.resumenCruce, sobres = sobresAccionables();
    var venc = N.cruce.filter(function (x) { return x.clase === "vencido"; });
    var sinP = N.cruce.filter(function (x) { return x.clase === "sin"; });

    if (r.vencidos > 0 && venc.length) {
      out.push({
        id: "vencidos",
        chip: "Cruce crítico",
        st: "alert",
        titulo: "¿Qué compras frenar por pedido vencido?",
        respuesta: r.vencidos + (r.vencidos === 1 ? " SKU tiene" : " SKUs tienen") + " orden vencida sin reclamar (" +
          venc.slice(0, 2).map(function (x) { return x.v.sku; }).join(", ") + ").",
        filtro: "cruce",
        selId: venc[0].v.id
      });
    }
    if (r.sinPedido > 0 && sinP.length) {
      out.push({
        id: "sin-pedido",
        chip: "Sin cobertura",
        st: "alert",
        titulo: "¿Dónde hay quiebre sin reposición abierta?",
        respuesta: r.sinPedido + (r.sinPedido === 1 ? " producto está" : " productos están") + " sin pedido en camino (" +
          sinP.slice(0, 2).map(function (x) { return x.v.sku; }).join(", ") + ").",
        filtro: "cruce",
        selId: sinP[0].v.id
      });
    }
    if (sobres.length) {
      var mesaEv = sobres.filter(function (s) { return s.productor === "mesa-de-negociacion"; })[0] || sobres[0];
      out.push({
        id: "modulos",
        chip: "Multi-módulo",
        st: "note",
        titulo: "¿Qué alertan los otros módulos antes de comprar?",
        respuesta: sobres.length + " hallazgos verificados (Mesa de Negociación, cuarentena documental, Mellon y Sting).",
        filtro: "modulos",
        sobreId: mesaEv.id
      });
    }
    if (N.limitesGobernanza && N.limitesGobernanza.resumen) {
      var lr = N.limitesGobernanza.resumen;
      var govEv = sobres.filter(function (s) { return /^governance\./.test(s.tipo); })[0] || sobres[0];
      var ts = lr.turnos_saturados || 0, tf = lr.turnos_frenados || 0, ca = lr.candados_activos || 0;
      out.push({
        id: "limites",
        chip: "Capacidad y candados",
        st: ts ? "alert" : "note",
        titulo: "¿Qué turnos o candados frenan nuevas órdenes?",
        respuesta: ts + (ts === 1 ? " turno saturado, " : " turnos saturados, ") +
          tf + (tf === 1 ? " frenado y " : " frenados y ") +
          ca + (ca === 1 ? " candado activo." : " candados activos."),
        filtro: govEv ? "modulos" : "pendientes",
        sobreId: govEv ? govEv.id : null,
        selId: govEv ? null : (N.pendientes[0] && N.pendientes[0].id)
      });
    }
    if (out.length < 3 && N.alertas.length) {
      var extra = N.alertas.filter(function (a) { return a.esPron || a.tipo === "excess_growing"; })[0] || N.alertas[0];
      out.push({
        id: "politica",
        chip: extra.tp.corto,
        st: extra.sv.st || "note",
        titulo: "¿Qué alerta exige revisar política o sesgo?",
        respuesta: extra.sku + ": " + extra.linea + ".",
        filtro: "todas",
        selId: extra.id
      });
    }
    return out.slice(0, 4);
  }

  function cam(clave, etiqueta, titulo, detalle, rec, st) {
    return { clave: clave, etiqueta: etiqueta, titulo: titulo, detalle: detalle, recomendado: !!rec, st: st || "" };
  }

  function caminosDe(v) {
    if (!v) return [];
    var cruces = crucePorSku(), x = cruces[v.sku] || null, ps = N.enCaminoDe[v.sku] || [];
    var p = v.prop, c2;

    if (x && x.vencido) {
      c2 = cam("cruce", "Camino 2 · Cruce Narvi", "Reclamar pedido vencido antes de comprar",
        U.num(x.unidades, 0) + " u vencidas hace " + x.vencido + " sem. Evitar duplicar orden hasta confirmar entrega.", true, "ok");
    } else if (x && ps.length && p && p.cruce && p.cruce.st === "note") {
      c2 = cam("cruce", "Camino 2 · Cruce Narvi", "Netear pedidos en camino antes de emitir",
        "Con " + U.num(x.unidades, 0) + " u en tránsito (" + x.corta + "), ajustar la cantidad propuesta por el motor.", true, "ok");
    } else if (x && ps.length) {
      c2 = cam("cruce", "Camino 2 · Cruce Narvi", "Acelerar entrega en camino o cubrir brecha",
        x.lectura + " (" + U.num(x.unidades, 0) + " u prometidas para " + x.proximo.prometido_en + ").", true, "ok");
    } else if (N.esFalta(v)) {
      c2 = cam("cruce", "Camino 2 · Cruce Narvi", "Confirmar plazo real y emitir borrador",
        "Sin pedidos en camino. Verificar plazo efectivo del proveedor antes de confirmar orden.", false, "");
    } else if (v.esPron) {
      c2 = cam("cruce", "Camino 2 · Revisión", "Contrastar sesgo reciente antes de fijar regla",
        "Validar quiebres o atípicos de demanda antes de cambiar la política de pronóstico.", true, "ok");
    } else {
      c2 = cam("cruce", "Camino 2 · Contención", "Frenar reposición y liquidar sobrante",
        ps.length ? "Hay " + U.num(ps[0].unidades, 0) + " u en camino que agravan el exceso." : "Mantener compras cerradas mientras baja cobertura.", true, "ok");
    }

    var c1 = cam("motor", "Camino 1 · Motor", p ? p.titular : "Ejecutar regla de " + v.tp.corto,
      p && p.lineas && p.lineas.length ? p.lineas[0][0] + ": " + p.lineas[0][1] : v.linea, !c2.recomendado, "note");
    var c3 = cam("postergar", "Camino 3 · Postergar", "No ahora y registrar motivo",
      "Mantiene el estado actual sin tocar el sistema del cliente y anota el motivo en bitácora.", false, "");
    return [c1, c2, c3];
  }

  function construirNotaCausal(v) {
    var p = v.prop, notaP = el("p", "nota");
    if (p) {
      notaP.appendChild(el("b", null, "Lo que se firma: "));
      notaP.appendChild(document.createTextNode(p.corta.replace(/^Propone /, "el motor propone ")));
    } else if (v.sinNetear) {
      notaP.appendChild(el("b", null, "Mira el estante, no la posición. "));
      notaP.appendChild(document.createTextNode("El estado no trae lo que viene en camino («sin netear»)."));
    } else {
      notaP.appendChild(document.createTextNode(v.linea + "."));
    }
    var f = N.retraso.peor(v.tp.fuentes);
    if (f && f.retraso !== 0) {
      var rl = el("span", "lag-linea");
      rl.textContent = " Retraso: " + (f.retraso == null ? f.nombre.toLowerCase() + ", sin dato." : f.nombre.toLowerCase() + " de " + f.semana + " (" + f.retraso + " sem.).");
      notaP.appendChild(rl);
    }
    return notaP;
  }

  function filaSobre(s, sobreSelId, alElegir) {
    var b = el("button", "fila");
    b.type = "button";
    b.dataset.sobreId = s.id;
    b.setAttribute("aria-pressed", String(s.id === sobreSelId));
    var sg = el("span", "sev");
    sg.dataset.st = s.st;
    sg.appendChild(U.glifo(s.g));
    b.appendChild(sg);
    var m = el("span", "fila-m");
    m.appendChild(el("span", "fila-t", s.modulo + " · " + s.tipo));
    m.appendChild(el("span", "fila-s", s.resumen));
    b.appendChild(m);
    b.appendChild(el("span", "fila-n", "#" + s.seq));
    b.addEventListener("click", function () { if (alElegir) alElegir(s); });
    return b;
  }

  function instalarTecladoToolbar(bar) {
    if ("focusGroup" in HTMLElement.prototype) return;
    var items = Array.prototype.slice.call(bar.querySelectorAll("button"));
    if (!items.length) return;
    items.forEach(function (b) {
      b.tabIndex = b.getAttribute("aria-pressed") === "true" ? 0 : -1;
    });
    if (!items.some(function (b) { return b.tabIndex === 0; })) items[0].tabIndex = 0;

    bar.addEventListener("focusin", function (e) {
      var idx = items.indexOf(e.target);
      if (idx < 0) return;
      items.forEach(function (b) { b.tabIndex = b === e.target ? 0 : -1; });
    });

    bar.addEventListener("keydown", function (e) {
      var idx = items.indexOf(document.activeElement);
      if (idx < 0) return;
      var rtl = window.getComputedStyle(bar).direction === "rtl";
      var next = null;
      if (e.key === "ArrowRight") next = (idx + (rtl ? -1 : 1) + items.length) % items.length;
      else if (e.key === "ArrowLeft") next = (idx + (rtl ? 1 : -1) + items.length) % items.length;
      else if (e.key === "Home") next = 0;
      else if (e.key === "End") next = items.length - 1;
      if (next == null) return;
      e.preventDefault();
      items.forEach(function (b, i) { b.tabIndex = i === next ? 0 : -1; });
      items[next].focus();
    });
  }

  function renderBarraPerspectivas(activa, contadores, pulsoTexto, alCambiar) {
    var wrap = el("div", "mesa-persp");
    wrap.id = "mesa-persp";

    var bar = el("div", "mesa-persp-tabs");
    bar.setAttribute("role", "toolbar");
    bar.setAttribute("focusgroup", "toolbar wrap");
    bar.setAttribute("aria-label", "Cambiar perspectiva");
    bar.setAttribute("aria-controls", "mesa-cuerpo");

    var grupo = el("div", "mesa-persp-grupo");
    grupo.setAttribute("role", "group");
    grupo.setAttribute("aria-label", "Vistas de operación");

    DEFINICIONES.forEach(function (d) {
      var b = el("button", "mesa-persp-btn");
      b.type = "button";
      b.dataset.persp = d.clave;
      b.setAttribute("aria-pressed", String(d.clave === activa));
      b.appendChild(el("span", null, d.etiqueta));
      var n = contadores && contadores[d.clave];
      if (typeof n === "number" && n > 0) {
        b.appendChild(el("span", "mesa-persp-n", String(n)));
      }
      b.addEventListener("click", function () {
        if (alCambiar) alCambiar(d.clave);
      });
      grupo.appendChild(b);
    });

    bar.appendChild(grupo);
    instalarTecladoToolbar(bar);
    wrap.appendChild(bar);

    var pulso = el("p", "mesa-persp-pulso", pulsoTexto || "");
    pulso.id = "mesa-persp-pulso";
    wrap.appendChild(pulso);
    return wrap;
  }

  function sincronizarBarra(wrap, activa, pulsoTexto) {
    if (!wrap) return;
    var btns = wrap.querySelectorAll("[data-persp]");
    Array.prototype.forEach.call(btns, function (b) {
      var on = b.dataset.persp === activa;
      b.setAttribute("aria-pressed", String(on));
      if (!("focusGroup" in HTMLElement.prototype)) b.tabIndex = on ? 0 : -1;
    });
    if (pulsoTexto != null) {
      var p = wrap.querySelector("#mesa-persp-pulso");
      if (p) p.textContent = pulsoTexto;
    }
  }

  function sugerenciasPara(ctx) {
    var out = [];
    if (!ctx) return out;
    var R = window.REPERCUSIONES;
    var persp = ctx.perspectiva || "firmas";

    if (ctx.tipo === "kern" && ctx.v) {
      var v = ctx.v;
      var niv = ctx.nivel || 1;
      var rama = ctx.rama || "demanda";
      var camSku = R && R.cambioDeSku ? R.cambioDeSku(v.sku) : null;
      var cad = R && R.buscarCadena ? R.buscarCadena("cad:" + v.sku) : null;
      var pedidos = N.enCaminoDe[v.sku] || [];
      var cruce = N.cruce.filter(function (x) { return x.v.sku === v.sku; })[0] || null;

      if ((camSku || cad) && persp !== "ayer") {
        out.push({
          id: "ver-ayer",
          label: "Qué pasó ayer con " + v.sku,
          accion: "ayer_sku",
          sku: v.sku,
          cadenaId: cad ? cad.id : null
        });
      }
      if ((pedidos.length || (cruce && cruce.clase !== "alcanza")) && !(niv === 2 && rama === "transito")) {
        out.push({ id: "ver-transito", label: "Ver tránsito y vencidos", accion: "nivel", nivel: 2, rama: "transito" });
      }
      if (!(niv === 2 && rama === "politica")) {
        out.push({ id: "ver-politica", label: "Ver regla y retraso", accion: "nivel", nivel: 2, rama: "politica" });
      }
      if (ctx.sobresCount > 0 && ctx.filtro !== "modulos") {
        out.push({ id: "ver-modulos", label: "Contrastar otros módulos", accion: "filtro", filtro: "modulos" });
      }
      if (persp !== "firmas") {
        out.push({ id: "ir-firmas", label: "Ir a Para firmar hoy", accion: "perspectiva", perspectiva: "firmas" });
      } else if (niv !== 2 || rama !== "demanda") {
        out.push({ id: "ver-demanda", label: "Ver serie de demanda", accion: "nivel", nivel: 2, rama: "demanda" });
      }
      return out.slice(0, 3);
    }

    if (ctx.tipo === "cadena" && ctx.cad) {
      var c = ctx.cad;
      var skuAl = N.buscar(c.entidad);
      if (skuAl) {
        out.push({ id: "ir-sku", label: "Decisión de " + c.entidad, accion: "enfocar_sku", alertaId: skuAl.id });
      }
      var gov = R && R.buscarCadena ? R.buscarCadena("cad:autonomia-l0-l5") : null;
      if (c.id !== "cad:autonomia-l0-l5" && gov) {
        out.push({ id: "ir-gov", label: "Ver peldaños L0–L5", accion: "cadena", cadenaId: gov.id });
      }
      if (persp !== "preguntas") {
        out.push({ id: "ir-preguntas", label: "Ver preguntas clave", accion: "perspectiva", perspectiva: "preguntas" });
      }
      if (persp !== "firmas") {
        out.push({ id: "ir-firmas", label: "Volver a Para firmar hoy", accion: "perspectiva", perspectiva: "firmas" });
      }
      return out.slice(0, 3);
    }

    if (ctx.tipo === "sobre" && ctx.s) {
      var s = ctx.s, skuObj = null;
      (s.objetos || []).forEach(function (o) {
        if (skuObj) return;
        var clean = String(o.id || "").replace(/^erp:/i, "").split("/")[0];
        var hit = clean ? N.buscar(clean) : null;
        if (hit) skuObj = hit;
      });
      if (skuObj) {
        out.push({ id: "ir-sku-sobre", label: "Decisión de " + skuObj.sku, accion: "enfocar_sku", alertaId: skuObj.id });
      }
      if (persp !== "ayer") {
        out.push({ id: "ir-ayer", label: "Ver ayer y cadenas", accion: "perspectiva", perspectiva: "ayer" });
      }
      if (persp !== "preguntas") {
        out.push({ id: "ir-preguntas", label: "Ver preguntas clave", accion: "perspectiva", perspectiva: "preguntas" });
      }
      if (persp !== "firmas") {
        out.push({ id: "ir-firmas", label: "Ir a Para firmar hoy", accion: "perspectiva", perspectiva: "firmas" });
      }
      return out.slice(0, 3);
    }

    return out;
  }

  function renderSugerenciasPerspectiva(ctx, alEjecutar) {
    var lista = sugerenciasPara(ctx);
    if (!lista.length) return null;
    var wrap = el("div", "mesa-giros");
    wrap.id = "mesa-giros";
    wrap.setAttribute("role", "group");
    wrap.setAttribute("aria-label", "Cambiar perspectiva sobre este caso");
    wrap.appendChild(el("span", "mesa-giros-l", "Cambiar perspectiva"));

    var row = el("div", "mesa-giros-row");
    lista.forEach(function (sug) {
      var b = boton(sug.label + " →", function () {
        if (alEjecutar) alEjecutar(sug);
      }, "mesa-giro");
      b.dataset.giro = sug.id;
      row.appendChild(b);
    });
    wrap.appendChild(row);
    return wrap;
  }

  function filaItem(opts) {
    var li = el("li");
    var b = el("button", "fila mesa-item");
    b.type = "button";
    if (opts.dataAttr && opts.dataVal) b.setAttribute(opts.dataAttr, opts.dataVal);
    b.setAttribute("aria-pressed", String(!!opts.activo));

    var sg = el("span", "sev");
    if (opts.st) sg.dataset.st = opts.st;
    sg.appendChild(U.glifo(opts.glifo || U.G.medium));
    b.appendChild(sg);

    var m = el("span", "fila-m");
    var top = el("span", "mesa-item-top");
    top.appendChild(chip(opts.st, opts.etiqueta));
    if (opts.meta) top.appendChild(el("span", "mesa-item-meta", opts.meta));
    m.appendChild(top);
    m.appendChild(el("span", "fila-t", opts.titulo));
    if (opts.resumen) m.appendChild(el("span", "mesa-item-r", opts.resumen));
    b.appendChild(m);

    b.addEventListener("click", opts.onClick);
    li.appendChild(b);
    return li;
  }

  function renderPanelAyer(datos, selCadenaId, selRepId, cb) {
    var panel = el("section", "gd-card mesa-cola");
    panel.id = "repercusiones";
    panel.setAttribute("aria-label", "Ayer y sus repercusiones");

    var head = el("div", "panel-h"), hl = el("div");
    hl.appendChild(el("h2", null, "Ayer y sus repercusiones"));
    var rs = datos.resumenSimulacion;
    hl.appendChild(el("p", "sub",
      rs.firmadas + " firmas en simulado · " + rs.siguen + " siguen desde " + rs.semanaAnterior));
    head.appendChild(hl);
    panel.appendChild(head);

    var ul = el("ul", "cola mesa-lista");
    ul.setAttribute("aria-label", "Cambios semanales y sobres verificados");

    datos.semanal.forEach(function (it) {
      ul.appendChild(filaItem({
        dataAttr: "data-rep-id",
        dataVal: it.id,
        activo: !selCadenaId && it.id === selRepId,
        st: it.st,
        glifo: it.g,
        etiqueta: it.estadoTxt,
        meta: it.origenCorto,
        titulo: it.titulo,
        resumen: it.repercusion,
        onClick: function () { if (cb && cb.alElegirCambioSku) cb.alElegirCambioSku(it); }
      }));
    });

    datos.cadenas.forEach(function (cad) {
      ul.appendChild(filaItem({
        dataAttr: "data-cadena-id",
        dataVal: cad.id,
        activo: cad.id === selCadenaId,
        st: cad.st,
        glifo: cad.g,
        etiqueta: cad.estadoTxt,
        meta: cad.origenCorto,
        titulo: cad.titulo,
        resumen: cad.repercusion,
        onClick: function () { if (cb && cb.alElegirCadena) cb.alElegirCadena(cad); }
      }));
    });

    if (!datos.semanal.length && !datos.cadenas.length) {
      var liV = el("li");
      liV.appendChild(el("p", "nota", "Sin repercusiones ni cadenas registradas en esta corrida."));
      ul.appendChild(liV);
    }

    panel.appendChild(ul);
    return panel;
  }

  function renderPanelPreguntas(preguntas, activaId, cb) {
    var panel = el("section", "gd-card mesa-cola");
    panel.id = "preguntas-clave";
    panel.setAttribute("aria-label", "Preguntas ya respondidas en esta corrida");

    var head = el("div", "panel-h"), hl = el("div");
    hl.appendChild(el("h2", null, "Preguntas ya respondidas en esta corrida"));
    hl.appendChild(el("p", "sub", "Pre-calculado al ingerir datos · clic para enfocar en el inspector."));
    head.appendChild(hl);
    panel.appendChild(head);

    var ul = el("ul", "cola mesa-lista");
    ul.setAttribute("aria-label", "Preguntas pre-calculadas");

    preguntas.forEach(function (q) {
      ul.appendChild(filaItem({
        dataAttr: "data-preg-id",
        dataVal: q.id,
        activo: q.id === activaId,
        st: q.st,
        glifo: q.st === "alert" ? U.G.high : U.G.medium,
        etiqueta: q.chip,
        meta: "Pre-calculada",
        titulo: q.titulo,
        resumen: q.respuesta,
        onClick: function () { if (cb && cb.alElegirPregunta) cb.alElegirPregunta(q); }
      }));
    });

    panel.appendChild(ul);
    return panel;
  }

  return {
    DEFINICIONES: DEFINICIONES,
    sobresAccionables: sobresAccionables,
    preguntasProactivas: preguntasProactivas,
    caminosDe: caminosDe,
    construirNotaCausal: construirNotaCausal,
    filaSobre: filaSobre,
    renderBarraPerspectivas: renderBarraPerspectivas,
    sincronizarBarra: sincronizarBarra,
    sugerenciasPara: sugerenciasPara,
    renderSugerenciasPerspectiva: renderSugerenciasPerspectiva,
    renderPanelAyer: renderPanelAyer,
    renderPanelPreguntas: renderPanelPreguntas
  };
})();
