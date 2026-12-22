/* Arranque: enchufa la barra de arriba, los estilos, las pestañas, la mesa fija y el apoyo secundario. */
(function () {
  "use strict";
  var U = window.NU, N = window.NARVI, V = window.VISTAS, G = window.GOB, E = window.ESTILO, M = window.MESA;
  var $ = U.$;

  E.iniciar();
  V.iniciar();
  G.iniciar();
  // la conexión: con servir.py, puede pedir corridas nuevas a Kern; con doble clic no hace nada
  window.VIVO.iniciar();
  M.abrirApoyo(false);

  $("#ask").addEventListener("click", function () { M.alternarApoyo(); });
  $("#btn-cerrar-apoyo").addEventListener("click", function () { M.abrirApoyo(false); });
  $("#btn-nueva-rama").addEventListener("click", function () {
    var v = V.estado.sel && N.porId[V.estado.sel];
    G.nuevaRama(v ? v.sku : "exploración");
  });
  $("#btn-volver-base").addEventListener("click", function () { G.volverBase(); });
  $("#btn-proc").addEventListener("click", function () { V.ir("procedencia"); });

  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && !e.defaultPrevented && window.VENTANAS.cuantas() === 0 && M.estaApoyoAbierto()) {
      M.abrirApoyo(false);
    }
  });

  // Avisar: si el apoyo está cerrado, marca la insignia sin abrir el chat sin permiso.
  var hayNuevas = N.cambios.nuevas.length > 0, avisado = false, intentos = 0;
  $("#avisos-n").hidden = !hayNuevas;
  $("#btn-avisos").addEventListener("click", function () { avisado = true; M.abrirApoyo(true); G.anunciar(); });
  (function esperar() {
    setTimeout(function () {
      if (avisado || !hayNuevas) return;
      if ((G.ocupado() || document.visibilityState !== "visible") && ++intentos < 8) { esperar(); return; }
      avisado = true;
      if (M.estaApoyoAbierto()) G.anunciar();
      else {
        var b = $("#ask-b");
        if (b) { b.textContent = String(N.cambios.nuevas.length); b.hidden = false; }
      }
    }, intentos ? 4000 : 14000);
  })();
})();
