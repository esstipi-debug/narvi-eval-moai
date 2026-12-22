/* Ventanas flotantes de vidrio sobre el escenario: fichas, búsqueda y cruce.
   Las abre la persona o Gobernanza. Se arrastran por el título, se cierran con la cruz o con Esc. */
window.VENTANAS = (function () {
  "use strict";
  var U = window.NU, N = window.NARVI;
  var $ = U.$, el = U.el;
  var capa = null, abiertas = [], z = 10, MAX = 4;
  var PASO_X = 34, PASO_Y = 54;   // corrimiento de la cascada: deja a la vista el título y la cruz de la de atrás

  function porId(id) { for (var i = 0; i < abiertas.length; i++) if (abiertas[i].id === id) return abiertas[i]; return null; }
  function alFrente(w) {
    w.nodo.style.zIndex = String(++z);
    abiertas.forEach(function (x) { x.nodo.dataset.activa = String(x === w); });
  }
  function cerrar(id) {
    var w = porId(id);
    if (!w) return false;
    if (w.alCerrar) w.alCerrar();
    w.nodo.remove();
    abiertas = abiertas.filter(function (x) { return x !== w; });
    if (abiertas.length) alFrente(abiertas[abiertas.length - 1]);
    return true;
  }
  function cerrarTodas() { var n = abiertas.length; abiertas.slice().forEach(function (w) { cerrar(w.id); }); return n; }

  /** @param {{id: string, titulo: string, sub?: string, cuerpo: Node, ancho?: number, alCerrar?: Function}} o */
  function abrir(o) {
    capa = capa || $("#ventanas");
    var previa = porId(o.id);
    if (previa) cerrar(o.id);
    while (abiertas.length >= MAX) cerrar(abiertas[0].id);

    var nodo = el("section", "vt vidrio");
    nodo.setAttribute("role", "dialog");
    nodo.setAttribute("aria-label", o.titulo);
    nodo.tabIndex = -1;
    nodo.style.width = "min(" + (o.ancho || 430) + "px, calc(100% - 24px))";
    var cab = el("header", "vt-cab");
    var tit = el("div", "vt-tit");
    tit.appendChild(el("h3", null, o.titulo));
    if (o.sub) tit.appendChild(el("p", null, o.sub));
    var x = el("button", "gd-icon vt-x");
    x.type = "button";
    x.setAttribute("aria-label", "Cerrar " + o.titulo);
    x.appendChild(U.glifo(U.ico('<path d="M6 6l12 12M18 6L6 18"/>')));
    cab.appendChild(tit);
    cab.appendChild(x);
    var cuerpo = el("div", "vt-cuerpo");
    cuerpo.appendChild(o.cuerpo);
    nodo.appendChild(cab);
    nodo.appendChild(cuerpo);
    capa.appendChild(nodo);

    // en cascada desde la derecha: cada una baja lo que mide un título, así el de la anterior queda a la vista
    var n = abiertas.length, rc = capa.getBoundingClientRect();
    var tope = rc.width - nodo.offsetWidth - 12;
    nodo.style.left = Math.max(12, Math.min(tope, tope - 16 - n * PASO_X)) + "px";
    nodo.style.top = Math.min(22 + n * PASO_Y, Math.max(22, rc.height - nodo.offsetHeight - 80)) + "px";

    var w = { id: o.id, nodo: nodo, alCerrar: o.alCerrar };
    abiertas.push(w);
    alFrente(w);
    x.addEventListener("click", function () { cerrar(o.id); });
    nodo.addEventListener("pointerdown", function () { alFrente(w); });
    nodo.addEventListener("keydown", function (e) { if (e.key === "Escape") { e.stopPropagation(); cerrar(o.id); } });

    // arrastre por el título (no en teléfono: ahí la ventana es una hoja fija)
    cab.addEventListener("pointerdown", function (e) {
      if (e.target.closest("button") || U.ANGOSTO.matches) return;
      var r0 = nodo.getBoundingClientRect(), rc0 = capa.getBoundingClientRect();
      var dx = e.clientX - r0.left, dy = e.clientY - r0.top;
      cab.setPointerCapture(e.pointerId);
      function mover(ev) {
        nodo.style.left = U.clamp(ev.clientX - rc0.left - dx, 4, rc0.width - r0.width - 4) + "px";
        nodo.style.top = U.clamp(ev.clientY - rc0.top - dy, 4, Math.max(4, rc0.height - 60)) + "px";
      }
      function soltar() { cab.removeEventListener("pointermove", mover); cab.removeEventListener("pointerup", soltar); cab.removeEventListener("pointercancel", soltar); }
      cab.addEventListener("pointermove", mover);
      cab.addEventListener("pointerup", soltar);
      cab.addEventListener("pointercancel", soltar);
    });
    if (!U.REDUCE.matches && nodo.animate) nodo.animate([{ opacity: 0, transform: "translateY(10px) scale(0.98)" }, { opacity: 1, transform: "none" }], { duration: 220, easing: "cubic-bezier(0.22, 1, 0.36, 1)" });
    return w;
  }

  // ---------- piezas ----------
  function chip(st, texto) { var c = el("span", "gd-status", texto); if (st) c.dataset.st = st; return c; }
  function dl(pares) {
    var d = el("dl", "dl");
    pares.forEach(function (p) { d.appendChild(el("dt", null, p[0])); d.appendChild(el("dd", null, p[1])); });
    return d;
  }
  function nota(texto) { return el("p", "vt-nota", texto); }
  function boton(texto, fn, primario) {
    var b = el("button", "gd-btn gd-btn--s" + (primario ? " gd-btn--pri" : ""), texto);
    b.type = "button";
    b.addEventListener("click", fn);
    return b;
  }

  // ---------- un módulo de Narvi: para qué le sirve a quien opera, qué completaría acá y qué publica ----------
  // Lo del dueño (estado del catálogo, modalidad, repo, licencia) está en Procedencia.
  var CLASES = { record: "registro", alert: "alerta", proposal: "propuesta", signature: "firma", execution: "ejecución", undo: "marcha atrás" };
  function fecha(iso) {
    var f = new Date(iso);
    return isNaN(f) ? "" : f.toLocaleString("es-CL", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false });
  }
  function modulo(m) {
    var c = el("div"), fila = el("div", "vt-chips");
    fila.appendChild(chip(m.conectado ? "ok" : m.flujo ? "note" : "",
      m.conectado ? "con datos en esta pantalla" : m.flujo ? "publica eventos: muestra" : "todavía sin conectar"));
    fila.appendChild(chip("", m.palabra));
    c.appendChild(fila);
    c.appendChild(el("p", "vt-p", m.paraQue));
    if (m.completaria) {
      var pc = el("p", "vt-p mod-completa");
      pc.appendChild(el("b", null, m.conectado ? "En esta pantalla: " : "Completaría acá: "));
      pc.appendChild(document.createTextNode(m.completaria));
      c.appendChild(pc);
    }
    if (m.flujo && m.flujo.sobres.length) {
      c.appendChild(el("p", "micro vt-grupo", "Sus últimos eventos"));
      var ul = el("ul", "ev-lista");
      m.flujo.sobres.slice(-5).reverse().forEach(function (s) {
        var li = el("li", "ev"), cuerpo = el("span", "ev-c");
        li.appendChild(el("span", "ev-t", fecha(s.cuando)));
        cuerpo.appendChild(el("span", "ev-r", s.resumen));
        cuerpo.appendChild(el("span", "fila-s", (CLASES[s.clase] || s.clase) + " · " + s.rol));
        li.appendChild(cuerpo);
        ul.appendChild(li);
      });
      c.appendChild(ul);
      c.appendChild(nota("Muestra del flujo de eventos del módulo, verificada con el contrato común de Narvi: " + m.flujo.total +
        " eventos, del " + fecha(m.flujo.desde) + " al " + fecha(m.flujo.hasta) + ". No es la operación de esta corrida."));
    }
    var ac = el("div", "vt-chips");
    if (m.conectado) ac.appendChild(boton("Ver el Centro", function () { window.VISTAS.ir("centro"); }, true));
    ac.appendChild(boton("Ver en Procedencia", function () { window.VISTAS.ir("procedencia"); }));
    c.appendChild(ac);
    return abrir({ id: "mod:" + m.nombre, titulo: m.nombre, sub: m.funcion || "Módulo de Narvi", cuerpo: c, ancho: 420 });
  }

  // ---------- cruce: alertas de stock × pedidos en camino ----------
  /** La tabla entera va en la ventana; la «compacta» (tres columnas) es la que cabe en el Centro. */
  function tablaCruce(filas, compacta) {
    var w = el("div", "tabla-w"), t = el("table", "tabla" + (compacta ? " tabla--corta" : ""));
    t.appendChild(el("caption", "sr-only", "Alertas de stock cruzadas con los pedidos en camino"));
    var th = el("thead"), hr = el("tr");
    var cols = compacta ? [["Producto"], ["En camino"], ["Lectura"]] : [["Producto"], ["Cobertura", "num"], ["En camino", "num"], ["Prometido"], ["Lectura"]];
    cols.forEach(function (c) { var x = el("th", c[1] || null, c[0]); x.scope = "col"; hr.appendChild(x); });
    th.appendChild(hr);
    t.appendChild(th);
    var tb = el("tbody");
    filas.forEach(function (x) {
      var tr = el("tr", "clic"), td = el("td");
      var otros = x.pedidos.length > 1 ? " · +" + (x.pedidos.length - 1) : "";
      td.appendChild(el("span", "t1", x.v.sku));
      td.appendChild(el("span", "t2", compacta ? x.v.coberturaTxt + " d de cobertura" : x.v.tp.corto));
      tr.appendChild(td);
      if (compacta) {
        td = el("td");
        if (x.proximo) {
          td.appendChild(el("span", "t1", U.num(x.unidades, 0) + " u"));
          td.appendChild(el("span", "t2", "prometido " + x.proximo.prometido_en + otros));
        } else td.textContent = "—";
        tr.appendChild(td);
      } else {
        tr.appendChild(el("td", "num", x.v.coberturaTxt + " d"));
        tr.appendChild(el("td", "num", x.pedidos.length ? U.num(x.unidades, 0) + " u" : "—"));
        td = el("td");
        if (x.proximo) {
          td.appendChild(el("span", "t1", x.proximo.prometido_en));
          td.appendChild(el("span", "t2", x.proximo.proveedor + otros));
        } else td.textContent = "—";
        tr.appendChild(td);
      }
      td = el("td");
      var c = chip(x.st, compacta ? x.corta : x.lectura);
      if (compacta) c.title = x.lectura;
      td.appendChild(c);
      tr.appendChild(td);
      tr.tabIndex = 0;
      tr.setAttribute("aria-label", x.v.sku + ": " + x.lectura.replace(/\.$/, "") + ". Abrir su ficha.");
      tr.addEventListener("click", function () { sku(x.v.sku); });
      tr.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); sku(x.v.sku); } });
      tb.appendChild(tr);
    });
    t.appendChild(tb);
    w.appendChild(t);
    return w;
  }
  function cruce() {
    var r = N.resumenCruce, c = el("div");
    c.appendChild(el("p", "vt-p", r.conPedido + " de " + r.total + " alertas de stock ya tienen un pedido en camino. " +
      r.vencidos + (r.vencidos === 1 ? " está vencido" : " están vencidos") + ", " + r.tarde + (r.tarde === 1 ? " llega" : " llegan") + " después del quiebre y " +
      r.sinPedido + (r.sinPedido === 1 ? " no tiene" : " no tienen") + " pedido."));
    c.appendChild(tablaCruce(N.cruce, window.matchMedia("(max-width: 620px)").matches));
    c.appendChild(nota("Cruce hecho por Narvi sobre dos fuentes de la corrida; el motor no netea porque su estado no trae lo que viene en camino. Los pedidos salen del simulador: en la operación los trae el módulo de compras."));
    return abrir({ id: "cruce", titulo: "Cruce: alertas × pedidos en camino", sub: "Semana " + N.ultimaSemana.slice(1) + " · fecha prometida, no la real", cuerpo: c, ancho: 560 });
  }

  // ---------- ficha de un producto: todo lo que la plataforma sabe de él ----------
  function sku(codigo) {
    var suyas = N.alertas.filter(function (v) { return v.sku === codigo; });
    var info = N.skuInfo[codigo], pedidos = N.enCaminoDe[codigo] || [], c = el("div");
    if (!info && !suyas.length) return null;
    var fila = el("div", "vt-chips");
    suyas.forEach(function (v) { fila.appendChild(chip(v.sv.st, v.tp.corto + " · " + v.valorTxt + " " + v.unidad)); });
    if (!suyas.length) fila.appendChild(chip("ok", "sin alertas"));
    c.appendChild(fila);
    var host = null, graf = null;
    if (suyas.length) {
      host = el("div");
      c.appendChild(host);
    }
    var x = N.cruce.filter(function (f) { return f.v.sku === codigo; })[0];
    var pares = [];
    if (info && info.m5) pares.push(["Producto en M5", info.m5 + " (tienda " + N.m5.tienda + "): su demanda es la venta real"]);
    if (info) pares.push(["Proveedor", info.proveedor + " · lead prometido " + info.lead_prometido_semanas + " sem."]);
    suyas.forEach(function (a) { pares.push([a.tp.n, a.linea]); });
    pares.push(["En camino", pedidos.length ? pedidos.map(function (p) { return U.num(p.unidades, 0) + " u, prometido " + p.prometido_en + (p.vencido_semanas ? " (vencido " + p.vencido_semanas + " sem.)" : ""); }).join("; ") : "nada"]);
    if (x) pares.push(["Cruce de Narvi", x.lectura]);
    c.appendChild(dl(pares));
    var ac = el("div", "vt-chips");
    if (suyas.length) {
      ac.appendChild(boton("Ver en el Centro", function () { window.VISTAS.seleccionar(suyas[0].id); window.VISTAS.ir("centro"); }, true));
      ac.appendChild(boton("Preguntar a Gobernanza", function () { window.GOB.preguntar("Explicame la alerta de " + codigo, function () { return window.GOB.r.evidencia(suyas[0]); }); }));
    }
    c.appendChild(ac);
    var w = abrir({ id: "sku:" + codigo, titulo: codigo, sub: "Todo lo que la plataforma sabe de este producto", cuerpo: c, ancho: 440,
      alCerrar: function () { if (graf) graf.destroy(); } });
    if (host) {
      var v0 = suyas[0];
      graf = window.createPeakChart(host, {
        ys: v0.serie.ys.slice(-12), xs: N.semanas.slice(-12), unidad: v0.serie.unidad, dec: v0.serie.dec, etq: v0.serie.etq + " · " + v0.sku,
        acento: v0.sv.st === "alert" ? "var(--alert)" : v0.sv.st === "note" ? "var(--note)" : "var(--graph-ink)",
        valor: v0.valor, signo: v0.signo, sufijo: v0.unidad, titulo: v0.serie.etq, leyenda: v0.leyenda, nota: v0.tp.corto, chip: "12 sem.",
        umbral: v0.serie.umbral, marca: "ultimo", chico: true, sujeto: v0.titulo
      });
    }
    return w;
  }

  // ---------- la decisión: qué propone el motor, qué advierte, qué cruza Narvi y cuándo vence ----------
  function decision(v) {
    if (!v) return null;
    var p = v.prop, c = el("div", "dec"), herr = v.reg ? (N.HERR[v.reg.herramienta] || v.reg.herramienta) : "sin ruta";
    var fila = el("div", "vt-chips");
    fila.appendChild(chip(v.sv.st, "gravedad " + v.sv.t));
    if (v.reg) fila.appendChild(chip("note", v.reg.nivel + " · " + ((N.ESTADOS[v.reg.estado] || {}).t || v.reg.estado).toLowerCase()));
    fila.appendChild(chip("", "ventana de " + N.ventanaMin + " min"));
    c.appendChild(fila);
    if (!p) {
      c.appendChild(el("p", "vt-p", "Esta alerta no dejó una propuesta en campos: queda el texto del motor, en el Registro."));
    } else {
      c.appendChild(el("p", "dec-tit", p.titular));
      c.appendChild(dl(p.lineas));
      if (p.avisos.length) {
        c.appendChild(el("p", "micro vt-grupo", "Lo que advierte el motor"));
        var ul = el("ul", "dec-avisos");
        p.avisos.forEach(function (t) { ul.appendChild(el("li", null, t)); });
        c.appendChild(ul);
      }
      if (p.cruce) {
        c.appendChild(el("p", "micro vt-grupo", "Lo que cruza Narvi"));
        var pc = el("p", "vt-p dec-cruce", p.cruce.txt);
        if (p.cruce.st) pc.dataset.st = p.cruce.st;
        c.appendChild(pc);
      }
    }
    if (v.reg) {
      var quedan = N.minutosParaVencer(v.reg), base = "Creada a las " + U.hhmm(v.reg.creado) + "; vence a las " + U.hhmm(v.reg.vence) + ", " + N.ventanaMin + " min después. ";
      if (quedan == null) c.appendChild(nota(base + "En una corrida congelada el reloj no corre: en vivo, esta ventana cuenta hacia atrás."));
      else if (quedan >= 0) fila.appendChild(chip("note", quedan < 1 ? "vence en menos de 1 min" : "vence en " + quedan + " min"));
      else {
        fila.appendChild(chip("alert", "vencida"));
        c.appendChild(nota(base + "Ya venció: en el producto no se puede firmar. Para decidir sobre datos de hoy, hay que volver a correr Kern."));
      }
    }
    var aviso = el("p", "vt-nota");
    aviso.hidden = true;
    var ac = el("div", "vt-chips dec-acciones");
    ac.appendChild(boton("Firmar en el Cockpit", function () {
      aviso.hidden = false;
      aviso.textContent = "En el producto, esto abre la tarjeta de firma del Cockpit. Este prototipo no firma.";
      window.PLATAFORMA.anotar("info", "firma pedida para " + v.sku + ": el prototipo no firma");
    }, true));
    ac.appendChild(boton("Ver la evidencia", function () { window.VISTAS.seleccionar(v.id); window.VISTAS.ir("centro"); }));
    ac.appendChild(boton("Abrir su ficha", function () { sku(v.sku); }));
    c.appendChild(ac);
    c.appendChild(aviso);
    return abrir({ id: "dec:" + v.id, titulo: "Decisión · " + v.sku, sub: v.tp.n + " · " + herr, cuerpo: c, ancho: 460 });
  }

  // ---------- búsqueda en todo lo que hay en la plataforma ----------
  function norm(s) { return String(s).toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g, ""); }
  function buscar(consulta) {
    var q = norm(consulta).trim(), c = el("div"), total = 0;
    function grupo(titulo, items, pintar) {
      if (!items.length) return;
      total += items.length;
      c.appendChild(el("p", "micro vt-grupo", titulo + " · " + items.length));
      var ul = el("ul", "vt-lista");
      items.slice(0, 8).forEach(function (it) { var li = el("li"); li.appendChild(pintar(it)); ul.appendChild(li); });
      c.appendChild(ul);
    }
    function fila(t1, t2, st, fn) {
      var b = el("button", "fila");
      b.type = "button";
      var m = el("span", "fila-m");
      m.appendChild(el("span", "fila-t", t1));
      m.appendChild(el("span", "fila-s", t2));
      var s = el("span", "sev");
      if (st) s.dataset.st = st;
      s.appendChild(U.glifo(U.G.low));
      b.appendChild(s);
      b.appendChild(m);
      b.appendChild(el("span", "fila-n", "abrir"));
      b.addEventListener("click", fn);
      return b;
    }
    var al = N.alertas.filter(function (v) { return norm(v.sku + " " + v.tp.n + " " + v.tp.corto + " " + v.sv.t + " " + (v.info ? v.info.proveedor : "")).indexOf(q) >= 0; });
    var pe = N.enCamino.filter(function (p) { return norm(p.sku + " " + p.proveedor + " pedido en camino " + (p.vencido_semanas ? "vencido atrasado" : "")).indexOf(q) >= 0; });
    var mo = N.modulos.filter(function (m) { return norm(m.nombre + " " + m.funcion + " " + m.queHace + " " + m.estado).indexOf(q) >= 0; });
    grupo("Alertas", al, function (v) { return fila(v.titulo, v.linea, v.sv.st, function () { sku(v.sku); }); });
    grupo("Pedidos en camino", pe, function (p) {
      return fila(p.sku + " · " + U.num(p.unidades, 0) + " u", p.proveedor + " · pedido " + p.pedido_en + " · prometido " + p.prometido_en + (p.vencido_semanas ? " · vencido " + p.vencido_semanas + " sem." : ""), p.vencido_semanas ? "alert" : "", function () { sku(p.sku); });
    });
    grupo("Módulos de Narvi", mo, function (m) { return fila(m.nombre, m.funcion + " · " + m.estado, m.conectado ? "ok" : "", function () { modulo(m); }); });
    if (!total) c.appendChild(el("p", "vt-p", "Nada coincide con «" + consulta + "» en las alertas, los pedidos en camino ni los módulos."));
    var w = abrir({ id: "buscar", titulo: "Búsqueda: " + consulta, sub: total + (total === 1 ? " resultado" : " resultados") + " en alertas, pedidos y módulos", cuerpo: c, ancho: 460 });
    return { w: w, total: total, alertas: al.length, pedidos: pe.length, modulos: mo.length };
  }

  // ---------- fuentes y su retraso ----------
  function retraso() {
    var c = el("div"), ul = el("ul", "vt-lista");
    N.retraso.fuentes.forEach(function (f) {
      var li = el("li", "vt-fuente"), m = el("span", "fila-m");
      m.appendChild(el("span", "fila-t", f.nombre));
      m.appendChild(el("span", "fila-s", (f.semana ? "último dato: " + f.semana + " · " : "") + f.nota));
      li.appendChild(m);
      li.appendChild(chip(f.st, f.txt));
      ul.appendChild(li);
    });
    c.appendChild(el("p", "micro vt-grupo", "Edad de cada dato"));
    c.appendChild(ul);
    // el otro retraso: lo que ya pasó su fecha prometida y sigue sin llegar
    var vencidos = N.enCamino.filter(function (p) { return p.vencido_semanas; }).sort(function (a, b) { return b.vencido_semanas - a.vencido_semanas; });
    c.appendChild(el("p", "micro vt-grupo", "Pedidos que pasaron su fecha prometida · " + vencidos.length));
    if (vencidos.length) {
      var ul2 = el("ul", "vt-lista");
      vencidos.forEach(function (p) {
        var li = el("li", "vt-fuente"), m = el("span", "fila-m");
        m.appendChild(el("span", "fila-t", p.sku + " · " + U.num(p.unidades, 0) + " u"));
        m.appendChild(el("span", "fila-s", p.proveedor + " · pedido en " + p.pedido_en + " · prometido " + p.prometido_en));
        li.appendChild(m);
        li.appendChild(chip("alert", p.vencido_semanas + " sem. tarde"));
        ul2.appendChild(li);
      });
      c.appendChild(ul2);
    } else c.appendChild(el("p", "vt-p", "Ningún pedido en camino pasó su fecha prometida."));
    c.appendChild(nota("Semanas del reloj simulado, contra la última semana de la corrida (" + N.ultimaSemana + "). El punto de reorden y el pronóstico se rehacen solo al replanificar. De un pedido en camino se sabe la fecha prometida, no cuándo llega; las semanas tarde cuentan desde la semana prometida hasta el cierre de la corrida, las dos incluidas."));
    return abrir({ id: "retraso", titulo: "Retraso: datos y entregas", sub: "Qué tan viejo es cada dato y qué pedido ya debería haber llegado", cuerpo: c, ancho: 440 });
  }

  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && abiertas.length && !e.defaultPrevented) cerrar(abiertas[abiertas.length - 1].id);
  });

  return { abrir: abrir, cerrar: cerrar, cerrarTodas: cerrarTodas, cuantas: function () { return abiertas.length; },
    modulo: modulo, cruce: cruce, sku: sku, decision: decision, buscar: buscar, retraso: retraso, tablaCruce: tablaCruce };
})();
