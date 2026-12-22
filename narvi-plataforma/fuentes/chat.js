/* Gobernanza: chat escrito y de voz. Responde primero con un guion sobre la corrida. Si el guion no
   entiende y el servidor tiene la llave de la plataforma, le pasa la pregunta a Claude (cerebro.py),
   que contesta como lector: no calcula ni firma. Sugiere y alerta: no escribe en el ERP. */
window.GOB = (function () {
  "use strict";
  var U = window.NU, N = window.NARVI, V = window.VISTAS, C = N.C;
  var $ = U.$, el = U.el;
  var log = $("#log"), entrada = $("#q");
  var nSemana = N.ultimaSemana.replace(/^S/, "");
  var PIE = "Sobre la " + N.etiqueta + " (" + N.mundo.corto + "). La firma va en el Cockpit.";

  // ---------- burbujas ----------
  function bajar() { log.scrollTop = log.scrollHeight; }
  function burbuja(quien) {
    var m = el("div", "msg msg--" + quien), b = el("div", "bubble");
    m.appendChild(b);
    log.appendChild(m);
    return b;
  }
  function nota(t) { log.appendChild(el("div", "msg msg--sys", t)); bajar(); }
  function yo(t) { burbuja("me").appendChild(el("p", null, t)); bajar(); }
  function kbtn(texto, fn, primario) {
    var b = el("button", "gd-btn gd-btn--s" + (primario ? " gd-btn--pri" : ""), texto);
    b.type = "button";
    b.addEventListener("click", fn);
    return b;
  }
  // r: { p: [párrafos], lista: [ítems], orden, p2, aviso, cards: [nodos], pie, voz }
  function decir(r, forzarVoz) {
    var b = burbuja("gov");
    if (r.quien) b.appendChild(el("span", "quien", r.quien));  // quién respondió: el guion o Claude
    (r.p || []).forEach(function (t) { b.appendChild(el("p", null, t)); });
    if (r.lista && r.lista.length) {
      var l = el(r.orden ? "ol" : "ul");
      r.lista.forEach(function (t) { l.appendChild(el("li", null, t)); });
      b.appendChild(l);
    }
    if (r.p2) b.appendChild(el("p", null, r.p2));
    if (r.aviso) {
      var pa = el("p");
      pa.appendChild(el("b", null, "Antes de firmar: "));
      pa.appendChild(document.createTextNode(r.aviso));
      b.appendChild(pa);
    }
    (r.cards || []).forEach(function (c) { b.appendChild(c); });
    if (r.pie) b.appendChild(el("p", "pie", r.pie));
    bajar();
    if ((vozOn || forzarVoz) && r.voz) hablar(r.voz);
    else if (estado === "thinking") setEstado("idle");
  }
  function herramienta(v) { return v.reg ? (N.HERR[v.reg.herramienta] || v.reg.herramienta) : "sin ruta"; }
  function cardAlerta(v) {
    var c = el("div", "kcard"), kt = el("div", "kt"), s = el("span", "sev");
    if (v.sv.st) { c.dataset.st = v.sv.st; s.dataset.st = v.sv.st; }
    s.appendChild(U.glifo(v.sv.g));
    kt.appendChild(s);
    kt.appendChild(el("span", null, v.titulo));
    var ch = el("span", "gd-status", v.sv.t);
    if (v.sv.st) ch.dataset.st = v.sv.st;
    kt.appendChild(ch);
    c.appendChild(kt);
    c.appendChild(el("div", "kl", v.linea));
    var ka = el("div", "ka");
    ka.appendChild(kbtn("Ver la evidencia", function () {
      V.seleccionar(v.id);
      V.ir("centro");
      nota("Evidencia de " + v.sku + " en el Centro.");
      if (U.ANGOSTO.matches) $("#stage").scrollIntoView({ behavior: U.REDUCE.matches ? "auto" : "smooth", block: "start" });
    }));
    ka.appendChild(kbtn("Pedir sugerencia", function () {
      preguntar("Sugerime qué hacer con " + v.sku, function () { return r.sugerenciaDe(v); });
    }, true));
    c.appendChild(ka);
    return c;
  }
  function cardSugerencia(v) {
    var c = el("div", "kcard"), kt = el("div", "kt");
    kt.appendChild(el("span", null, herramienta(v) + " · " + v.sku));
    c.appendChild(kt);
    c.appendChild(el("div", "kl", (v.reg ? v.reg.nivel + " · espera firma · ventana de " + N.ventanaMin + " min" : "sin ruta")));
    if (v.prop) c.appendChild(el("p", "kp", v.prop.corta));
    var ka = el("div", "ka");
    ka.appendChild(kbtn("Ver la decisión", function () { window.VENTANAS.decision(v); nota("Decisión de " + v.sku + " en una ventana."); }, true));
    ka.appendChild(kbtn("Firmar en el Cockpit", function () { nota("En el producto, esto abre la tarjeta de firma del Cockpit. Este prototipo no firma."); }));
    ka.appendChild(kbtn("No ahora", function () {
      espMotivo = v;
      decir({ p: ["De acuerdo. ¿Qué le falta a esta sugerencia? Tu motivo queda anotado."], voz: "De acuerdo. ¿Qué le falta a esta sugerencia?" });
      entrada.focus();
    }));
    c.appendChild(ka);
    return c;
  }

  // ---------- respuestas guionadas ----------
  function vozSku(t) { return String(t).replace(/SKU-/g, "SKU ").replace(/ · /g, ", "); }
  function enumerar(xs) { return xs.length < 2 ? xs.join("") : xs.slice(0, -1).join(", ") + " y " + xs[xs.length - 1]; }
  var GRAVE = { stockout_projected: 0, rop_breach: 1, excess_growing: 2 };
  var r = {};

  r.saludo = function () {
    // La demo publicada abre en el Ensayo: el saludo invita a lo que más muestra, el atraso del proveedor.
    if (N.publicada) {
      return { p: ["Hola. Esta es una demo de Narvi sobre un mundo simulado: no es la operación de ninguna empresa.",
        "Empezá por el Ensayo: marketing pide una promo y compras quiere comprar de más, y el motor contesta qué da y qué no. Prendé el «Atraso del proveedor» y mirá cómo cambia la respuesta."],
        cards: [accion("Prender el atraso del proveedor", function () { V.ir("ensayo"); window.ENSAYO.atraso(true); })],
        pie: "Preguntame por escrito. En esta demo contesta el guion; Claude y las corridas nuevas del motor viven en el servidor de Narvi.",
        voz: "Hola. Esta es una demo de Narvi. Empezá por el Ensayo y prendé el atraso del proveedor." };
    }
    var p = N.pendientes, top = p[0];
    var txt = "Hola. En la semana " + nSemana + " de la corrida hay " + p.length + " decisiones esperando firma: " +
      N.cuenta.altas + " alertas altas y " + N.cuenta.medias + " medias.";
    return { p: [txt, top ? "La más urgente:" : ""].filter(Boolean), cards: top ? [cardAlerta(top)] : [],
      pie: "Preguntame por escrito, o tocá la píldora para hablar.",
      voz: "Hola. Hay " + p.length + " decisiones esperando firma. La más urgente es " + vozSku(top ? top.titulo : "ninguna") + "." };
  };
  r.ayuda = function () {
    return { p: ["Esto es lo que hago en este prototipo:"],
      lista: ["Contarte qué alertas hay y de qué regla sale cada una.", "Decirte qué espera firma y sugerirte por dónde empezar, con el motivo.",
        "Manejar la pantalla: «abrí Evidencia», «mové Registro al principio», «abrí la ficha del 1003», «abrí el módulo de compras».",
        "Buscar y cruzar: «buscá proveedor-1», «cruzá las alertas con lo que viene en camino».",
        "Mostrar la capa de retraso y cambiar el estilo: «mostrá el retraso», «poné el estilo grafito».",
        "Mostrarte el Ensayo, lo que contestó el motor a otras áreas: «¿qué pasa si marketing hace una promo?», «compras quiere comprar de más» y, con el Ensayo abierto, «prendé el atraso».",
        "Avisarte de las alertas nuevas, por escrito y, si prendés la voz, hablando."],
      p2: "Lo que no hago: firmar, ajustar cantidades ni escribir en el ERP." + (window.VIVO && window.VIVO.cerebro()
        ? " Si no entiendo una pregunta, se la paso a Claude, que lee esta corrida y te contesta como lector: no calcula ni firma." : ""),
      voz: "Te cuento qué alertas hay, te sugiero por dónde empezar, manejo la pantalla, busco y cruzo información. No firmo ni escribo en el ERP." };
  };
  r.alertas = function () {
    var A = N.alertas;
    if (!A.length) return { p: ["No hay alertas abiertas en la semana " + nSemana + "."], voz: "No hay alertas abiertas." };
    var porTipo = Object.keys(N.TIPOS).filter(function (k) { return N.cuenta.porTipo(k); })
      .map(function (k) { return N.cuenta.porTipo(k) + " de «" + N.TIPOS[k].n.toLowerCase() + "»"; });
    return { p: ["Hay " + A.length + " alertas abiertas: " + enumerar(porTipo) + ".", "Las tres más urgentes:"],
      cards: A.slice(0, 3).map(cardAlerta).concat([accion("Ver las " + A.length + " en Registro", function () { V.ir("registro"); })]),
      voz: "Hay " + A.length + " alertas abiertas. " + N.cuenta.altas + " son altas. La más urgente es " + vozSku(A[0].titulo) + ": " + A[0].vozLinea + "." };
  };
  r.firmas = function () {
    var P = N.pendientes;
    if (!P.length) return { p: ["Nada espera firma."], voz: "Nada espera firma." };
    return { p: [P.length + " propuestas esperan una firma. Todas están en T2: el análisis ya corrió y el resultado quedó retenido.", "Las cinco primeras, por urgencia:"],
      lista: P.slice(0, 5).map(function (v) { return v.titulo + " — " + v.rotulo + " " + v.valorTxt + " " + v.unidad + " (" + herramienta(v) + ")."; }), orden: true,
      cards: [accion("Ver las " + P.length + " en Registro", function () { V.ir("registro"); })], pie: PIE,
      voz: P.length + " propuestas esperan una firma. La primera es " + vozSku(P[0].titulo) + "." };
  };
  r.sugerencia = function (texto) {
    var m = texto ? mencionada(texto) : null;
    if (m) return r.sugerenciaDe(m);
    var P = N.pendientes;
    if (!P.length) return { p: ["No hay nada esperando firma."], voz: "No hay nada esperando firma." };
    var f = P[0], motivos = ["Gravedad " + f.sv.t + ": " + f.tp.t.toLowerCase() + "."];
    if (!f.esPron) {
      var iguales = P.filter(function (x) { return !x.esPron && x.a.cobertura_dias === f.a.cobertura_dias; });
      motivos.push(f.a.stock === 0 ? "Ya está sin stock, con una demanda de " + U.num(f.a.demanda_diaria, 1) + " u por día."
        : "Es la de menor cobertura: " + f.coberturaTxt + " d contra un umbral de " + U.num(N.critico, 0) + " d.");
      if (iguales.length > 1) motivos.push("Hay " + iguales.length + " productos igual de cortos (" + enumerar(iguales.map(function (x) { return x.sku; })) + "); de ellos, es el que más vende por día.");
    } else {
      motivos.push("Es el mayor error de pronóstico: " + f.valorTxt + " %.");
    }
    if (f.prop) motivos.push(f.prop.corta);
    var resto = P.slice(1, 3).map(function (x) { return "«" + x.titulo + "»"; });
    return { p: ["Empezá por «" + f.titulo + "»."], lista: motivos,
      p2: resto.length ? "Después: " + enumerar(resto) + "." : "",
      aviso: f.sinNetear ? "esta alerta mira el estante, no lo que viene en camino. " + avisoCruce(f) : "",
      cards: [cardSugerencia(f)], pie: PIE,
      voz: "Te sugiero empezar por " + vozSku(f.titulo) + ": " + f.vozLinea + ". Ojo: la alerta mira el estante, no lo que viene en camino." };
  };
  r.sugerenciaDe = function (v) {
    var hermanas = N.pendientes.filter(function (x) { return x.sku === v.sku; });
    var p = [hermanas.length > 1
      ? "Para " + v.sku + " hay " + hermanas.length + " propuestas esperando firma: " + enumerar(hermanas.map(function (x) { return "«" + herramienta(x) + "» por " + x.tp.n.toLowerCase(); })) + "."
      : "Para " + v.sku + " hay una propuesta esperando firma: «" + herramienta(v) + "» (" + (v.reg ? v.reg.nivel : "sin nivel") + ")."];
    if (v.prop) p.push(v.prop.corta);
    p.push("Mirá la decisión y, si te cierra, firmala en el Cockpit.");
    return { p: p, aviso: v.sinNetear ? "esta alerta mira el estante. " + avisoCruce(v) : "",
      cards: [cardSugerencia(v)], pie: PIE,
      voz: "Para " + vozSku(v.sku) + " hay " + hermanas.length + (hermanas.length === 1 ? " propuesta" : " propuestas") + " esperando firma." };
  };
  r.evidencia = function (v) {
    v = v && v.id ? v : (mencionada(v || "") || N.porId[V.estado.sel] || N.alertas[0]);
    if (!v) return { p: ["No hay alertas abiertas para explicar."], voz: "No hay alertas abiertas." };
    V.seleccionar(v.id);
    var p = ["«" + v.tp.n + "» en " + v.sku + ". " + v.tp.mira, "Lo que midió: " + v.linea + "."];
    if (v.reg) p.push("La atendió «" + herramienta(v) + "» y quedó en " + v.reg.nivel + ": " + (N.ESTADOS[v.reg.estado] || { t: v.reg.estado }).t.toLowerCase() + ".");
    return { p: p, aviso: v.sinNetear ? "mira el estante, no la posición. " + avisoCruce(v) : "",
      cards: [accion("Ver la serie en el Centro", function () { V.ir("centro"); }), accion("Ver el texto del motor", function () { V.ir("registro"); })],
      voz: "La alerta de " + vozSku(v.sku) + ": " + v.vozLinea + "." };
  };
  r.cambios = function () {
    var c = N.cambios, lista = [], vistos = {};
    c.nuevas.forEach(function (n) {
      var antes = c.cerradas.filter(function (x) { return x.sku === n.sku; })[0];
      if (antes) {
        vistos[antes.sku + antes.tipo] = true;
        var peor = (GRAVE[n.tipo] == null ? 9 : GRAVE[n.tipo]) < (GRAVE[antes.tipo] == null ? 9 : GRAVE[antes.tipo]);
        lista.push(n.sku + (peor ? " empeoró" : " mejoró") + ": pasó de «" + antes.tp.n.toLowerCase() + "» a «" + n.tp.n.toLowerCase() + "».");
      } else lista.push("Nueva: " + n.tp.n + " · " + n.sku + ".");
    });
    c.cerradas.forEach(function (x) { if (!vistos[x.sku + x.tipo]) lista.push("Se cerró: " + x.tp.n + " · " + x.sku + "."); });
    return { p: ["Contra la semana " + (Number(nSemana) - 1) + ", en los monitores de stock: " + c.nuevas.length + " alertas nuevas, " + c.cerradas.length + " que se cerraron y " + c.siguen + " que siguen."],
      lista: lista, voz: "Contra la semana anterior: " + c.nuevas.length + " alertas nuevas, " + c.cerradas.length + " cerradas y " + c.siguen + " que siguen." };
  };
  r.niveles = function () {
    return { p: ["La autonomía tiene tres niveles. En esta corrida:"],
      lista: N.niveles.map(function (x) { return x.k + " · " + x.n + ": " + x.total + (x.espera ? " (esperan firma)" : "") + "."; }),
      p2: "Las " + N.totalRutas + " rutas de alerta del módulo de inventario están configuradas en " + enumerar(Object.keys(N.rutasPorNivel).sort()) + ".",
      voz: "En esta corrida todo quedó en T dos: " + N.niveles[1].total + " propuestas esperan firma. Nada se ejecutó solo y nada se escaló." };
  };
  r.nivel = function (x) {
    return { p: [x.que, "En esta corrida: " + x.total + (x.total === 1 ? " registro" : " registros") + (x.espera ? ", todos esperando firma." : ".")], voz: x.que };
  };
  r.monitor = function (tipo) {
    var tp = N.TIPOS[tipo], suyas = N.alertas.filter(function (v) { return v.tipo === tipo; });
    var ruta = C.rutas[tipo];
    var p = ["«" + tp.n + "»: " + tp.mira, "La regla: " + tp.regla + "."];
    if (ruta) p.push("Narvi la manda a «" + (N.HERR[ruta.herramienta] || ruta.herramienta) + "», en " + ruta.nivel + ".");
    p.push(suyas.length ? "En la semana " + nSemana + " tiene " + suyas.length + (suyas.length === 1 ? " alerta abierta." : " alertas abiertas. La más urgente:") : "En la semana " + nSemana + " no tiene alertas abiertas.");
    return { p: p, cards: suyas.slice(0, 1).map(cardAlerta), voz: tp.n + ". " + tp.mira };
  };
  r.procedencia = function () {
    var pr = C.procedencia, m = pr.mundo, m5 = N.m5;
    var p1 = "Hoy trae datos un solo módulo de Narvi, el de inventario y compra (Kern, commit " + pr.kern_commit + "), con una corrida real: " +
      (m5 ? "la demanda son ventas semanales de " + m.skus + " productos de M5 (ventas públicas de una cadena minorista de EE.UU., tienda " + m5.tienda + ", del " + m5.desde + " al " + m5.hasta + "); stock, " + m.proveedores + " proveedores y plazos son simulados, con semilla " + m.semilla + "."
        : "un mundo simulado de " + m.skus + " SKU, " + m.proveedores + " proveedores y " + m.semanas + " semanas, con semilla " + m.semilla + ".");
    var p2 = (m5 ? "Lo real: la demanda y la ejecución del motor, sus monitores y su ruteo. Lo simulado: stock, pedidos, proveedores y plazos. No es la operación de esa cadena ni de ninguna empresa."
      : "Lo simulado es el mundo; lo real es la ejecución del motor, los monitores y el ruteo. No es la operación de ninguna empresa.") +
      " Los otros " + (N.modulos.length - 1) + " módulos aparecen con lo que dice el catálogo.";
    return { p: [p1, p2],
      cards: [accion("Ver la procedencia", function () { V.ir("procedencia"); })],
      voz: "Hoy trae datos un solo módulo, el de inventario, con una corrida real" + (m5 ? " sobre ventas públicas de M5 y un mundo simulado." : " sobre un mundo simulado.") + " No es la operación de ninguna empresa." };
  };
  r.bitacora = function () {
    return { p: ["Esta corrida no tiene bitácora de firmas: es una simulación y nadie firmó.", "Por eso las " + N.pendientes.length + " propuestas siguen en «espera firma». Lo que sí hay es la serie de alertas por semana, en el Centro."],
      voz: "Esta corrida no tiene bitácora de firmas: es una simulación y nadie firmó." };
  };
  r.motivo = function (v, texto) {
    return { p: ["Anotado junto a «" + v.titulo + "»: “" + texto + "”.", "En el producto, el motivo queda en el registro que solo agrega. Acá vive mientras la página esté abierta."], voz: "Anotado." };
  };
  r.noSe = function () {
    return { p: ["Eso no está en la corrida.", "Probá con: qué alertas hay, qué espera mi firma, sugerime qué firmar primero, qué cambió esta semana o de dónde salen los números.",
      "O pedime que maneje la pantalla: «abrí Evidencia», «cruzá las alertas con lo que viene en camino», «buscá proveedor-1», «mostrá la capa de retraso», «poné el estilo grafito»."],
      voz: "Eso no está en la corrida." };
  };
  function accion(texto, fn) {
    var d = el("div", "ka");
    d.appendChild(kbtn(texto, fn));
    return d;
  }
  // Lo que dice el cruce de Narvi sobre los pedidos en camino de ese producto.
  function avisoCruce(v) {
    var x = N.cruce.filter(function (f) { return f.v.sku === v.sku; })[0];
    if (!x) return "El estado no trae los pedidos.";
    if (!x.pedidos.length) return "Y el cruce de Narvi dice que no tiene ningún pedido en camino.";
    return "El cruce de Narvi dice que tiene " + U.num(x.unidades, 0) + " u en camino, prometidas para " + x.proximo.prometido_en + ": " + x.lectura.replace(/\.$/, "") + ".";
  }

  function norm(s) {
    return String(s).toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g, "").replace(/[¿?¡!.,;:«»"“”()]/g, " ").replace(/\s+/g, " ").trim();
  }
  // Busca de qué alerta habla la persona: por código de SKU o, si no, por tipo de monitor.
  function mencionada(t) {
    var n = norm(t), i;
    var cod = n.match(/(?:sku[- ]?)?(\d{3,5})/);
    if (cod) {
      for (i = 0; i < N.alertas.length; i++) if (N.alertas[i].sku.indexOf(cod[1]) >= 0) return N.alertas[i];
    }
    var porTipo = [["stockout_projected", /quiebre|sin stock/], ["rop_breach", /reorden|\brop\b/], ["forecast_error_out_of_band", /pronostico|forecast|banda/], ["excess_growing", /exceso|sobrestock/]];
    for (i = 0; i < porTipo.length; i++) {
      if (!porTipo[i][1].test(n)) continue;
      for (var j = 0; j < N.alertas.length; j++) if (N.alertas[j].tipo === porTipo[i][0]) return N.alertas[j];
    }
    return null;
  }
  var INTENTS = [
    [/\b(sin voz|silencio|callate|no hables|apaga la voz)\b/, function () { ponerVoz(false); return { p: ["Voz apagada. Sigo por escrito."] }; }],
    [/\b(con voz|en voz alta|leeme|hablame|prende la voz|activa la voz)\b/, function () { ponerVoz(true, true); return { p: ["Voz encendida."], voz: "Voz encendida." }; }],
    [/(suger|sugier|recomend|recomiend|que firmo|firmar primero|firmo primero|que hago|por donde empiezo|priorid|conviene)/, r.sugerencia],
    [/(por que|porque|explica|evidencia|como se calcul|mostrame la|muestrame la|que midio)/, r.evidencia],
    [/(de donde sale|procedencia|de donde vienen|es real|simulad|que datos|commit)/, r.procedencia],
    [/(atencion|alerta|alarma|novedad|riesgo|que pasa|que paso)/, r.alertas],
    [/(firma|pendiente|bandeja|aprob|esperan)/, r.firmas],
    [/(cambio|ayer|esta semana|semana pasada|semana anterior|ultima visita|resumen|al dia)/, r.cambios],
    [/(bitacora|historial|rechaz|ajustad)/, r.bitacora],
    [/(autonom|\bt1\b|\bt2\b|\bt3\b|nivel|escal)/, r.niveles],
    [/(ayuda|que pod|que pued|que sab|como funcion|para que serv|quien sos|que sos|quien eres|que eres|que haces|que hace)/, r.ayuda],
    [/\b(hola|buenas|buen dia|buenos dias|buenas tardes|buenas noches)\b/, r.saludo]
  ];
  function responder(t) {
    // Primero, las órdenes sobre la pantalla (abrir, mover, buscar, cruzar, retraso, estilo).
    var hecho = window.ACCIONES.interpretar(t);
    if (hecho) return hecho;
    var n = norm(t);
    for (var i = 0; i < INTENTS.length; i++) if (INTENTS[i][0].test(n)) return INTENTS[i][1](t);
    // El guion no entendió: si hay cerebro, la pregunta va a Claude; si no, lo dice el guion.
    return window.VIVO.cerebro() ? { cerebro: true } : r.noSe();
  }

  // ---------- el cerebro: Claude contesta lo que el guion no entiende ----------
  var previo = [];  // las últimas líneas de la conversación, para que Claude entienda «¿y esa?»
  function recordar(pregunta, respuesta) {
    previo.push({ quien: "persona", texto: pregunta });
    var t = (respuesta.p || []).join(" ");
    if (t) previo.push({ quien: "gobernanza", texto: t });
    previo = previo.slice(-6);
  }
  function sinClaude(texto, viaVoz, motivo) {
    var nr = r.noSe();
    nr.quien = "guion";
    recordar(texto, nr);
    decir(nr, viaVoz);
    nota(motivo + " Contesté con el guion.");
    window.PLATAFORMA.anotar("info", "Claude no respondió");
  }
  function consultar(texto, viaVoz) {
    setEstado("thinking", null, "Consultando");
    window.VIVO.preguntarCerebro(texto, previo.slice()).then(function (res) {
      if (!res || (res.fuente !== "claude" && res.fuente !== "tope")) {
        sinClaude(texto, viaVoz, "Claude no respondió" + (res && res.error ? ": " + res.error + "." : "."));
        return;
      }
      var hecho = res.accion ? window.ACCIONES.ejecutar(res.accion) : null;
      var quien = res.fuente === "tope" ? "guion · tope diario de Claude" : res.bloqueada ? "Claude · frenado: una cifra no está en la corrida"
        : res.dentro_de_limites === false ? "Claude · fuera de límites" : "Claude · lector";
      var dicho = { p: [res.respuesta].concat(hecho ? [hecho] : []), quien: quien, voz: res.respuesta };
      recordar(texto, { p: [res.respuesta] });
      decir(dicho, viaVoz);
      window.PLATAFORMA.anotar(res.bloqueada ? "info" : "ok", res.bloqueada ? "Claude: respuesta frenada por una cifra fuera de la corrida"
        : "Claude respondió" + (hecho ? " y movió la pantalla" : ""));
    }).catch(function () { sinClaude(texto, viaVoz, "No pude consultar a Claude: el servidor no responde."); });
  }

  var espMotivo = null, tPensar = 0, tAlerta = 0;
  var ramaN = 0, ramaFoco = null, logBase = null, previoBase = null;
  var CHIPS_BASE = ["¿Qué necesita atención?", "Sugerime qué firmar", "Cruzá con lo que viene", "Mostrá la capa de retraso", "¿Qué podés hacer?"];
  function pintarChips(foco) {
    var qEl = $("#quick");
    if (!qEl) return;
    qEl.textContent = "";
    var lista = foco
      ? ["Explicame " + foco, "Sugerime qué hacer con " + foco, "Cruzá con lo que viene", "Mostrá la capa de retraso"]
      : CHIPS_BASE;
    lista.forEach(function (t) {
      var c = el("button", "qchip", t);
      c.type = "button";
      c.addEventListener("click", function () { preguntar(t); });
      qEl.appendChild(c);
    });
  }
  function actualizarBarraRama() {
    var est = $("#rama-estado"), foc = $("#rama-foco"), btnBase = $("#btn-volver-base");
    if (est) {
      est.textContent = ramaFoco != null || logBase ? "Rama aislada #" + ramaN : "Rama base";
      est.dataset.aislada = ramaFoco != null || logBase ? "1" : "0";
    }
    if (foc) foc.textContent = ramaFoco ? "Anclado a " + ramaFoco + " (no altera la base)"
      : "Anclado a la excepción activa";
    if (btnBase) btnBase.hidden = !logBase;
  }
  function nuevaRama(foco) {
    if (!logBase) {
      logBase = Array.prototype.slice.call(log.childNodes);
      previoBase = previo.slice();
    }
    ramaN += 1;
    ramaFoco = foco || "exploración";
    previo = [];
    espMotivo = null;
    log.textContent = "";
    nota("Rama aislada #" + ramaN + " (" + ramaFoco + "): las pruebas acá no alteran la decisión base.");
    pintarChips(foco && /^SKU-/.test(foco) ? foco : null);
    actualizarBarraRama();
    return ramaN;
  }
  function volverBase() {
    if (!logBase) return false;
    log.textContent = "";
    logBase.forEach(function (n) { log.appendChild(n); });
    previo = (previoBase || []).slice();
    logBase = null;
    previoBase = null;
    ramaFoco = null;
    espMotivo = null;
    pintarChips(null);
    actualizarBarraRama();
    if (window.MESA && window.MESA.sincronizarFocoApoyo) window.MESA.sincronizarFocoApoyo();
    bajar();
    return true;
  }
  function preguntar(texto, directa, viaVoz) {
    texto = String(texto || "").trim();
    if (!texto) return;
    if (window.MESA && !window.MESA.estaApoyoAbierto()) window.MESA.abrirApoyo(true);
    cortarVoz();
    if (oyendo && rec) { try { rec.abort(); } catch (e) { /* ya cerrado */ } }
    clearTimeout(tAlerta);
    yo(texto);
    var fn = directa || function () { return responder(texto); };
    if (espMotivo && !directa) {
      var v = espMotivo;
      fn = function () { return r.motivo(v, texto); };
    }
    espMotivo = null;
    // la píldora dice lo que está por hacer: Abriendo, Buscando, Cruzando…
    setEstado("thinking", null, directa ? null : window.ACCIONES.clase(texto));
    clearTimeout(tPensar);
    tPensar = setTimeout(function () {
      var res = fn();
      if (res && res.cerebro) { consultar(texto, viaVoz); return; }
      if (window.VIVO.cerebro() && res && !res.quien) res.quien = "guion";
      if (res) recordar(texto, res);
      decir(res, viaVoz);
    }, U.REDUCE.matches ? 250 : 620 + Math.random() * 380);
    if (U.ANGOSTO.matches) $("#chat").scrollIntoView({ behavior: U.REDUCE.matches ? "auto" : "smooth", block: "nearest" });
  }

  // ---------- estado visible: orbe + píldora ----------
  var COOL = ["#0b5f8a", "#139fb8", "#2f7cf2", "#5a4cf0", "#3b1fa8"];
  var WARM = ["#b8401a", "#d9792a", "#e0a640", "#d2507a", "#8a1f6e"];
  var HOT = ["#7f1d1d", "#c2410c", "#e0a640", "#dc2626", "#7f1d1d"];
  var CALM = ["#1e3a8a", "#3b5bdb", "#6d5ef0", "#8b6cf2", "#3b2a9e"];
  var VIS = {
    idle: { pill: { label: "Gobernanza", dots: false, active: false, shimmer: false, speed: 1 }, orb: "idle", hint: "Tocá la píldora para hablar · o escribí abajo", aria: "Gobernanza, en reposo. Tocá para hablar." },
    listening: { pill: { label: "Escuchando", dots: true, active: true, shimmer: true, speed: 1.6, colors: COOL }, orb: "listening", hint: "Te escucho · tocá de nuevo para cortar", aria: "Gobernanza está escuchando. Tocá para cortar." },
    thinking: { pill: { label: "Pensando", dots: true, active: true, shimmer: true, speed: 1, colors: window.PILL_DEFAULT_COLORS }, orb: "thinking", hint: "Mirando la corrida", aria: "Gobernanza está pensando." },
    speaking: { pill: { label: "Hablando", dots: true, active: true, shimmer: false, speed: 0.7, colors: CALM }, orb: "speaking", hint: "Tocá la píldora para interrumpir", aria: "Gobernanza está hablando. Tocá para interrumpir." },
    alert: { pill: { label: "Alerta", dots: false, active: true, shimmer: true, speed: 1.2, colors: WARM }, orb: "idle", hint: "Alertas nuevas · mirá el chat", aria: "Gobernanza avisa una alerta. Tocá para hablar." }
  };
  var estado = "idle", pillEl = $("#pill"), pill = null, orb = null;
  // sevAlerta: cuando el aviso es una alerta, la píldora y la esfera toman el color de su gravedad.
  // La esfera saca sus colores de los tokens del estilo (estilos.css), así que no hay que reteñirla al cambiarlo.
  function setEstado(k, sevAlerta, rotulo) {
    estado = k;
    var v = VIS[k], cfg = {}, x;
    for (x in v.pill) cfg[x] = v.pill[x];
    if (sevAlerta) {
      cfg.colors = sevAlerta === "high" ? HOT : WARM;
      if (k === "speaking") cfg.label = "Alerta";
    }
    if (rotulo) { cfg.label = rotulo; cfg.colors = COOL; cfg.speed = 1.6; }
    pill.set(cfg);
    orb.set({ state: v.orb, sev: sevAlerta || null });
    pillEl.dataset.estado = sevAlerta ? "alert" : k;
    pillEl.setAttribute("aria-label", v.aria);
    pillEl.setAttribute("aria-pressed", String(k === "listening"));
    $("#mic").setAttribute("aria-pressed", String(k === "listening"));
    $("#hint").textContent = v.hint;
    pillEl.title = v.hint;  // la ayuda ya no ocupa una fila: va al pasar el puntero
  }

  // ---------- voz: leer en voz alta ----------
  var synth = window.speechSynthesis || null, vozOn = false, voz = null, vozRemota = false;
  var avisoRemota = false, avisoSinVoz = false, uActual = null, tHabla0 = 0, tBorde = 0, tVoz = 0;
  function elegirVoz() {
    if (!synth) return;
    var es = synth.getVoices().filter(function (v) { return /^es([-_]|$)/i.test(v.lang); });
    function pref(v) { return /es[-_](CL|419|MX|US|AR)/i.test(v.lang) ? 0 : 1; }
    var loc = es.filter(function (v) { return v.localService; }).sort(function (a, b) { return pref(a) - pref(b); });
    var rem = es.filter(function (v) { return !v.localService; }).sort(function (a, b) { return pref(a) - pref(b); });
    voz = loc[0] || rem[0] || null;
    vozRemota = !loc[0] && !!rem[0];
  }
  if (synth) {
    elegirVoz();
    if (synth.addEventListener) synth.addEventListener("voiceschanged", elegirVoz);
  }
  function cortarVoz() {
    uActual = null;
    if (synth && (synth.speaking || synth.pending)) synth.cancel();
  }
  function reposoTrasAlerta() {
    clearTimeout(tAlerta);
    tAlerta = setTimeout(function () { if (estado === "alert") setEstado("idle"); }, 9000);
  }
  function hablar(texto, sevAlerta) {
    function alTerminar() {
      if (sevAlerta) { setEstado("alert", sevAlerta); reposoTrasAlerta(); }
      else setEstado("idle");
    }
    if (!synth) { alTerminar(); return; }
    if (!voz) elegirVoz();
    if (!voz) {
      if (!avisoSinVoz) { avisoSinVoz = true; nota("Este equipo no tiene una voz en español instalada: sigo por escrito."); }
      alTerminar();
      return;
    }
    if (vozRemota && !avisoRemota) { avisoRemota = true; nota("La voz en español de este navegador pasa por un servicio externo. Para el producto hay que elegir una voz que corra en el equipo."); }
    synth.cancel();
    var u = new SpeechSynthesisUtterance(texto);
    u.voice = voz;
    u.lang = voz.lang;
    u.rate = 1.03;
    u.onstart = function () { tHabla0 = performance.now(); };
    u.onboundary = function () { tBorde = performance.now(); };
    u.onend = u.onerror = function () { if (uActual === u) { uActual = null; if (estado === "speaking") alTerminar(); } };
    uActual = u;
    tHabla0 = performance.now();
    setEstado("speaking", sevAlerta);
    synth.speak(u);
    // Si el navegador bloquea el audio y nunca arranca, no quedar "hablando".
    clearTimeout(tVoz);
    tVoz = setTimeout(function () {
      if (uActual === u && estado === "speaking" && !synth.speaking && !synth.pending) { uActual = null; alTerminar(); }
    }, 2500);
  }
  function ponerVoz(v, callado) {
    if (v && !synth) { nota("Este navegador no puede leer en voz alta."); v = false; }
    vozOn = !!v;
    var b = $("#btn-voz");
    b.setAttribute("aria-pressed", String(vozOn));
    b.textContent = vozOn ? "Voz: sí" : "Voz: no";
    if (!vozOn) { cortarVoz(); if (estado === "speaking") setEstado("idle"); }
    else if (!callado) hablar("Voz encendida.");
  }

  // ---------- voz: dictado ----------
  var SR = window.SpeechRecognition || window.webkitSpeechRecognition || null;
  var rec = null, oyendo = false, consintio = false, micNivel = null, micFlujo = null;
  var ERR_MIC = {
    "not-allowed": "Sin permiso de micrófono. Dalo en el navegador o escribí la pregunta.",
    "service-not-allowed": "El navegador no deja usar el dictado en esta página. Escribí la pregunta.",
    "network": "El reconocedor del navegador no respondió: necesita conexión. Escribí la pregunta.",
    "audio-capture": "No encuentro un micrófono en este equipo.",
    "language-not-supported": "El reconocedor de este navegador no acepta español."
  };
  function abrirNivel() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) return;
    navigator.mediaDevices.getUserMedia({ audio: true }).then(function (flujo) {
      if (!oyendo) { flujo.getTracks().forEach(function (t) { t.stop(); }); return; }
      micFlujo = flujo;
      try { micNivel = window.createAudioLevel(flujo); } catch (e) { micNivel = null; }
    }).catch(function () { micNivel = null; });
  }
  function cerrarNivel() {
    if (micNivel) { micNivel.stop(); micNivel = null; }
    if (micFlujo) { micFlujo.getTracks().forEach(function (t) { t.stop(); }); micFlujo = null; }
  }
  // Nivel de voz para el orbe: micrófono real al escuchar; envolvente al hablar.
  function nivel() {
    var ahora = performance.now(), t;
    if (estado === "listening") {
      if (micNivel) return micNivel.get();
      t = ahora / 1000;
      return 0.12 + 0.14 * (0.5 + 0.5 * Math.sin(t * 5.1));
    }
    if (estado === "speaking") {
      t = (ahora - tHabla0) / 1000;
      var frase = (Math.sin(t * 0.7) + 1) / 2;
      var silaba = Math.max(0, Math.sin(t * 6.2)) * 0.7 + Math.max(0, Math.sin(t * 9.1 + 1)) * 0.3;
      var pulso = Math.exp(-(ahora - tBorde) / 160) * 0.85;
      return Math.min(1, Math.max((0.35 + 0.65 * frase) * silaba, pulso));
    }
    return 0;
  }
  function escuchar() {
    cortarVoz();
    var dicho = "", err = "";
    rec = new SR();
    rec.lang = "es-CL";
    rec.interimResults = true;
    rec.continuous = false;
    rec.maxAlternatives = 1;
    rec.onstart = function () { oyendo = true; setEstado("listening"); abrirNivel(); };
    rec.onresult = function (e) {
      var prov = "";
      for (var i = e.resultIndex; i < e.results.length; i++) {
        if (e.results[i].isFinal) dicho += e.results[i][0].transcript;
        else prov += e.results[i][0].transcript;
      }
      entrada.value = (dicho + prov).trim();
    };
    rec.onerror = function (e) { err = e.error || "error"; };
    rec.onend = function () {
      oyendo = false;
      cerrarNivel();
      var t = (dicho || entrada.value || "").trim();
      if (err === "aborted") return;
      if (t && !err) { entrada.value = ""; preguntar(t, null, true); return; }
      if (estado === "listening") setEstado("idle");
      if (err && err !== "no-speech") nota(ERR_MIC[err] || "El dictado no funcionó (" + err + "). Escribí la pregunta.");
    };
    try { rec.start(); } catch (e) { nota("No pude abrir el dictado. Escribí la pregunta."); setEstado("idle"); }
  }
  function microfono() {
    if (estado === "speaking") { cortarVoz(); setEstado("idle"); return; }
    if (oyendo) { try { rec.stop(); } catch (e) { /* ya cerrado */ } return; }
    if (!SR) { nota("Este navegador no trae dictado. Escribí la pregunta, o abrí la página en Chrome o Edge."); entrada.focus(); return; }
    if (consintio) { escuchar(); return; }
    var b = burbuja("gov");
    b.appendChild(el("p", null, "Antes de abrir el micrófono: el dictado del navegador manda el audio a su servicio de voz (en Chrome, el de Google)."));
    b.appendChild(el("p", null, "Sirve para probar. Para el producto hay que elegir un reconocedor que corra en el equipo."));
    var ka = el("div", "ka");
    ka.appendChild(kbtn("Usar el micrófono", function () { consintio = true; escuchar(); }, true));
    ka.appendChild(kbtn("Seguir escribiendo", function () { entrada.focus(); }));
    b.appendChild(ka);
    bajar();
  }

  // ---------- avisar: las alertas que entraron en la última semana ----------
  function anunciar() {
    var nuevas = N.cambios.nuevas.filter(function (x) { return x.alerta; }).map(function (x) { return x.alerta; });
    if (!nuevas.length) { decir({ p: ["En la semana " + nSemana + " no entraron alertas nuevas en los monitores de stock."] }); return; }
    var peor = nuevas.some(function (v) { return v.sev === "high"; }) ? "high" : "medium";
    nota("Aviso de la semana " + nSemana + " · alertas reales de la corrida");
    var b = burbuja("gov");
    b.appendChild(el("p", null, nuevas.length === 1 ? "Entró una alerta nueva esta semana." : "Entraron " + nuevas.length + " alertas nuevas esta semana."));
    nuevas.forEach(function (v) { b.appendChild(cardAlerta(v)); });
    bajar();
    $("#avisos-n").hidden = true;
    var vozTxt = (nuevas.length === 1 ? "Entró una alerta nueva. " : "Entraron " + nuevas.length + " alertas nuevas. ") +
      nuevas.map(function (v) { return vozSku(v.titulo) + ": " + v.vozLinea; }).join(". ") + ". ¿Querés una sugerencia?";
    if (vozOn) hablar(vozTxt, peor);
    else { setEstado("alert", peor); reposoTrasAlerta(); }
  }

  function iniciar() {
    pill = window.createThinkingPill(pillEl, VIS.idle.pill);
    orb = window.createEsfera($("#orb"), { state: "idle", level: nivel });
    setEstado("idle");
    pintarChips(null);
    actualizarBarraRama();
    $("#composer").addEventListener("submit", function (e) {
      e.preventDefault();
      var t = entrada.value;
      entrada.value = "";
      preguntar(t);
    });
    pillEl.addEventListener("click", microfono);
    $("#mic").addEventListener("click", microfono);
    $("#btn-voz").addEventListener("click", function () { ponerVoz(!vozOn); });
    if (window.VIVO.cerebro()) {  // el pie dice la verdad: con el servidor y la llave, también responde Claude
      var pie = $(".fine");
      pie.textContent = "Guion primero; si no entiende, Claude lee la corrida · no calcula ni firma";
      pie.title = "Responde primero con un guion de órdenes. Si no entiende, le pregunta a Claude, que lee esta corrida y contesta como lector. No calcula, no firma y no escribe en el ERP.";
    }
    decir(r.saludo());
  }

  function ocupado() { return oyendo || estado === "thinking" || estado === "speaking" || estado === "listening"; }

  return { iniciar: iniciar, preguntar: preguntar, decir: decir, nota: nota, anunciar: anunciar, ocupado: ocupado,
    nuevaRama: nuevaRama, volverBase: volverBase, r: r };
})();
