/* Las pestañas del escenario: Plataforma, Centro, Ensayo, Evidencia, Registro y Procedencia.
   Viven en el muelle de abajo, se pueden reordenar y Gobernanza las puede abrir y mover.
   El Ensayo lo dibuja fuentes/escenas.js. */
window.VISTAS = (function () {
  "use strict";
  var U = window.NU, N = window.NARVI, C = N.C;
  var $ = U.$, el = U.el;

  var estado = {
    vista: N.publicada ? "ensayo" : "centro",  // abre en la mesa de excepciones; la demo publicada abre en el Ensayo
    pestanas: ["centro", "ensayo", "evidencia", "registro", "plataforma", "procedencia"],
    periodo: N.periodos.indexOf(12) >= 0 ? 12 : N.periodos[0],
    sel: N.alertas.length ? N.alertas[0].id : null,
    filtro: "",
    retraso: false,
    modulo: null  // el módulo cuya fila marca Procedencia cuando Gobernanza lleva a él
  };
  var pico = null, picos = [];
  var nSemana = N.ultimaSemana.replace(/^S/, "");

  var VISTA = {
    plataforma: { t: "Plataforma", corto: "Plataforma", s: "Los módulos de Narvi, el retraso de cada dato y lo que hace Gobernanza en la pantalla.", periodo: true,
      i: U.ico('<path d="M12 3l9 5-9 5-9-5z"/><path d="M3 13l9 5 9-5M3 17.5l9 5 9-5"/>') },
    centro: { t: "Centro de decisiones", corto: "Centro", s: "Semana " + nSemana + " de la corrida: qué espera una firma, qué alerta y con qué evidencia.", periodo: true,
      i: U.ico('<rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><rect x="13" y="13" width="7" height="7" rx="1.5"/>') },
    ensayo: { t: "Ensayo", corto: "Ensayo", s: "Dos pedidos de otras áreas, contestados por el motor: marketing pide una promo y compras quiere comprar de más.", periodo: false,
      i: U.ico('<path d="M9 3h6M10 3v6l-5.4 9.2A2 2 0 0 0 6.3 21h11.4a2 2 0 0 0 1.7-2.8L14 9V3"/><path d="M7.5 15h9"/>') },
    evidencia: { t: "Evidencia", corto: "Evidencia", s: "La serie que disparó cada alerta, semana a semana. Tocá una tarjeta y Gobernanza la explica.", periodo: true,
      i: U.ico('<path d="M4 16l5-5 4 3 7-8"/><path d="M15 6h5v5"/>') },
    registro: { t: "Registro", corto: "Registro", s: "Cada alerta de la semana " + nSemana + ", la herramienta que la atendió y el nivel de autonomía que le tocó.", periodo: false,
      i: U.ico('<path d="M8 6h12M8 12h12M8 18h12"/><path d="M4 6h.01M4 12h.01M4 18h.01"/>') },
    procedencia: { t: "Procedencia", corto: "Procedencia", s: "De dónde sale cada número de esta pantalla, y qué no trae.", periodo: false,
      i: U.ico('<path d="M12 3l7 3v5c0 4.4-2.9 8.3-7 10-4.1-1.7-7-5.6-7-10V6z"/><path d="M9 12l2.2 2.2L15.5 10"/>') }
  };

  // ---------- piezas chicas ----------
  function chip(st, texto, glifo) {
    var c = el("span", "gd-status");
    if (st) c.dataset.st = st;
    if (glifo) c.appendChild(U.glifo(glifo));
    c.appendChild(document.createTextNode(texto));
    return c;
  }
  function sev(v) {
    var s = el("span", "sev");
    if (v.sv.st) s.dataset.st = v.sv.st;
    s.appendChild(U.glifo(v.sv.g));
    return s;
  }
  function tarjeta() { return el("section", "gd-card"); }
  function boton(texto, fn, cls) {
    var b = el("button", "gd-btn" + (cls ? " " + cls : ""), texto);
    b.type = "button";
    b.addEventListener("click", fn);
    return b;
  }
  function recorte(arr) { return arr.slice(-estado.periodo); }
  function acento(v) { return v.sv.st === "alert" ? "var(--alert)" : v.sv.st === "note" ? "var(--note)" : "var(--graph-ink)"; }
  function herramienta(v) { return v.reg ? (N.HERR[v.reg.herramienta] || v.reg.herramienta) : "sin ruta"; }
  function opcionesPico(v, chico) {
    return {
      ys: recorte(v.serie.ys), xs: recorte(N.semanas), unidad: v.serie.unidad, dec: v.serie.dec, etq: v.serie.etq + " · " + v.sku,
      acento: acento(v), valor: v.valor, signo: v.signo, sufijo: v.unidad,
      titulo: v.serie.etq + " · " + v.sku, leyenda: v.leyenda, nota: chico ? v.tp.corto : v.tp.n, chip: estado.periodo + " sem.",
      umbral: v.serie.umbral, marca: "ultimo", chico: !!chico, sujeto: v.titulo
    };
  }
  function gob() { return window.GOB; }

  /* Capa de retraso: cada tarjeta lleva una marca con la fuente más vieja de las que usa.
     La marca se ve solo cuando la capa está prendida. */
  function marca(nodo, clavesF, corta) {
    var f = N.retraso.peor(clavesF);
    if (!f) return nodo;
    var m = el("span", "lag");
    m.dataset.st = f.st;
    m.textContent = f.retraso == null ? (corta ? "sin dato" : "sin dato: " + f.nombre.toLowerCase())
      : f.retraso === 0 ? "al día · " + f.semana
      : corta ? f.semana + " · " + f.retraso + " sem." : f.nombre.toLowerCase() + " de " + f.semana + " · " + f.retraso + " sem.";
    m.title = f.nombre + ": " + f.nota;
    nodo.dataset.lag = f.st;
    nodo.appendChild(m);
    return nodo;
  }

  function filaAlerta(v) {
    var b = el("button", "fila");
    b.type = "button";
    b.dataset.id = v.id;
    b.setAttribute("aria-pressed", String(v.id === estado.sel));
    b.setAttribute("aria-label", v.titulo + ". Gravedad " + v.sv.t + ". " + v.rotulo + " " + v.valorTxt + " " + v.unidad + ". Mostrar su evidencia.");
    b.appendChild(sev(v));
    var m = el("span", "fila-m");
    m.appendChild(el("span", "fila-t", v.sku));
    m.appendChild(el("span", "fila-s", v.tp.n + (v.reg ? " · " + v.reg.nivel : "")));
    var n = el("span", "fila-n");
    n.appendChild(document.createTextNode(v.valorTxt + " " + v.unidad));
    n.appendChild(el("small", null, v.rotulo));
    b.appendChild(m);
    b.appendChild(n);
    b.addEventListener("click", function () { seleccionar(v.id); });
    return b;
  }

  // ---------- Centro ----------
  function niveles(t) {
    var total = C.registros.length, t2 = N.niveles[1];
    var mh = el("div", "mini-h");
    mh.appendChild(el("span", null, "Niveles de autonomía"));
    mh.appendChild(el("small", null, t2.total === total && total ? "todo pasa por una firma" : total + " ruteadas"));
    t.appendChild(mh);
    var b = el("div", "niveles-barra");
    b.setAttribute("role", "img");
    b.setAttribute("aria-label", N.niveles.map(function (x) { return x.k + ": " + x.total; }).join(", "));
    N.niveles.forEach(function (x) {
      if (!x.total) return;
      var s = el("i");
      s.dataset.n = x.k;
      s.style.flex = x.total + " 1 0";
      b.appendChild(s);
    });
    t.appendChild(b);
    var l = el("div", "niveles-l");
    N.niveles.forEach(function (x) {
      var c = el("button", "nivel");
      c.type = "button";
      c.dataset.n = x.k;
      c.appendChild(el("i"));
      c.appendChild(el("b", null, x.k));
      c.appendChild(document.createTextNode(x.total + (x.espera ? " · esperan" : "")));
      c.setAttribute("aria-label", x.k + ", " + x.n + ": " + x.total + ". Preguntar qué significa.");
      c.addEventListener("click", function () { gob().preguntar("¿Qué es " + x.k + "?", function () { return gob().r.nivel(x); }); });
      l.appendChild(c);
    });
    t.appendChild(l);
  }
  function tFirmas() {
    var t = tarjeta(), n = N.pendientes.length;
    t.appendChild(el("p", "micro", "Semana " + nSemana + " · " + N.etiqueta));
    var fr = el("div", "fig-row");
    fr.appendChild(el("span", "fig", String(n)));
    fr.appendChild(el("h2", "fig-label", n === 1 ? "decisión espera una firma" : "decisiones esperan una firma"));
    t.appendChild(fr);
    var ch = el("div", "acciones");
    if (N.cuenta.altas) ch.appendChild(chip("alert", N.cuenta.altas + (N.cuenta.altas === 1 ? " alerta alta" : " alertas altas"), U.G.high));
    if (N.cuenta.medias) ch.appendChild(chip("note", N.cuenta.medias + (N.cuenta.medias === 1 ? " media" : " medias"), U.G.medium));
    if (N.cuenta.sinStock) ch.appendChild(chip("alert", N.cuenta.sinStock + " sin stock hoy", U.G.high));
    var vencidas = N.pendientes.filter(function (v) { var q = N.minutosParaVencer(v.reg); return q != null && q < 0; }).length;
    if (vencidas) ch.appendChild(chip("alert", vencidas + (vencidas === 1 ? " vencida" : " vencidas"), U.G.high));
    t.appendChild(ch);
    var ul = el("ul", "cola");
    ul.setAttribute("aria-label", "Las más urgentes primero");
    N.pendientes.slice(0, 4).forEach(function (v) { var li = el("li"); li.appendChild(filaAlerta(v)); ul.appendChild(li); });
    t.appendChild(ul);
    var ac = el("div", "acciones");
    ac.appendChild(boton("Pedir sugerencia", function () { gob().preguntar("Sugerime qué firmar primero"); }, "gd-btn--pri"));
    if (n > 4) ac.appendChild(boton("Ver las " + n, function () { ir("registro"); }));
    t.appendChild(ac);
    t.appendChild(el("div", "sep"));
    niveles(t);
    return marca(t, ["stock", "politica", "en_transito"]);
  }
  function tTiles() {
    var g = el("div", "tiles");
    ["stockout_projected", "rop_breach", "forecast_error_out_of_band", "excess_growing"].forEach(function (tipo) {
      var tp = N.TIPOS[tipo], n = N.cuenta.porTipo(tipo), peor = null;
      N.alertas.forEach(function (v) { if (v.tipo === tipo && (!peor || v.sv.r < peor.r)) peor = v.sv; });
      var b = el("button", "tile");
      b.type = "button";
      if (tipo === "stockout_projected" && n) b.dataset.fuerte = "1";
      var h = el("span", "tile-h");
      h.appendChild(el("span", null, tp.n));
      h.appendChild(U.glifo(tp.i));
      b.appendChild(h);
      b.appendChild(el("span", "tile-n", String(n)));
      var c = el("span", "tile-c");
      c.appendChild(peor ? chip(peor.st, "gravedad " + peor.t, peor.g) : chip("ok", "sin alertas", U.G.ok));
      b.appendChild(c);
      b.setAttribute("aria-label", tp.n + ": " + n + (n === 1 ? " alerta" : " alertas") + (peor ? ", gravedad " + peor.t : "") + ". Preguntar qué mira.");
      b.addEventListener("click", function () { gob().preguntar("¿Qué mira el monitor «" + tp.n + "»?", function () { return gob().r.monitor(tipo); }); });
      g.appendChild(marca(b, tp.fuentes, true));
    });
    return g;
  }
  function tPico(montar) {
    var caja = el("div", "col"), host = el("div"), v = N.porId[estado.sel];
    caja.style.gap = "8px";
    caja.appendChild(host);
    var nota = el("p", "nota");
    nota.id = "pico-nota";
    caja.appendChild(nota);
    var ac = el("div", "acciones");
    ac.style.marginTop = "0";
    ac.appendChild(boton("Ver la decisión", function () {
      var x = N.porId[estado.sel];
      if (x) { window.VENTANAS.decision(x); window.PLATAFORMA.anotar("ok", "ventana: decisión de " + x.sku); }
    }, "gd-btn--s gd-btn--pri"));
    ac.appendChild(boton("Explicame esta alerta", function () {
      var x = N.porId[estado.sel];
      if (x) gob().preguntar("Explicame la alerta de " + x.sku, function () { return gob().r.evidencia(x); });
    }, "gd-btn--s"));
    caja.appendChild(ac);
    montar(function () {
      pico = v ? window.createPeakChart(host, opcionesPico(v, false)) : null;
      notaPico();
    });
    return caja;
  }
  function notaPico() {
    var p = $("#pico-nota"), v = N.porId[estado.sel];
    if (!p) return;
    p.textContent = "";
    if (!v) return;
    if (v.prop) {
      p.appendChild(el("b", null, "Lo que se firma: "));
      p.appendChild(document.createTextNode(v.prop.corta.replace(/^Propone /, "el motor propone ")));
    } else if (v.sinNetear) {
      p.appendChild(el("b", null, "Mira el estante, no la posición. "));
      p.appendChild(document.createTextNode("El estado no trae lo que viene en camino; el motor lo marca en la alerta («sin netear»)."));
    } else {
      p.appendChild(document.createTextNode(v.linea + "."));
    }
    var f = N.retraso.peor(v.tp.fuentes);
    if (f && f.retraso !== 0) {
      var r = el("span", "lag-linea");
      r.textContent = " Retraso: " + (f.retraso == null ? f.nombre.toLowerCase() + ", sin dato." : f.nombre.toLowerCase() + " de " + f.semana + " (" + f.retraso + " sem.).");
      p.appendChild(r);
    }
  }
  function tBarras() {
    var t = tarjeta();
    t.appendChild(el("h2", null, "Alertas de stock por semana"));
    t.appendChild(el("p", "sub", "Los monitores de stock, repasados semana a semana sobre el mismo estado."));
    var lg = el("div", "leyenda");
    [["lg-alta", "Alta"], ["lg-media", "Media"], ["lg-baja", "Baja"]].forEach(function (x) {
      var s = el("span"), i = el("i", x[0]);
      s.appendChild(i);
      s.appendChild(document.createTextNode(x[1]));
      lg.appendChild(s);
    });
    t.appendChild(lg);
    var caja = el("div");
    caja.id = "barras-caja";
    t.appendChild(caja);
    pintarBarras(caja);
    return marca(t, ["stock", "politica"]);
  }
  var ALTO_BARRAS = 80;   // px de la semana con más alertas
  function pintarBarras(caja) {
    caja = caja || $("#barras-caja");
    if (!caja) return;
    caja.textContent = "";
    var datos = recorte(N.porSemana), maxT = 1;
    datos.forEach(function (w) { maxT = Math.max(maxT, w.alta + w.media + w.baja); });
    var unidad = ALTO_BARRAS / maxT, cada = datos.length > 14 ? 2 : 1;
    var bs = el("div", "barras"), eje = el("div", "barras-x");
    bs.setAttribute("role", "group");
    bs.setAttribute("aria-label", "Alertas por semana, según gravedad");
    datos.forEach(function (w, i) {
      var tot = w.alta + w.media + w.baja, ultima = i === datos.length - 1;
      var b = el("button", "barra");
      b.type = "button";
      b.setAttribute("aria-label", "Semana " + w.semana.slice(1) + ": " + w.alta + " altas, " + w.media + " medias, " + w.baja + " bajas.");
      var p = el("span", "pila"), cima = null;
      // de la base hacia arriba: altas, medias, bajas (lo más grave queda anclado al eje)
      [["s-alta", w.alta], ["s-media", w.media], ["s-baja", w.baja]].forEach(function (s) {
        if (!s[1]) return;
        var seg = el("i", s[0]);
        seg.style.height = Math.max(3, Math.round(s[1] * unidad)) + "px";
        p.appendChild(seg);
        cima = seg;
      });
      if (cima) cima.classList.add("cima");
      if (ultima) p.appendChild(el("span", "tot", String(tot)));
      b.appendChild(p);
      function mostrar() {
        var r = b.getBoundingClientRect(), rp = p.getBoundingClientRect();
        U.tipShow(r.left + r.width / 2, rp.top - (ultima ? 14 : 0), function (caj) {
          caj.appendChild(el("div", "tv", tot + (tot === 1 ? " alerta" : " alertas")));
          caj.appendChild(el("div", null, "Semana " + w.semana.slice(1) + (ultima ? " · la última" : "")));
          [["var(--alert)", w.alta, "altas"], ["var(--note)", w.media, "medias"], ["var(--graph-ink)", w.baja, "bajas"]].forEach(function (x) {
            var fila = el("div", "tr"), k = el("span", "key");
            k.style.background = x[0];
            fila.appendChild(k);
            fila.appendChild(el("b", null, String(x[1])));
            fila.appendChild(el("span", null, x[2]));
            caj.appendChild(fila);
          });
        });
      }
      b.addEventListener("pointerenter", mostrar);
      b.addEventListener("focus", mostrar);
      b.addEventListener("pointerleave", U.tipHide);
      b.addEventListener("blur", U.tipHide);
      bs.appendChild(b);
      eje.appendChild(el("span", ultima ? "hoy" : null, (i % cada === 0 || ultima) ? w.semana.slice(1) : ""));
    });
    caja.appendChild(bs);
    caja.appendChild(eje);
  }
  function tCruce() {
    var t = tarjeta(), r = N.resumenCruce;
    var h = el("div", "panel-h"), hl = el("div");
    hl.appendChild(el("h2", null, "Cruce con lo que viene en camino"));
    hl.appendChild(el("p", "sub", r.conPedido + " de " + r.total + " alertas de stock ya tienen pedido; " + r.vencidos + (r.vencidos === 1 ? " vencido" : " vencidos") + " y " + r.sinPedido + " sin pedido."));
    h.appendChild(hl);
    h.appendChild(boton("Abrir", function () { window.VENTANAS.cruce(); window.PLATAFORMA.anotar("ok", "ventana: cruce alertas × pedidos"); }, "gd-btn--s"));
    t.appendChild(h);
    t.appendChild(window.VENTANAS.tablaCruce(N.cruce.slice(0, 4), true));
    t.appendChild(el("p", "nota", "Lo cruza Narvi: el estado del motor no trae los pedidos."));
    return marca(t, ["stock", "en_transito"]);
  }
  function vCentro(montar) {
    return window.MESA.vista(montar, {
      estado: estado, seleccionar: seleccionar, opcionesPico: opcionesPico, marca: marca,
      tBarras: tBarras, tCruce: tCruce, niveles: niveles, filaAlerta: filaAlerta, ir: ir, irAModulo: irAModulo
    });
  }

  // ---------- Evidencia ----------
  function vEvidencia(montar) {
    var raiz = el("div", "v-evid"), hosts = [];
    picos = [];
    N.alertas.forEach(function (v) {
      var b = el("button");
      b.type = "button";
      b.dataset.id = v.id;
      b.setAttribute("aria-pressed", String(v.id === estado.sel));
      var f = N.retraso.peor(v.tp.fuentes);
      if (f) { b.dataset.lag = f.st; b.title = "Retraso: " + f.nombre.toLowerCase() + (f.retraso == null ? ", sin dato" : f.retraso === 0 ? ", al día" : " de " + f.semana + " (" + f.retraso + " sem.)"); }
      b.addEventListener("click", function () {
        seleccionar(v.id);
        gob().preguntar("Explicame la alerta de " + v.sku + " (" + v.tp.n.toLowerCase() + ")", function () { return gob().r.evidencia(v); });
      });
      raiz.appendChild(b);
      hosts.push([b, v]);
    });
    montar(function () {
      hosts.forEach(function (h) { picos.push({ v: h[1], g: window.createPeakChart(h[0], opcionesPico(h[1], true)) }); });
    });
    return raiz;
  }

  // ---------- Registro ----------
  function tabla(lista, completa) {
    var w = el("div", "tabla-w"), t = el("table", "tabla");
    t.appendChild(el("caption", "sr-only", "Alertas de la semana " + nSemana + " con su herramienta, nivel y estado"));
    var th = el("thead"), hr = el("tr");
    var cols = completa ? [["Alerta"], ["Midió", "num"], ["Herramienta"], ["Nivel"], ["Estado"], ["Creada", "num"], [""]] : [["Alerta"], ["Midió", "num"], ["Estado"]];
    cols.forEach(function (c) { var x = el("th", c[1] || null, c[0]); x.scope = "col"; hr.appendChild(x); });
    th.appendChild(hr);
    t.appendChild(th);
    var tb = el("tbody");
    lista.forEach(function (v) {
      var tr = el("tr", "clic"), td;
      td = el("td");
      var a1 = el("span", "t1"), sg = sev(v);
      sg.style.marginRight = "7px";
      a1.appendChild(sg);
      a1.appendChild(document.createTextNode(v.tp.n));
      td.appendChild(a1);
      td.appendChild(el("span", "t2", v.sku + " · gravedad " + v.sv.t));
      tr.appendChild(td);
      td = el("td", "num");
      td.appendChild(document.createTextNode(v.valorTxt + " " + v.unidad));
      td.appendChild(el("span", "t2", v.rotulo));
      tr.appendChild(td);
      if (completa) {
        tr.appendChild(el("td", null, herramienta(v)));
        tr.appendChild(el("td", "mono", v.reg ? v.reg.nivel : "—"));
      }
      td = el("td");
      var es = v.reg ? (N.ESTADOS[v.reg.estado] || { t: v.reg.estado, st: "" }) : { t: "Sin ruta", st: "" };
      var quedan = N.minutosParaVencer(v.reg);
      if (v.reg && v.reg.estado === "pending" && quedan != null && quedan < 0) es = N.ESTADOS.expired;  // en vivo, el reloj corre
      td.appendChild(chip(es.st, completa || !v.reg ? es.t : v.reg.nivel + " · " + es.t.toLowerCase()));
      tr.appendChild(td);
      tb.appendChild(tr);
      if (!completa) {
        tr.tabIndex = 0;
        tr.setAttribute("role", "button");
        tr.setAttribute("aria-label", v.titulo + ". Seleccionar.");
        tr.addEventListener("click", function () { seleccionar(v.id); });
        tr.addEventListener("keydown", function (e) {
          if (e.key === "Enter" || e.key === " ") { e.preventDefault(); seleccionar(v.id); }
        });
        return;
      }
      tr.appendChild(el("td", "num", v.reg ? U.hhmm(v.reg.creado) : "—"));
      td = el("td");
      var ver = boton("Detalle", null, "gd-btn--s");
      ver.setAttribute("aria-expanded", "false");
      td.appendChild(ver);
      tr.appendChild(td);
      var det = el("tr", "resumen"), dtd = el("td");
      det.hidden = true;
      dtd.colSpan = cols.length;
      if (v.prop) {
        var p0 = el("p");
        p0.appendChild(el("b", null, "Lo que se firma: "));
        p0.appendChild(document.createTextNode(v.prop.corta.replace(/^Propone /, "el motor propone ")));
        dtd.appendChild(p0);
        if (v.prop.avisos.length) {
          var pa = el("p");
          pa.style.marginTop = "5px";
          pa.appendChild(el("b", null, "Lo que advierte: "));
          pa.appendChild(document.createTextNode(v.prop.avisos.join(" ")));
          dtd.appendChild(pa);
        }
        var ad = el("div", "acciones");
        ad.style.marginTop = "7px";
        ad.appendChild(boton("Ver la decisión", function (e) { e.stopPropagation(); window.VENTANAS.decision(v); }, "gd-btn--s gd-btn--pri"));
        dtd.appendChild(ad);
      }
      var p1 = el("p");
      p1.style.marginTop = "7px";
      p1.appendChild(el("b", null, "Monitor, texto del motor: "));
      p1.appendChild(el("code", null, v.a.mensaje || "—"));
      var p2 = el("p");
      p2.style.marginTop = "5px";
      p2.appendChild(el("b", null, "Herramienta, texto del motor sin traducir y sin montos: "));
      p2.appendChild(el("code", null, v.reg ? v.reg.resumen : "—"));
      dtd.appendChild(p1);
      dtd.appendChild(p2);
      det.appendChild(dtd);
      tb.appendChild(det);
      function alternar(e) {
        if (e) e.stopPropagation();
        det.hidden = !det.hidden;
        ver.setAttribute("aria-expanded", String(!det.hidden));
      }
      tr.tabIndex = 0;
      ver.addEventListener("click", alternar);
      tr.addEventListener("click", function () { alternar(); });
      tr.addEventListener("keydown", function (e) {
        if (e.target.closest && e.target.closest("button, a, input, select")) return;
        if (e.key === "Enter" || e.key === " ") { e.preventDefault(); alternar(); }
      });
    });
    t.appendChild(tb);
    w.appendChild(t);
    return w;
  }
  function vRegistro() {
    var t = tarjeta(), h = el("div", "panel-h"), hl = el("div");
    var lista = estado.filtro ? N.alertas.filter(function (v) { return v.tipo === estado.filtro; }) : N.alertas;
    hl.appendChild(el("h2", null, lista.length + (lista.length === 1 ? " alerta ruteada" : " alertas ruteadas")));
    hl.appendChild(el("p", "sub", "Ordenadas por urgencia. El detalle dice qué propone el motor y trae su texto, sin traducir y sin montos."));
    h.appendChild(hl);
    var f = el("label", "filtro"), s = el("select");
    f.appendChild(el("span", null, "Monitor"));
    s.setAttribute("aria-label", "Filtrar por monitor");
    var o0 = el("option", null, "Todos");
    o0.value = "";
    s.appendChild(o0);
    Object.keys(N.TIPOS).forEach(function (k) {
      if (!N.cuenta.porTipo(k)) return;
      var o = el("option", null, N.TIPOS[k].n + " (" + N.cuenta.porTipo(k) + ")");
      o.value = k;
      s.appendChild(o);
    });
    s.value = estado.filtro;
    s.addEventListener("change", function () { estado.filtro = s.value; pintar(); });
    f.appendChild(s);
    h.appendChild(f);
    t.appendChild(h);
    t.appendChild(tabla(lista, true));
    return marca(t, ["stock", "politica", "pronostico"]);
  }

  // ---------- Procedencia ----------
  function dl(pares) {
    var d = el("dl", "dl");
    pares.forEach(function (p) {
      d.appendChild(el("dt", null, p[0]));
      d.appendChild(el("dd", p[2] ? "mono" : null, p[1]));
    });
    return d;
  }
  function lista(items) {
    var u = el("ul", "lista");
    items.filter(Boolean).forEach(function (it) {
      var li = el("li");
      li.appendChild(el("b", null, it[0] + " "));
      li.appendChild(document.createTextNode(it[1]));
      u.appendChild(li);
    });
    return u;
  }
  function vProcedencia() {
    var raiz = el("div", "v-proc"), p = C.procedencia, m = p.mundo, t;
    var fecha = new Date(p.congelada_utc);
    var replan = Object.keys(p.replanificaciones).sort(function (a, b) { return parseInt(a.slice(1), 10) - parseInt(b.slice(1), 10); });
    var todasOk = replan.every(function (k) { return p.replanificaciones[k] === "ok"; });

    var m5 = N.m5, filas = [
      ["Módulo", "inventario y compra (Kern, commit " + p.kern_commit + ", " + p.kern_commit_fecha + ")"],
      ["Su repo", p.kern_intacto ? "sin cambios tras la corrida (git status comparado)" : "cambió durante la corrida: revisar"],
      [N.enVivo ? "Corrió" : "Congelada", isNaN(fecha) ? p.congelada_utc : fecha.toLocaleString("es-CL", { dateStyle: "medium", timeStyle: "short", hour12: false })],
      ["Duración", U.num(p.segundos, 0) + " s"],
      ["Modelo de lenguaje", "ninguno: el motor corrió en su modo de reglas"],
      ["Mundo", m.skus + " SKU · " + m.proveedores + " proveedores · " + m.semanas + " semanas"]
    ];
    if (m5) {
      filas.push(["Demanda", "M5, tienda " + m5.tienda + ", del " + m5.desde + " al " + m5.hasta + " (" + m5.archivo + ")"]);
      filas.push(["Productos", m5.criterio]);
      filas.push(["Licencia de M5", m5.licencia]);
    }
    filas.push(["Semilla", String(m.semilla) + (m5 ? " · para stock, proveedores y plazos" : " · régimen " + m.regimen), true]);
    filas.push(["Replanificación", "cada " + m.replan_cada + " semanas (" + replan.join(", ") + (todasOk ? "): todas bien" : "): con fallas")]);
    t = tarjeta();
    t.appendChild(el("h2", null, "La corrida"));
    t.appendChild(dl(filas));
    raiz.appendChild(t);

    t = tarjeta();
    t.appendChild(el("h2", null, "Qué es simulado y qué es real"));
    t.appendChild(lista([
      m5 ? ["Real y pública: la demanda.", "Ventas semanales de " + m.skus + " productos de M5, ventas diarias públicas de una cadena minorista de EE.UU., elegidos con una regla fija."]
        : ["Simulado: el mundo.", "La demanda, los proveedores y los costos salen de un sorteo con semilla. No es la operación de ninguna empresa."],
      m5 ? ["Simulado: el resto.", "Stock inicial, proveedores, plazos reales y costos salen de un sorteo con semilla. No es la operación de esa cadena ni de ninguna empresa."] : null,
      ["Real: la ejecución.", "La política la calculó el motor de inventario de Narvi; las alertas, sus monitores; los niveles, su ruteo."],
      ["De Narvi: el cruce.", "Juntar las alertas con los pedidos en camino lo hace esta plataforma, y lo dice donde lo muestra."],
      window.VIVO && window.VIVO.cerebro()
        ? ["Gobernanza: guion y Claude.", "Responde primero con un guion de órdenes. Si no entiende, le pregunta a Claude (" + N.vivo.cerebro.modelo +
          "), que lee esta corrida y contesta como lector: no calcula ni firma, y cada cifra que dice está en la corrida (el servidor lo revisa). " +
          "A Anthropic salen la corrida resumida y tus preguntas, nunca la llave. Cada respuesta dice quién la dio."]
        : ["Guionado: Gobernanza.", "Responde y actúa con órdenes escritas sobre estos datos. No hay modelo de lenguaje."]
    ]));
    raiz.appendChild(t);

    // Lo del dueño, que las ventanas de los módulos ya no muestran: estado en el catálogo, modalidad, repo y licencia.
    // La demo publicada no trae repos ni licencias: ahí la tabla dice solo el estado de cada módulo.
    var dueno = N.modulos.some(function (x) { return x.repo != null; });
    t = tarjeta();
    t.appendChild(el("h2", null, "Módulos del catálogo"));
    t.appendChild(el("p", "sub", "Del catálogo de Narvi (" + N.CAT.archivo + ", " + N.CAT.commit + ", " + N.CAT.fecha + ")" +
      (dueno ? ": para el dueño, no para quien opera." : ": en qué estado está cada módulo.")));
    var tw = el("div", "tabla-w"), tb = el("table", "tabla tabla--corta"), cab = el("tr"), cuerpo = el("tbody");
    (dueno ? ["Módulo", "Estado", "Modalidad", "Repo", "Licencia"] : ["Módulo", "Estado"]).forEach(function (x) { var th = el("th", null, x); th.scope = "col"; cab.appendChild(th); });
    var th0 = el("thead");
    th0.appendChild(cab);
    tb.appendChild(th0);
    N.modulos.forEach(function (x) {
      var tr = el("tr");
      if (x.nombre === estado.modulo) { tr.className = "fila-foco"; tr.id = "proc-modulo"; tr.setAttribute("aria-current", "true"); }
      (dueno ? [x.nombre, x.palabra, x.modalidad, x.repo + (x.visibilidad && x.visibilidad !== "—" ? " · " + x.visibilidad : ""), x.licencia]
        : [x.nombre, x.palabra]).forEach(function (v, i) {
        tr.appendChild(el("td", i ? null : "t1", v == null ? "—" : String(v)));
      });
      cuerpo.appendChild(tr);
    });
    tb.appendChild(cuerpo);
    tw.appendChild(tb);
    t.appendChild(tw);
    raiz.appendChild(t);

    t = tarjeta();
    t.appendChild(el("h2", null, "Umbrales, ruteo y módulos"));
    t.appendChild(el("p", "sub", "Leídos de la configuración del motor y del catálogo de Narvi, no copiados a mano."));
    var niv = Object.keys(N.rutasPorNivel).sort().map(function (k) { return N.rutasPorNivel[k] + " en " + k; }).join(", ");
    t.appendChild(dl([
      ["Cobertura crítica", U.num(C.umbrales.cobertura_critica_dias, 0) + " días"],
      ["Techo de exceso", U.num(C.umbrales.exceso_dias, 0) + " días de cobertura"],
      ["Ventana de firma", N.ventanaMin + " minutos"],
      ["Rutas", N.totalRutas + " tipos de alerta: " + niv],
      ["Módulos", N.modulos.length + " en el catálogo (" + N.CAT.archivo + ", " + N.CAT.commit + ", " + N.CAT.fecha + ")"]
    ]));
    raiz.appendChild(t);

    t = tarjeta();
    t.appendChild(el("h2", null, "Lo que esta corrida no trae"));
    t.appendChild(lista([
      ["Firmas de personas.", "En una simulación nadie firma: por eso todo sigue en «espera firma» y no hay bitácora de firmadas, ajustadas ni rechazadas."],
      ["La fecha real de llegada.", "De un pedido en camino se muestra la fecha prometida. La real la conoce el simulador, no la operación: no se exporta."],
      ["Series de lead time.", "El puente del simulador no escribe recepciones, así que ese monitor no tiene con qué disparar."],
      ["Dinero.", "Los costos del mundo simulado no tienen moneda. La pantalla muestra días y unidades."],
      ["Otros módulos.", "Solo el de inventario manda datos. Kern y la Costura de compras muestran una muestra verificada de sus eventos; los demás, para qué sirven."]
    ]));
    raiz.appendChild(t);
    return raiz;
  }

  // ---------- pestañas ----------
  var pendiente = [];
  function pintarMuelle() {
    var dock = $("#dock");
    dock.textContent = "";
    estado.pestanas.forEach(function (k) {
      var b = el("button");
      b.type = "button";
      b.dataset.v = k;
      b.draggable = true;
      b.appendChild(U.glifo(VISTA[k].i));
      b.appendChild(el("span", null, VISTA[k].corto));
      b.setAttribute("aria-label", "Pestaña " + VISTA[k].t);
      if (k === estado.vista) b.setAttribute("aria-current", "page");
      b.addEventListener("click", function () { ir(k); });
      // reordenar arrastrando
      b.addEventListener("dragstart", function (e) { e.dataTransfer.setData("text/plain", k); e.dataTransfer.effectAllowed = "move"; });
      b.addEventListener("dragover", function (e) { e.preventDefault(); });
      b.addEventListener("drop", function (e) {
        e.preventDefault();
        var origen = e.dataTransfer.getData("text/plain"), a = estado.pestanas.indexOf(origen), z = estado.pestanas.indexOf(k);
        if (a < 0 || z < 0 || a === z) return;
        estado.pestanas.splice(a, 1);
        estado.pestanas.splice(z, 0, origen);
        pintarMuelle();
        window.PLATAFORMA.anotar("info", "pestaña " + VISTA[origen].corto + " movida a mano");
      });
      dock.appendChild(b);
    });
  }
  function pintar() {
    var cont = $("#vista"), v = VISTA[estado.vista];
    U.tipHide();
    if (pico) { pico.destroy(); pico = null; }
    if (window.MESA && window.MESA.destruir) window.MESA.destruir();
    picos.forEach(function (p) { p.g.destroy(); });
    picos = [];
    pendiente = [];
    function montar(fn) { pendiente.push(fn); }
    var nodo = estado.vista === "plataforma" ? window.PLATAFORMA.vista(montar, { periodo: estado.periodo, marca: marca })
      : estado.vista === "centro" ? vCentro(montar) : estado.vista === "ensayo" ? window.ENSAYO.vista()
      : estado.vista === "evidencia" ? vEvidencia(montar)
      : estado.vista === "registro" ? vRegistro() : vProcedencia();
    cont.textContent = "";
    cont.appendChild(nodo);
    // Los gráficos se crean con la vista ya en el documento: necesitan medir su caja.
    pendiente.forEach(function (fn) { fn(); });
    $("#v-titulo").textContent = v.t;
    $("#v-sub").textContent = v.s;
    $("#periodo").hidden = !v.periodo;
    Array.prototype.forEach.call(document.querySelectorAll("#dock button"), function (b) {
      if (b.dataset.v === estado.vista) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
    });
  }
  function ir(vista) {
    if (!VISTA[vista]) return;
    var cont = $("#vista"), cambia = vista !== estado.vista;
    estado.vista = vista;
    if (vista !== "procedencia") estado.modulo = null;
    if (!cambia || U.REDUCE.matches) { pintar(); $("#stage").scrollTop = 0; alModulo(); return; }
    cont.classList.add("sale");
    setTimeout(function () {
      pintar();
      $("#stage").scrollTop = 0;
      alModulo();
      cont.classList.remove("sale");
    }, 150);
  }
  /** Adonde lleva Gobernanza cuando le piden un módulo: Procedencia, con la fila del módulo marcada y a la vista. */
  function irAModulo(nombre) {
    estado.modulo = nombre;
    ir("procedencia");
  }
  function alModulo() {
    var fila = estado.modulo && document.getElementById("proc-modulo");
    if (fila) fila.scrollIntoView({ block: "center" });
  }
  function mover(k, donde) {
    var a = estado.pestanas.indexOf(k);
    if (a < 0) return;
    estado.pestanas.splice(a, 1);
    if (donde === "inicio") estado.pestanas.unshift(k); else estado.pestanas.push(k);
    pintarMuelle();
    pulsar(k);
  }
  function pulsar(k) {
    var b = document.querySelector('#dock button[data-v="' + k + '"]');
    if (!b || U.REDUCE.matches || !b.animate) return;
    b.animate([{ boxShadow: "0 0 0 0 var(--focus)" }, { boxShadow: "0 0 0 9px transparent" }], { duration: 900, easing: "ease-out" });
  }
  function seleccionar(id) {
    if (!N.porId[id]) return;
    estado.sel = id;
    Array.prototype.forEach.call(document.querySelectorAll("#vista [data-id]"), function (n) {
      n.setAttribute("aria-pressed", String(n.dataset.id === id));
    });
    if (pico) { pico.set(opcionesPico(N.porId[id], false)); notaPico(); }
    if (window.MESA && estado.vista === "centro") window.MESA.actualizarInspector(id);
  }
  function periodo(p) {
    estado.periodo = p;
    Array.prototype.forEach.call(document.querySelectorAll("#periodo button"), function (b) {
      b.setAttribute("aria-pressed", String(Number(b.dataset.p) === p));
    });
    pintarBarras();
    window.PLATAFORMA.periodo(p);
    if (pico && N.porId[estado.sel]) pico.set(opcionesPico(N.porId[estado.sel], false));
    if (window.MESA && estado.vista === "centro") window.MESA.alCambiarPeriodo(p);
    picos.forEach(function (x) { x.g.set(opcionesPico(x.v, true)); });
  }
  function retraso(prender) {
    estado.retraso = prender == null ? !estado.retraso : !!prender;
    $("#gd").classList.toggle("con-retraso", estado.retraso);
    var b = $("#btn-retraso");
    b.setAttribute("aria-pressed", String(estado.retraso));
    return estado.retraso;
  }
  function iniciar() {
    var per = $("#periodo");
    N.periodos.forEach(function (p) {
      var b = el("button", null, p + " semanas");
      b.type = "button";
      b.dataset.p = String(p);
      b.setAttribute("aria-pressed", String(p === estado.periodo));
      b.addEventListener("click", function () { periodo(p); });
      per.appendChild(b);
    });
    $("#btn-retraso").addEventListener("click", function () {
      var on = retraso();
      window.PLATAFORMA.anotar("info", "capa de retraso " + (on ? "prendida" : "apagada") + " a mano");
    });
    pintarMuelle();
    pintar();
  }

  return { iniciar: iniciar, ir: ir, irAModulo: irAModulo, seleccionar: seleccionar, mover: mover, pulsar: pulsar, retraso: retraso,
    nombre: function (k) { return VISTA[k] ? VISTA[k].corto : k; }, estado: estado };
})();
