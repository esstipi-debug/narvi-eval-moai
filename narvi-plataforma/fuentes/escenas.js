/* La pestaña Ensayo: dos pedidos de otras áreas, contestados por el motor. Marketing pide una promo
   y compras quiere comprar de más. Las escenas vienen en la corrida (bloque «escenas», que arma
   escenas.py con funciones de Kern): esta página no calcula nada, solo muestra. La palanca «Atraso
   del proveedor» cambia entre las dos variantes que el motor ya contestó. No es la «capa de retraso»,
   que mide qué tan viejo es cada dato. */
window.ENSAYO = (function () {
  "use strict";
  var U = window.NU, N = window.NARVI, E = N.C.escenas || null;
  var el = U.el;
  var estado = { atraso: false, foco: null, campana: {} };
  var raiz = null;

  var RESP = { "da": { st: "ok", g: "ok", t: "Da" }, "da una parte": { st: "note", g: "medium", t: "Da una parte" },
    "no da": { st: "alert", g: "high", t: "No da" } };
  var NOMBRE_PROMO = { como_la_pidio: "Como la pidió", del_tamano_que_hay: "Del tamaño que hay", arrancar_mas_tarde: "Arrancar más tarde" };

  // ---------- piezas chicas ----------
  function u(x) { return U.num(x, Number(x) % 1 ? 1 : 0) + " u"; }
  function dias(x) { return U.num(x, 0) + (x === 1 ? " día" : " días"); }
  function sem(n) { return n + (n === 1 ? " semana" : " semanas"); }
  function pct(x) { return U.num(x * 100, 0) + " %"; }
  function cod(sku) { return sku.replace("SKU-", "SKU "); }
  function hay() { return !!(E && E.promo && E.compra); }
  function v(esc) { return esc[estado.atraso ? "con_atraso" : "sin_atraso"]; }
  function chip(st, texto, glifo) {
    var c = el("span", "gd-status");
    if (st) c.dataset.st = st;
    if (glifo) c.appendChild(U.glifo(glifo));
    c.appendChild(document.createTextNode(texto));
    return c;
  }
  function chipResp(r) { var x = RESP[r] || RESP["no da"]; return chip(x.st, x.t, U.G[x.g]); }
  function boton(texto, fn, cls) {
    var b = el("button", "gd-btn" + (cls ? " " + cls : ""), texto);
    b.type = "button";
    b.addEventListener("click", fn);
    return b;
  }
  function lista(items) {
    var ul = el("ul", "es-evid");
    items.forEach(function (s) { ul.appendChild(el("li", null, s)); });
    return ul;
  }
  function stockHoy(sku) { var s = N.C.series[sku]; return s ? s.stock[s.stock.length - 1] : 0; }
  function camino(x, clave) { return x.caminos.filter(function (c) { return c.clave === clave; })[0] || null; }
  function textoAtraso(esc) {
    var c = esc.con_atraso;
    if (!c.atraso_semanas) return esc.proveedor + " no se atrasó en " + c.entregas + " entregas: el atraso no cambia nada.";
    return esc.proveedor + " se atrasó en " + c.entregas_tarde + " de " + c.entregas + " entregas, " + sem(c.atraso_semanas) + " cada vez.";
  }

  // ---------- la promo ----------
  function leePromo(x) {
    if (x.respuesta === "da") return "Lo que hay y lo que llega antes alcanzan.";
    if (x.respuesta === "da una parte") return u(x.disponible_ya_u) + " ya; el resto, con una compra nueva.";
    return "No queda nada libre para la promo en esa fecha.";
  }
  function detallePromo(c) {
    if (c.clave === "arrancar_mas_tarde" && c.arranca_en_semanas == null) return "ninguna semana hasta la " + c.hasta_semana + " alcanza";
    if (c.respuesta === "da") return u(c.pide_u);
    return u(c.disponible_ya_u) + " ya · faltan " + u(c.faltan_u);
  }
  function caminosPromo(x) {
    var caja = el("div", "es-caminos");
    caja.appendChild(el("h3", "es-h", "Caminos que contestó el motor"));
    var ul = el("ul", "es-lista");
    x.caminos.forEach(function (c) {
      var li = el("li", "es-camino");
      var nombre = c.clave === "arrancar_mas_tarde" && c.arranca_en_semanas ? "Arrancar en " + sem(c.arranca_en_semanas) : NOMBRE_PROMO[c.clave];
      li.appendChild(el("span", "es-n", nombre));
      li.appendChild(el("span", "es-d", detallePromo(c)));
      li.appendChild(chipResp(c.respuesta));
      ul.appendChild(li);
    });
    caja.appendChild(ul);
    caja.appendChild(el("p", "nota", "El motor no elige entre estos caminos: dice qué da y qué no. Decide quien firma."));
    return caja;
  }
  function tPromo() {
    var e = E.promo, x = v(e), P = E.parametros;
    var t = el("section", "gd-card es-card");
    t.dataset.escena = "promo";
    cabecera(t, "Marketing pide una promo", e.sku + " · " + e.proveedor);
    t.appendChild(el("p", "es-pide", "+" + pct(P.promo_alza) + " de la venta durante " + sem(P.promo_semanas) + ", que arranca en " +
      sem(P.promo_arranca_en_semanas) + ": " + u(x.pide_u) + " extra."));
    var fila = el("div", "es-veredicto");
    fila.appendChild(chipResp(x.respuesta));
    fila.appendChild(el("span", null, leePromo(x)));
    t.appendChild(fila);
    t.appendChild(lista([
      "Primero se reserva la venta normal hasta que termina la promo: " + u(x.comprometido_u) + ".",
      "Hay " + u(stockHoy(e.sku)) + " en estante y llegan " + u(x.llega_antes_u) + " antes del arranque" +
        (estado.atraso ? ", contando el atraso." : ", según la fecha prometida."),
      x.faltan_u > 0 ? "Faltan " + u(x.faltan_u) + ". Una compra nueva tarda " + dias(x.compra_nueva_dias) +
        (x.a_tiempo ? ": llega a tiempo." : ": no llega para el arranque.") : "No falta nada."
    ]));
    t.appendChild(caminosPromo(x));
    if (estado.atraso) t.appendChild(el("p", "nota", "Atraso del proveedor: " + textoAtraso(e) + " Acá se supone que lo que viene en camino también llega tarde."));
    pie(t, "promo");
    return t;
  }

  // ---------- la compra ----------
  function cambioCompra(e) {
    var a = e.sin_atraso, b = e.con_atraso, rec = camino(b, b.recomendado);
    var base = "el plazo pasa de " + dias(a.plazo_dias) + " a " + dias(b.plazo_dias);
    return a.recomendado === b.recomendado ? base + " y la respuesta no cambia." : base + " y el motor pasa a recomendar «" + (rec ? rec.nombre : b.recomendado) + "».";
  }
  function caminosCompra(x, e) {
    var caja = el("div", "es-caminos");
    caja.appendChild(el("h3", "es-h", "Caminos, en el orden del motor"));
    var ul = el("ul", "es-lista");
    x.caminos.forEach(function (c) {
      var li = el("li", "es-camino" + (c.recomendado ? " es-rec" : ""));
      li.appendChild(el("span", "es-n", c.nombre));
      li.appendChild(el("span", "es-d", (c.clave === "none" ? "sin compra" : u(c.unidades)) + " · " + dias(c.cobertura_dias)));
      if (c.recomendado) li.appendChild(chip("ok", "Recomendado", U.G.ok));
      else if (c.cobertura_dias > e.tope_sano_dias) li.appendChild(chip("note", "Pasa el tope", U.G.medium));
      ul.appendChild(li);
    });
    caja.appendChild(ul);
    caja.appendChild(el("p", "nota", "El motor ordena los caminos con plata; acá se muestran en unidades y días de cobertura."));
    return caja;
  }
  function tCompra() {
    var e = E.compra, x = v(e), P = E.parametros, ap = camino(x, "approve");
    var t = el("section", "gd-card es-card");
    t.dataset.escena = "compra";
    cabecera(t, "Compras quiere comprar de más", e.sku + " · " + e.proveedor);
    t.appendChild(el("p", "es-pide", "Comprar " + sem(P.compra_semanas) + " de venta de una vez: " + u(e.compra_u) + "."));
    var fila = el("div", "es-veredicto");
    fila.appendChild(x.freno ? chip("alert", "Freno", U.G.high) : chip("ok", "Va", U.G.ok));
    fila.appendChild(el("span", null, x.freno ? "Tu compra lo lleva a " + dias(ap.cobertura_dias) + "; el tope sano es " + dias(e.tope_sano_dias) + "."
      : "El motor recomienda tu jugada."));
    t.appendChild(fila);
    t.appendChild(lista([
      "Hoy cubre " + dias(x.cobertura_hoy_dias) + " contando lo que viene en camino.",
      "El tope sano es el umbral de exceso de los monitores: " + dias(e.tope_sano_dias) + ".",
      "Una compra nueva tarda " + dias(x.plazo_dias) + (estado.atraso ? ", contando el atraso." : ", según el plazo prometido.")
    ]));
    t.appendChild(caminosCompra(x, e));
    if (estado.atraso) {
      var c = cambioCompra(e);
      t.appendChild(el("p", "nota", "Atraso del proveedor: " + textoAtraso(e) + " Con el atraso, " + c));
    }
    pie(t, "compra");
    return t;
  }

  // ---------- la vista ----------
  function cabecera(t, titulo, sub) {
    var h = el("div", "panel-h"), hl = el("div");
    hl.appendChild(el("h2", null, titulo));
    hl.appendChild(el("p", "sub", sub));
    h.appendChild(hl);
    t.appendChild(h);
  }
  function pie(t, k) {
    var ac = el("div", "acciones");
    ac.appendChild(boton("Explicame", function () {
      window.GOB.preguntar(k === "promo" ? "Explicame la promo del Ensayo" : "Explicame la compra del Ensayo", function () { return explicar(k); });
    }, "gd-btn--s"));
    t.appendChild(ac);
    t.appendChild(el("p", "es-firma", "Firma una persona: el freno no bloquea y este prototipo no firma."));
  }
  function cabezaVista() {
    var h = el("section", "gd-card es-cab"), izq = el("div");
    izq.appendChild(el("p", "micro", "Mundo simulado · no es la operación de ninguna empresa"));
    izq.appendChild(el("p", "es-pista", estado.atraso
      ? "Atraso prendido: lo que viene en camino llega tarde y el motor vuelve a contestar. Compará con lo de antes."
      : "Probá prender el atraso del proveedor: supone que se atrasa como ya se atrasó, y el motor vuelve a contestar."));
    izq.appendChild(el("p", "sub", "Cada producto lo elige una regla fija. La promo: " + E.promo.regla + ". La compra: " + E.compra.regla + "."));
    h.appendChild(izq);
    var b = boton("Atraso del proveedor: " + (estado.atraso ? "prendido" : "apagado"), function () {
      atraso();
      window.PLATAFORMA.anotar("info", "atraso del proveedor " + (estado.atraso ? "prendido" : "apagado") + " a mano");
    }, estado.atraso ? "gd-btn--s" : "gd-btn--s gd-btn--pri");
    b.id = "btn-atraso";
    b.setAttribute("aria-pressed", String(estado.atraso));
    b.title = "Supone que el proveedor se atrasa como ya se atrasó antes. No es la capa de retraso, que mide la edad de los datos.";
    h.appendChild(b);
    return h;
  }
  // ---------- campaña operativa (6 decisiones sobre Kern + Sting + Mesa) ----------
  function eleccionDe(d) {
    var k = estado.campana[d.clave] || "gobernada";
    return d.opciones.filter(function (o) { return o.clave === k; })[0] || d.opciones[0];
  }
  function tCampana() {
    var cam = E.campana;
    if (!cam || !cam.decisiones || !cam.decisiones.length) return null;
    var t = el("section", "gd-card es-card es-campana");
    t.dataset.escena = "campana";
    cabecera(t, "Campaña operativa · 6 decisiones", "Kern + Sting + Mesa de Negociación · " + (cam.sku_base || ""));
    var sumIrb = 0, sumCap = 0, sumMar = 0, totDocs = 0, totPausas = 0;
    cam.decisiones.forEach(function (d) {
      var o = eleccionDe(d);
      sumIrb += o.impacto_irb12;
      sumCap += o.captura_bps;
      sumMar += o.margen_neto_bps;
      totDocs += o.docs_bloqueados || 0;
      if (o.pausa_cobranza) totPausas += 1;
    });
    var n = cam.decisiones.length;
    var avgIrb = Math.round(sumIrb / n), avgCap = Math.round(sumCap / n / 100), avgMar = Math.round(sumMar / n / 100);
    var res = el("div", "es-veredicto");
    res.appendChild(chip(avgIrb <= 50 && avgCap >= 80 ? "ok" : avgIrb <= 70 ? "note" : "alert",
      "IRB-12 " + avgIrb + "/100", avgIrb <= 50 ? U.G.ok : avgIrb <= 70 ? U.G.medium : U.G.high));
    res.appendChild(el("span", null, "Captura gobernada " + avgCap + " % · Margen neto " + avgMar +
      " % · PDF hostiles bloqueados: " + totDocs + " · Pausas cobranza: " + totPausas + "."));
    t.appendChild(res);
    var ul = el("ul", "es-lista es-camp-lista");
    cam.decisiones.forEach(function (d) {
      var actual = eleccionDe(d);
      var li = el("li", "es-camp-row");
      var top = el("div", "es-camp-top");
      top.appendChild(el("span", "es-n", d.titulo + " (" + d.motor + ")"));
      var ctrls = el("div", "es-camp-btns");
      d.opciones.forEach(function (o) {
        var activo = actual.clave === o.clave;
        var b = boton(o.clave === "gobernada" ? "Gobernada" : "Sin freno", function () {
          estado.campana[d.clave] = o.clave;
          repintar();
        }, "gd-btn--s" + (activo ? " gd-btn--pri" : ""));
        b.setAttribute("aria-pressed", String(activo));
        ctrls.appendChild(b);
      });
      top.appendChild(ctrls);
      li.appendChild(top);
      li.appendChild(el("p", "es-camp-q", d.pregunta));
      li.appendChild(el("p", "es-camp-r", actual.nombre + " — " + actual.resumen +
        " (IRB-12 " + actual.impacto_irb12 + " · captura " + Math.round(actual.captura_bps / 100) + " %)."));
      ul.appendChild(li);
    });
    t.appendChild(ul);
    t.appendChild(el("p", "es-firma", "Cada turno usa los motores reales en Nivel 0/1: el freno no bloquea y este prototipo no firma."));
    return t;
  }

  function construir() {
    var r = el("div", "v-ensayo");
    if (!hay()) {
      var t = el("section", "gd-card");
      t.appendChild(el("h2", null, "Esta corrida no trae el Ensayo"));
      t.appendChild(el("p", "sub", "Se arma al congelar la corrida (python congelar_corrida.py)."));
      r.appendChild(t);
      return r;
    }
    r.appendChild(cabezaVista());
    r.appendChild(tPromo());
    r.appendChild(tCompra());
    var cam = tCampana();
    if (cam) r.appendChild(cam);
    if (estado.foco) {
      var f = r.querySelector('[data-escena="' + estado.foco + '"]');
      if (f) f.classList.add("es-foco");
    }
    return r;
  }
  function vista() { raiz = construir(); return raiz; }
  function repintar() {
    if (!raiz || !raiz.isConnected) return;
    var nuevo = construir();
    raiz.replaceWith(nuevo);
    raiz = nuevo;
  }
  function atraso(prender) {
    estado.atraso = prender == null ? !estado.atraso : !!prender;
    repintar();
    return estado.atraso;
  }
  function foco(k) {
    estado.foco = k;
    if (window.VISTAS.estado.vista !== "ensayo") window.VISTAS.ir("ensayo"); else repintar();
    setTimeout(function () {
      var f = document.querySelector('.v-ensayo [data-escena="' + k + '"]');
      if (f && f.scrollIntoView) f.scrollIntoView({ block: "nearest", behavior: U.REDUCE.matches ? "auto" : "smooth" });
    }, 220);
  }

  // ---------- lo que dice Gobernanza ----------
  function accionAtraso() {
    var d = el("div", "ka");
    d.appendChild(boton(estado.atraso ? "Apagar el atraso del proveedor" : "Prender el atraso del proveedor", function () {
      if (window.VISTAS.estado.vista !== "ensayo") window.VISTAS.ir("ensayo");
      atraso();
      window.PLATAFORMA.anotar("ok", "atraso del proveedor: " + (estado.atraso ? "prendido" : "apagado"));
    }, "gd-btn--s"));
    return d;
  }
  function explicar(k) {
    if (!hay()) return { p: ["Esta corrida no trae el Ensayo."], voz: "Esta corrida no trae el Ensayo." };
    var e = E[k], x = v(e), P = E.parametros, p = [], voz;
    if (k === "promo") {
      var tarde = camino(x, "arrancar_mas_tarde"), otra = e[estado.atraso ? "sin_atraso" : "con_atraso"].respuesta;
      p.push("Marketing pide una promo de " + e.sku + ": +" + pct(P.promo_alza) + " de la venta por " + sem(P.promo_semanas) +
        ", que arranca en " + sem(P.promo_arranca_en_semanas) + ". Son " + u(x.pide_u) + " extra.");
      p.push(x.respuesta === "da"
        ? (estado.atraso ? "Aun con el atraso del proveedor, da" : "Con las fechas prometidas, da") + ": se reserva la venta normal (" + u(x.comprometido_u) + ") y alcanza con lo que hay más lo que llega antes."
        : (estado.atraso ? "Con el atraso del proveedor" : "Con las fechas prometidas") + ", " + x.respuesta + ": faltan " + u(x.faltan_u) +
          " y una compra nueva tarda " + dias(x.compra_nueva_dias) + "." + (tarde && tarde.arranca_en_semanas ? " Da si la promo arranca en " + sem(tarde.arranca_en_semanas) + "." : ""));
      if (otra !== x.respuesta) p.push(estado.atraso ? "Sin el atraso, " + otra + "." : "Si el proveedor se atrasa como ya se atrasó, " + otra + ": " + textoAtraso(e));
      voz = "Marketing pide una promo de " + cod(e.sku) + ". " + RESP[x.respuesta].t + ".";
    } else {
      var ap = camino(x, "approve"), rec = camino(x, x.recomendado);
      p.push("Compras quiere comprar " + sem(P.compra_semanas) + " de " + e.sku + " de una vez: " + u(e.compra_u) + ".");
      p.push(x.freno ? "El motor frena: hoy cubre " + dias(x.cobertura_hoy_dias) + " contando lo que viene, el tope sano es " + dias(e.tope_sano_dias) +
        " y tu compra lo lleva a " + dias(ap.cobertura_dias) + ". Recomienda «" + rec.nombre + "»." : "El motor recomienda tu jugada: queda en " + dias(ap.cobertura_dias) + ".");
      p.push("Con el atraso del proveedor, " + cambioCompra(e));
      voz = "Compras quiere comprar " + sem(P.compra_semanas) + " de " + cod(e.sku) + ". " + (x.freno ? "El motor frena la compra." : "El motor la recomienda.");
    }
    p.push("Lo contesta el motor. El freno no bloquea: decide quien firma.");
    return { p: p, cards: [accionAtraso()], voz: voz };
  }
  function resumenAtraso() {
    if (!hay()) return { p: ["Esta corrida no trae el Ensayo."], voz: "Esta corrida no trae el Ensayo." };
    var pr = E.promo, co = E.compra, a = pr.sin_atraso.respuesta, b = pr.con_atraso.respuesta;
    var linea = "La promo de " + pr.sku + (a === b ? ": " + a + ", con o sin atraso." : ": sin el atraso, " + a + "; con el atraso, " + b + ".");
    var compra = "La compra de " + co.sku + ": " + cambioCompra(co);
    return { p: [estado.atraso ? "Prendí el atraso del proveedor en el Ensayo." : "Apagué el atraso del proveedor en el Ensayo."],
      lista: [linea, compra], pie: textoAtraso(pr),
      voz: (estado.atraso ? "Prendí el atraso del proveedor. " : "Apagué el atraso del proveedor. ") + "La promo " + (estado.atraso ? b : a) + "." };
  }

  return { vista: vista, hay: hay, atraso: atraso, foco: foco, explicar: explicar, resumenAtraso: resumenAtraso, estado: estado };
})();
