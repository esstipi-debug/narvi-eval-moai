/* La conexión: cuando la página la sirve servir.py, le puede pedir a Kern una corrida nueva.
   Con doble clic la página es una foto: no hay servidor y este archivo no llama a nadie.
   Las únicas llamadas van a la misma dirección que sirvió la página, bajo /api/.
   Estados: quieto, corriendo (con los segundos), lista (hay una corrida nueva), error y sin servidor. */
window.VIVO = (function () {
  "use strict";
  var U = window.NU, N = window.NARVI, P = window.PLATAFORMA;
  var $ = U.$, el = U.el;
  var VIVO = N.vivo, sello = $("#sello-t"), btn = $("#btn-vivo"), punto = $("#vivo-n");
  var estado = { corriendo: false, desde: null, error: null, lista: false, caida: false };
  var segundosPrevios = N.C.procedencia.segundos || 20, reloj = null;

  function cap(s) { return s.charAt(0).toUpperCase() + s.slice(1); }
  function pintar() {
    var base = cap(N.etiqueta) + " · " + N.mundo.corto;
    sello.textContent = base;
    if (!VIVO) return;
    btn.hidden = false;
    btn.disabled = estado.corriendo;
    btn.dataset.estado = estado.corriendo ? "corriendo" : estado.lista ? "lista" : estado.caida ? "caida" : estado.error ? "error" : "quieto";
    punto.hidden = !estado.lista;
    var titulo = "Correr Kern de nuevo";
    if (estado.caida) { sello.textContent = "Sin servidor · " + base; titulo = "El servidor de la plataforma no responde"; }
    else if (estado.corriendo) {
      var s = estado.desde ? Math.max(0, Math.round((Date.now() - Date.parse(estado.desde)) / 1000)) : 0;
      sello.textContent = "Kern corriendo · " + s + " s de unos " + Math.round(segundosPrevios);
      titulo = "Kern está corriendo";
    } else if (estado.lista) { sello.textContent = "Corrida nueva lista · actualizá"; titulo = "Actualizar la pantalla con la corrida nueva"; }
    else if (estado.error) { sello.textContent = "No se pudo correr · " + base; }
    btn.title = titulo;
    btn.setAttribute("aria-label", titulo);
  }
  // Cada POST lleva su cabecera: correr (Kern) o preguntar (Claude). Sin ella, el servidor no atiende.
  function pedir(metodo, ruta, cuerpo, permiso) {
    var opciones = { method: metodo, cache: "no-store", headers: {} };
    if (metodo === "POST") opciones.headers["X-Narvi"] = permiso || "correr";
    if (cuerpo) {
      opciones.headers["Content-Type"] = "application/json";
      opciones.body = JSON.stringify(cuerpo);
    }
    return fetch("/api/" + ruta, opciones).then(function (r) { return r.json(); });
  }
  /** Si Gobernanza puede consultar a Claude: solo con servir.py, el SDK y la llave de la plataforma. */
  function cerebro() { return !!(VIVO && VIVO.cerebro && VIVO.cerebro.disponible); }
  /** Le pasa a Claude una pregunta que el guion no entendió, con las últimas líneas de la conversación. */
  function preguntarCerebro(pregunta, previo) {
    return pedir("POST", "preguntar", { pregunta: pregunta, previo: previo || [] }, "preguntar");
  }
  /** Copia lo que dice el servidor. Devuelve true si una corrida terminó recién. */
  function leer(j) {
    var antes = estado.corriendo;
    estado.corriendo = !!j.corriendo;
    estado.desde = j.desde || null;
    estado.error = j.error || null;
    estado.caida = false;
    if (j.segundos) segundosPrevios = j.segundos;
    if (!j.corriendo && !j.error && j.ultima && j.ultima !== N.C.procedencia.congelada_utc) estado.lista = true;
    return antes && !estado.corriendo;
  }
  function caer() {
    clearTimeout(reloj);
    estado.caida = true;
    estado.corriendo = false;
    pintar();
    P.anotar("info", "el servidor de la plataforma no responde");
  }
  function seguir() {
    clearTimeout(reloj);
    reloj = setTimeout(function () {
      pedir("GET", "estado").then(function (j) {
        var termino = leer(j);
        pintar();
        if (termino) avisar();
        if (estado.corriendo) seguir();
      }).catch(caer);
    }, 1000);
  }
  function avisar() {
    var G = window.GOB;
    if (estado.error) {
      P.anotar("info", "Kern no pudo correr");
      G.decir({ p: ["Kern no pudo correr: " + estado.error, "Sigue a la vista la " + N.etiqueta + "."], voz: "Kern no pudo correr." });
      return;
    }
    P.anotar("ok", "corrida nueva de Kern lista");
    var d = el("div", "ka"), b = el("button", "gd-btn gd-btn--s gd-btn--pri", "Actualizar la pantalla");
    b.type = "button";
    b.addEventListener("click", actualizar);
    d.appendChild(b);
    G.decir({ p: ["Terminó la corrida nueva de Kern. Para verla, actualizá la pantalla; se cierran las ventanas abiertas."], cards: [d],
      voz: "Terminó la corrida nueva de Kern." });
  }
  function actualizar() { window.location.reload(); }
  function correr() {
    if (!VIVO || estado.corriendo) return false;
    estado.corriendo = true;
    estado.desde = new Date().toISOString();
    estado.error = null;
    estado.lista = false;
    pintar();
    P.anotar("cmd", "Kern: corrida nueva");
    pedir("POST", "correr").then(function (j) { leer(j); pintar(); seguir(); }).catch(caer);
    return true;
  }
  /** Para Gobernanza: «corré Kern de nuevo». */
  function orden() {
    if (!VIVO) {
      return { p: ["Esta pantalla está abierta sin el servidor de la plataforma: es una foto y no puede correr Kern.", "Para correrlo, abrila con «python servir.py»."],
        voz: "Esta pantalla es una foto. Abrila con el servidor para correr Kern." };
    }
    if (estado.corriendo) return { p: ["Kern ya está corriendo; te aviso acá cuando termine."], voz: "Kern ya está corriendo." };
    correr();
    return { p: ["Le pedí a Kern una corrida nueva. Tarda unos " + Math.round(segundosPrevios) + " s; cuando termine, te aviso acá."],
      voz: "Le pedí a Kern una corrida nueva." };
  }
  function iniciar() {
    pintar();
    if (!VIVO) return;
    btn.addEventListener("click", function () { if (estado.lista) actualizar(); else correr(); });
    leer(VIVO);
    pintar();
    if (estado.corriendo) { seguir(); return; }
    if (estado.error) return;
    // Una foto, o una corrida más vieja que la ventana de firma (todo lo que muestra ya venció): se refresca sola.
    var edadMin = (Date.now() - Date.parse(N.C.procedencia.congelada_utc)) / 60000;
    if (VIVO.fuente !== "vivo" || edadMin > N.ventanaMin) correr();
  }
  return { iniciar: iniciar, correr: correr, orden: orden, estado: function () { return estado; },
    cerebro: cerebro, preguntarCerebro: preguntarCerebro };
})();
