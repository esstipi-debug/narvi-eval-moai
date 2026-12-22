/* Lo que Gobernanza puede hacer en la pantalla cuando se lo piden, por escrito o por voz:
   cambiar y mover pestañas, abrir y cerrar ventanas, buscar, cruzar fuentes, prender la capa
   de retraso, mostrar las escenas del Ensayo y cambiar el estilo. Cada acción queda anotada en
   la consola de la Plataforma. Es un guion de órdenes, no un modelo: entiende estas formas y nada más. */
window.ACCIONES = (function () {
  "use strict";
  var U = window.NU, N = window.NARVI, V = window.VISTAS, W = window.VENTANAS, P = window.PLATAFORMA;

  function norm(s) {
    return String(s).toLowerCase().normalize("NFD").replace(/[̀-ͯ]/g, "").replace(/[¿?¡!.,;:«»"“”()]/g, " ").replace(/\s+/g, " ").trim();
  }
  var PESTANAS = { plataforma: "plataforma", modulos: "plataforma", centro: "centro", decisiones: "centro", ensayo: "ensayo", escenas: "ensayo",
    evidencia: "evidencia", series: "evidencia", registro: "registro", procedencia: "procedencia" };
  var ESTILOS = { noche: "noche", azul: "noche", oscuro: "noche", grafito: "grafito", gris: "grafito", negro: "grafito", bosque: "bosque", verde: "bosque" };
  var VERBO_ABRIR = /\b(abri|abre|abrir|abrime|anda|ir|ve|vamos|mostra|mostrame|muestra|muestrame|cambia|cambiar|pasa|pasar|lleva|llevame|pone|pon|ver)\w*/;
  var VERBO_CERRAR = /\b(cerra|cierra|cerrar|saca|quita|oculta|apaga)\w*/;

  function nombrePestana(k) { return V.nombre(k); }
  function moduloDe(n) {
    var alias = [["kern", "Kern"], ["inventario", "Kern"], ["mellon", "Mellon"], ["cockpit", "Cockpit"], ["nucleo", "Núcleo común"], ["narya", "Narya"], ["andon", "Narya"],
      ["cae", "CaE"], ["cumplimiento", "CaE"], ["iso", "CaE"], ["costura", "Costura de compras"], ["compras", "Costura de compras"], ["sting", "Sting"], ["friccion", "Sting"],
      ["fds", "FDS 2.0"], ["despliegue", "FDS 2.0"]];
    for (var i = 0; i < alias.length; i++) {
      if (new RegExp("\\b" + alias[i][0] + "\\b").test(n)) {
        for (var j = 0; j < N.modulos.length; j++) if (N.modulos[j].nombre === alias[i][1]) return N.modulos[j];
      }
    }
    return null;
  }
  function primera(n, mapa) {
    var hallada = null, pos = 1e9;
    Object.keys(mapa).forEach(function (k) {
      var m = n.search(new RegExp("\\b" + k + "\\b"));
      if (m >= 0 && m < pos) { pos = m; hallada = mapa[k]; }
    });
    return hallada;
  }

  /** Qué escena del Ensayo piden: «promo», «compra» o «atraso». Se mira antes que «compras», que abre la
      Costura de compras, y que «atraso», que prende la capa de retraso o muestra el cumplimiento. Fuera
      del Ensayo, «atraso» sigue como siempre salvo en la pregunta «¿y si el proveedor se atrasa?». */
  function escenaDe(n) {
    if (!window.ENSAYO || !window.ENSAYO.hay()) return null;
    if (/\b(promo|promos|promocion|promociones|campana|marketing)\b/.test(n)) return "promo";
    if (/(quiere comprar|comprar de mas|compra de mas|compra grande|escena de (la )?compra|compra del ensayo)/.test(n)) return "compra";
    if (/\bsi (el |los )?proveedor(es)? se atras|se atrasa el proveedor/.test(n)) return "atraso";
    if (V.estado.vista === "ensayo" && !/\bcapa\b/.test(n) && (/(atraso|\btarde\b)/.test(n) || (/retraso/.test(n) && /proveedor/.test(n)))) return "atraso";
    return null;
  }

  /** «Corré Kern de nuevo», «actualizá la corrida»: pedirle a Kern una corrida nueva. */
  function ordenCorrer(n) {
    return /\b(corre|correr|corri|recalcula|actualiza|refresca|rehace)\w*/.test(n) && /\b(kern|corrida|motor|datos)\b/.test(n);
  }

  /** Qué clase de orden es, para que la píldora diga lo que está haciendo. */
  function clase(texto) {
    var n = norm(texto);
    if (ordenCorrer(n)) return "Corriendo";
    if (escenaDe(n)) return "Abriendo";
    if (/\b(busca|buscar|buscame|encontra|encuentra)\w*\b/.test(n)) return "Buscando";
    if (/\b(cruza|cruzar|cruzame|cruce)\b|en camino|en transito/.test(n)) return "Cruzando";
    if (/\bmov\w+|\bmuev\w+/.test(n) && primera(n, PESTANAS)) return "Moviendo";
    if (/(estilo|tema|vidrio|modo)\b/.test(n) && primera(n, ESTILOS)) return "Cambiando";
    if (VERBO_ABRIR.test(n) && (primera(n, PESTANAS) || moduloDe(n) || /\bficha\b|\bventana\b|retraso|atraso/.test(n))) return "Abriendo";
    if (VERBO_CERRAR.test(n) && /ventana|retraso|atraso|capa/.test(n)) return "Cerrando";
    return null;
  }

  /** Ejecuta la orden si la reconoce. Devuelve la respuesta de Gobernanza, o null si no era una orden. */
  function interpretar(texto) {
    var n = norm(texto), m, k;

    // correr Kern de nuevo (solo con el servidor de la plataforma; con doble clic lo explica)
    if (ordenCorrer(n)) return window.VIVO.orden();

    // el Ensayo: lo que contestó el motor a marketing y a compras, y la palanca del atraso del proveedor
    if ((k = escenaDe(n))) {
      if (k === "atraso") {
        var on = window.ENSAYO.atraso(!VERBO_CERRAR.test(n));
        if (V.estado.vista !== "ensayo") V.ir("ensayo");
        V.pulsar("ensayo");
        P.anotar("ok", "atraso del proveedor: " + (on ? "prendido" : "apagado"));
        return window.ENSAYO.resumenAtraso();
      }
      window.ENSAYO.foco(k);
      V.pulsar("ensayo");
      P.anotar("ok", "ensayo: " + (k === "promo" ? "marketing pide una promo" : "compras quiere comprar de más"));
      return window.ENSAYO.explicar(k);
    }

    // estilo de vidrio
    if (/(estilo|tema|vidrio|modo|color)\b/.test(n) && (k = primera(n, ESTILOS))) {
      window.ESTILO.poner(k);
      P.anotar("ok", "estilo: " + window.ESTILO.nombre(k));
      return { p: ["Listo: estilo «" + window.ESTILO.nombre(k) + "»."], voz: "Listo, estilo " + window.ESTILO.nombre(k) + "." };
    }

    // cómo cumplen los proveedores (lo ya entregado) y qué tienen vencido hoy
    if (/proveedor/.test(n) && /(retraso|atraso|cumpl|a tiempo|tarde|vencid)/.test(n)) {
      var lineas = N.proveedores.map(function (pv) {
        var venc = N.enCamino.filter(function (x) { return x.proveedor === pv.nombre && x.vencido_semanas; }).length;
        return pv.nombre + ": " + pv.a_tiempo + " de " + pv.entregas + " entregas a tiempo" + (pv.entregas ? " (" + U.num(pv.a_tiempo / pv.entregas * 100, 0) + " %)" : "") +
          ", atraso medio " + (pv.atraso_medio_semanas == null ? "sin medir" : U.num(pv.atraso_medio_semanas, 1) + " sem.") + "; hoy tiene " + venc + (venc === 1 ? " pedido vencido." : " pedidos vencidos.");
      });
      P.anotar("ok", "proveedores: cumplimiento de lo entregado");
      return { p: ["Cómo cumplieron los proveedores en la corrida, contra su lead time prometido:"], lista: lineas,
        cards: [accion("Ver el cruce con las alertas", function () { W.cruce(); })],
        pie: "Entregas del mundo simulado. Solo cuenta lo que ya llegó; de lo que está en camino se sabe la fecha prometida.",
        voz: lineas.join(" ") };
    }

    // capa de retraso
    if (/(retraso|atraso|desactualiz|frescura|que tan viej)/.test(n)) {
      var apagar = VERBO_CERRAR.test(n);
      V.retraso(!apagar);
      P.anotar("ok", "capa de retraso: " + (apagar ? "apagada" : "prendida"));
      if (apagar) return { p: ["Apagué la capa de retraso."], voz: "Apagué la capa de retraso." };
      var r = N.retraso, viejas = r.fuentes.filter(function (f) { return f.retraso; });
      var tarde = N.enCamino.filter(function (x) { return x.vencido_semanas; });
      var entregas = tarde.length
        ? tarde.length + (tarde.length === 1 ? " pedido en camino pasó" : " pedidos en camino pasaron") + " su fecha prometida: " +
          tarde.map(function (x) { return x.sku + " (" + x.vencido_semanas + " sem.)"; }).join(", ") + "."
        : "Ningún pedido en camino pasó su fecha prometida.";
      return { p: ["Prendí la capa de retraso: cada tarjeta dice qué tan viejo es su dato.",
        (viejas.length ? viejas.map(function (f) { return f.nombre.toLowerCase(); }).join(" y ") + " tienen " + r.maximo + " semanas: se rehacen solo al replanificar. " : "Todo lo medido está al día. ") +
        (r.sinDato.length ? "Sin dato: " + r.sinDato.map(function (f) { return f.nombre.toLowerCase(); }).join(" y ") + "." : ""),
        entregas],
        cards: [accion("Ver datos y entregas", function () { W.retraso(); })],
        voz: "Prendí la capa de retraso. La fuente más vieja tiene " + r.maximo + " semanas, " + r.sinDato.length + " fuentes no tienen dato y " +
          (tarde.length === 1 ? "un pedido pasó" : tarde.length + " pedidos pasaron") + " su fecha prometida." };
    }

    // cerrar ventanas
    if (VERBO_CERRAR.test(n) && /ventana/.test(n)) {
      var cuantas = W.cerrarTodas();
      P.anotar("ok", "ventanas cerradas: " + cuantas);
      return { p: [cuantas ? "Cerré " + cuantas + (cuantas === 1 ? " ventana." : " ventanas.") : "No había ventanas abiertas."], voz: cuantas ? "Cerré las ventanas." : "No había ventanas abiertas." };
    }

    // mover una pestaña
    if (/\bmov\w+|\bmuev\w+/.test(n) && (k = primera(n, PESTANAS))) {
      var donde = /(principio|primer|izquierda|adelante)/.test(n) ? "inicio" : /(final|ultim|derecha|atras)/.test(n) ? "fin" : null;
      if (donde) {
        V.mover(k, donde);
        P.anotar("ok", "pestaña " + nombrePestana(k) + " → " + (donde === "inicio" ? "primera" : "última"));
        return { p: ["Moví la pestaña «" + nombrePestana(k) + "» al " + (donde === "inicio" ? "principio" : "final") + "."], voz: "Moví la pestaña " + nombrePestana(k) + "." };
      }
    }

    // buscar
    if ((m = n.match(/\b(?:busca|buscar|buscame|encontra|encuentra)\w*\s+(.+)$/))) {
      var q = m[1].replace(/^(el|la|los|las|un|una|todo sobre|sobre|por)\s+/, "").trim();
      var res = W.buscar(q);
      P.anotar("cmd", "buscar «" + q + "»");
      P.anotar("ok", res.total + " resultados: " + res.alertas + " alertas, " + res.pedidos + " pedidos, " + res.modulos + " módulos");
      return { p: [res.total ? "Abrí una ventana con " + res.total + (res.total === 1 ? " resultado" : " resultados") + " para «" + q + "»: " + res.alertas + " en alertas, " + res.pedidos + " en pedidos en camino y " + res.modulos + " en módulos."
        : "Busqué «" + q + "» en alertas, pedidos en camino y módulos: no hay nada."], voz: res.total ? "Encontré " + res.total + " resultados." : "No encontré nada." };
    }

    // cruzar fuentes
    if (/\b(cruza|cruzar|cruzame|cruce)\b|en camino|en transito|ya (estan|esta|tienen|tiene) pedid/.test(n)) {
      W.cruce();
      var c = N.resumenCruce;
      P.anotar("cmd", "cruzar alertas de stock × pedidos en camino");
      P.anotar("ok", c.conPedido + " de " + c.total + " con pedido · " + c.vencidos + " vencidos · " + c.sinPedido + " sin pedido");
      return { p: ["Crucé las alertas de stock con los pedidos en camino y abrí la tabla.",
        c.conPedido + " de " + c.total + " ya tienen pedido. " + c.vencidos + (c.vencidos === 1 ? " está vencido" : " están vencidos") + ", " + c.tarde + (c.tarde === 1 ? " llega" : " llegan") + " después del quiebre y " + c.sinPedido + (c.sinPedido === 1 ? " no tiene" : " no tienen") + " pedido."],
        pie: "Cruce de Narvi, no del motor. Los pedidos salen del simulador; en la operación los trae el módulo de compras.",
        voz: c.conPedido + " de " + c.total + " alertas de stock ya tienen pedido en camino. " + c.vencidos + " pedidos están vencidos y " + c.sinPedido + " producto no tiene pedido." };
    }

    // abrir: ficha de producto, módulo o pestaña
    if (VERBO_ABRIR.test(n) || /\bficha\b|todo sobre/.test(n)) {
      if ((m = n.match(/(?:sku[- ]?)?(\d{3,5})\b/)) && /ficha|ventana|abri|abre|todo sobre/.test(n)) {
        var cod = null;
        Object.keys(N.skuInfo).forEach(function (s) { if (s.indexOf(m[1]) >= 0) cod = s; });
        if (cod && W.sku(cod)) {
          P.anotar("ok", "ventana: ficha de " + cod);
          return { p: ["Abrí la ficha de " + cod + ": alertas, serie, pedidos en camino y proveedor en una sola ventana."], voz: "Abrí la ficha de " + cod.replace("SKU-", "SKU ") + "." };
        }
      }
      var mod = moduloDe(n);
      if (mod && /modulo|ficha|ventana|abri|abre/.test(n)) {
        V.irAModulo(mod.nombre);
        W.modulo(mod);
        P.anotar("ok", "Procedencia y ventana: módulo " + mod.nombre);
        return { p: ["Te llevé a Procedencia, a la fila de «" + mod.nombre + "», y abrí su ficha" + (mod.funcion ? " (" + mod.funcion.toLowerCase() + ")" : "") + ". " + (mod.conectado ? "Es el que hoy trae datos a la plataforma." : "Todavía no manda datos a la plataforma.")],
          voz: "Te llevé al módulo " + mod.nombre + "." };
      }
      if ((k = primera(n, PESTANAS))) {
        V.ir(k);
        V.pulsar(k);
        P.anotar("ok", "pestaña: " + nombrePestana(k));
        return { p: ["Abrí la pestaña «" + nombrePestana(k) + "»."], voz: "Abrí " + nombrePestana(k) + "." };
      }
    }
    return null;
  }

  /** Ejecuta la acción que propuso Claude, ya revisada en el servidor contra la lista cerrada (cerebro.py).
      Usa las mismas funciones que el guion y devuelve una frase para el chat, o null si no hizo nada. */
  function ejecutar(a) {
    var arg = (a && a.argumento) || "", v, res;
    switch (a && a.tipo) {
      case "pestana":
        if (!nombrePestana(arg)) return null;
        V.ir(arg); V.pulsar(arg); P.anotar("ok", "pestaña: " + nombrePestana(arg));
        return "Abrí «" + nombrePestana(arg) + "».";
      case "decision":
        v = N.pendientes.filter(function (x) { return x.sku === arg; })[0] || N.alertas.filter(function (x) { return x.sku === arg; })[0];
        if (!v) return null;
        W.decision(v); P.anotar("ok", "ventana: decisión de " + arg);
        return "Abrí la decisión de " + arg + ".";
      case "ficha":
        if (!W.sku(arg)) return null;
        P.anotar("ok", "ventana: ficha de " + arg);
        return "Abrí la ficha de " + arg + ".";
      case "modulo":
        v = N.modulos.filter(function (m) { return m.nombre === arg; })[0];
        if (!v) return null;
        V.irAModulo(v.nombre); W.modulo(v); P.anotar("ok", "Procedencia y ventana: módulo " + arg);
        return "Te llevé a Procedencia y abrí el módulo «" + arg + "».";
      case "cruce":
        W.cruce(); P.anotar("cmd", "cruzar alertas de stock × pedidos en camino");
        return "Abrí el cruce de las alertas con lo que viene en camino.";
      case "retraso":
        V.retraso(arg !== "apagar"); P.anotar("ok", "capa de retraso: " + (arg === "apagar" ? "apagada" : "prendida"));
        return arg === "apagar" ? "Apagué la capa de retraso." : "Prendí la capa de retraso.";
      case "buscar":
        res = W.buscar(arg); P.anotar("cmd", "buscar «" + arg + "»");
        return "Busqué «" + arg + "» y abrí los resultados.";
      case "estilo":
        window.ESTILO.poner(arg); P.anotar("ok", "estilo: " + window.ESTILO.nombre(arg));
        return "Puse el estilo «" + window.ESTILO.nombre(arg) + "».";
      case "correr_kern":
        res = window.VIVO.orden();
        return res && res.p ? res.p[0] : null;
      case "cerrar_ventanas":
        res = W.cerrarTodas(); P.anotar("ok", "ventanas cerradas: " + res);
        return res ? "Cerré las ventanas." : null;
      case "escena":
        if (!window.ENSAYO || !window.ENSAYO.hay()) return null;
        if (arg === "atraso" || arg === "sin_atraso") {
          window.ENSAYO.atraso(arg === "atraso");
          if (V.estado.vista !== "ensayo") V.ir("ensayo");
          P.anotar("ok", "atraso del proveedor: " + (arg === "atraso" ? "prendido" : "apagado"));
          return arg === "atraso" ? "Prendí el atraso del proveedor en el Ensayo." : "Apagué el atraso del proveedor en el Ensayo.";
        }
        if (arg !== "promo" && arg !== "compra") return null;
        window.ENSAYO.foco(arg); P.anotar("ok", "ensayo: " + arg);
        return arg === "promo" ? "Abrí la escena de la promo en el Ensayo." : "Abrí la escena de la compra en el Ensayo.";
    }
    return null;
  }
  function accion(texto, fn) {
    var d = U.el("div", "ka"), b = U.el("button", "gd-btn gd-btn--s", texto);
    b.type = "button";
    b.addEventListener("click", fn);
    d.appendChild(b);
    return d;
  }

  return { interpretar: interpretar, clase: clase, ejecutar: ejecutar };
})();
