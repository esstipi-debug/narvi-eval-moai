/* Estilos de vidrio de la plataforma. El elegido se recuerda en este navegador.
   Lo puede cambiar la persona (botón de arriba) o Gobernanza ("poné el estilo grafito"). */
window.ESTILO = (function () {
  "use strict";
  var U = window.NU;
  var CLAVE = "narvi-estilo";
  var LISTA = [
    { k: "noche", n: "Noche", d: "azul tinta" },
    { k: "grafito", n: "Grafito", d: "gris neutro" },
    { k: "bosque", n: "Bosque", d: "verde petróleo" }
  ];
  var actual = "noche", oyentes = [];

  function valido(k) { return LISTA.some(function (e) { return e.k === k; }); }
  function nombre(k) { var e = LISTA.filter(function (x) { return x.k === k; })[0]; return e ? e.n : k; }
  function leer(variable) { return getComputedStyle(U.$("#gd")).getPropertyValue(variable).trim(); }
  function poner(k, sinGuardar) {
    if (!valido(k)) return actual;
    actual = k;
    var gd = U.$("#gd");
    gd.dataset.estilo = k;
    // el fondo de la página acompaña, para que no asome otro color al rebotar el scroll
    var fondo = leer("--bg0");
    document.documentElement.style.background = fondo;
    document.body.style.background = fondo;
    var meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) meta.setAttribute("content", "dark");
    Array.prototype.forEach.call(document.querySelectorAll("#estilos [data-k]"), function (b) {
      b.setAttribute("aria-checked", String(b.dataset.k === k));
    });
    if (!sinGuardar) { try { localStorage.setItem(CLAVE, k); } catch (e) { /* sin almacenamiento: vale igual */ } }
    oyentes.forEach(function (fn) { fn(k); });
    return k;
  }
  function iniciar() {
    var menu = U.$("#estilos"), boton = U.$("#btn-estilo");
    LISTA.forEach(function (e) {
      var b = U.el("button", "est");
      b.type = "button";
      b.dataset.k = e.k;
      b.setAttribute("role", "menuitemradio");
      b.setAttribute("aria-checked", "false");
      var m = U.el("span", "est-m");
      m.dataset.estilo = e.k;
      b.appendChild(m);
      var t = U.el("span", "est-t");
      t.appendChild(U.el("b", null, e.n));
      t.appendChild(U.el("small", null, e.d));
      b.appendChild(t);
      b.addEventListener("click", function () {
        poner(e.k);
        if (window.PLATAFORMA) window.PLATAFORMA.anotar("info", "estilo " + e.n + " elegido a mano");
        cerrar();
        boton.focus();
      });
      menu.appendChild(b);
    });
    function abrir() { menu.hidden = false; boton.setAttribute("aria-expanded", "true"); var a = menu.querySelector('[aria-checked="true"]') || menu.firstChild; if (a) a.focus(); }
    function cerrar() { menu.hidden = true; boton.setAttribute("aria-expanded", "false"); }
    boton.addEventListener("click", function () { if (menu.hidden) abrir(); else cerrar(); });
    menu.addEventListener("keydown", function (e) {
      var bs = Array.prototype.slice.call(menu.querySelectorAll("button")), i = bs.indexOf(document.activeElement);
      if (e.key === "Escape") { e.stopPropagation(); cerrar(); boton.focus(); }
      else if (e.key === "ArrowDown" || e.key === "ArrowRight") { e.preventDefault(); bs[(i + 1) % bs.length].focus(); }
      else if (e.key === "ArrowUp" || e.key === "ArrowLeft") { e.preventDefault(); bs[(i - 1 + bs.length) % bs.length].focus(); }
    });
    document.addEventListener("pointerdown", function (e) { if (!menu.hidden && !menu.contains(e.target) && !boton.contains(e.target)) cerrar(); });
    var guardado = null;
    try { guardado = localStorage.getItem(CLAVE); } catch (e) { guardado = null; }
    poner(valido(guardado) ? guardado : "noche", true);
  }

  return { iniciar: iniciar, poner: poner, nombre: nombre, leer: leer, actual: function () { return actual; },
    alCambiar: function (fn) { oyentes.push(fn); }, lista: LISTA };
})();
