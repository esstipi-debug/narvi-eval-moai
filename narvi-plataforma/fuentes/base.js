/* Utilidades compartidas por los guiones de la página. */
window.NU = (function () {
  "use strict";

  function $(s, r) { return (r || document).querySelector(s); }
  function el(tag, cls, txt) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (txt != null) n.textContent = txt;
    return n;
  }
  var SVGNS = "http://www.w3.org/2000/svg";
  function svg(tag, attrs) {
    var n = document.createElementNS(SVGNS, tag);
    for (var k in attrs) n.setAttribute(k, attrs[k]);
    return n;
  }
  // Solo recibe cadenas constantes de estos guiones, nunca texto de la persona ni de la corrida.
  function glifo(html) { var s = el("span"); s.innerHTML = html; return s.firstChild; }
  function clamp(v, a, b) { return Math.min(b, Math.max(a, v)); }
  function num(n, d) {
    return Number(n).toLocaleString("es-CL", { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0, useGrouping: true });
  }
  function ico(d) {
    return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + d + "</svg>";
  }
  function hhmm(iso) {
    var f = new Date(iso);
    return isNaN(f) ? "" : f.toLocaleTimeString("es-CL", { hour: "2-digit", minute: "2-digit", hour12: false });
  }

  // La gravedad va con forma y con palabra, no solo con color.
  var G = {
    high: '<svg viewBox="0 0 10 10" aria-hidden="true"><path d="M5 .9l4.4 8.2H.6z" fill="currentColor"/></svg>',
    medium: '<svg viewBox="0 0 10 10" aria-hidden="true"><path d="M5 .6L9.4 5 5 9.4.6 5z" fill="currentColor"/></svg>',
    low: '<svg viewBox="0 0 10 10" aria-hidden="true"><circle cx="5" cy="5" r="3.7" fill="currentColor"/></svg>',
    ok: '<svg viewBox="0 0 10 10" aria-hidden="true"><path d="M1.6 5.3l2.3 2.3 4.5-5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>'
  };

  // Un solo globo de datos para toda la página.
  var tip = null;
  function tipShow(x, y, armar) {
    tip = tip || $("#tip");
    tip.textContent = "";
    armar(tip);
    tip.hidden = false;
    var r = tip.getBoundingClientRect();
    var top = y - r.height - 12;
    if (top < 8) top = y + 16;
    tip.style.left = clamp(x - r.width / 2, 8, window.innerWidth - r.width - 8) + "px";
    tip.style.top = top + "px";
  }
  function tipHide() { tip = tip || $("#tip"); if (tip) tip.hidden = true; }

  // Curva monótona (Fritsch-Carlson): suaviza sin inventar picos entre dos puntos.
  function monotone(pts) {
    var n = pts.length, dx = [], m = [], t = [], i;
    function f(v) { return Math.round(v * 10) / 10; }
    if (n < 3) return "M" + pts.map(function (p) { return f(p[0]) + "," + f(p[1]); }).join("L");
    for (i = 0; i < n - 1; i++) { dx[i] = pts[i + 1][0] - pts[i][0]; m[i] = (pts[i + 1][1] - pts[i][1]) / dx[i]; }
    t[0] = m[0];
    t[n - 1] = m[n - 2];
    for (i = 1; i < n - 1; i++) t[i] = m[i - 1] * m[i] <= 0 ? 0 : (m[i - 1] + m[i]) / 2;
    for (i = 0; i < n - 1; i++) {
      if (m[i] === 0) { t[i] = 0; t[i + 1] = 0; continue; }
      var a = t[i] / m[i], b = t[i + 1] / m[i], s = a * a + b * b;
      if (s > 9) { var k = 3 / Math.sqrt(s); t[i] = k * a * m[i]; t[i + 1] = k * b * m[i]; }
    }
    var d = "M" + f(pts[0][0]) + "," + f(pts[0][1]);
    for (i = 0; i < n - 1; i++) {
      var h = dx[i] / 3;
      d += "C" + f(pts[i][0] + h) + "," + f(pts[i][1] + t[i] * h) + " " + f(pts[i + 1][0] - h) + "," + f(pts[i + 1][1] - t[i + 1] * h) + " " + f(pts[i + 1][0]) + "," + f(pts[i + 1][1]);
    }
    return d;
  }

  return {
    $: $, el: el, svg: svg, glifo: glifo, clamp: clamp, num: num, ico: ico, hhmm: hhmm, G: G,
    tipShow: tipShow, tipHide: tipHide, monotone: monotone,
    REDUCE: window.matchMedia("(prefers-reduced-motion: reduce)"),
    ANGOSTO: window.matchMedia("(max-width: 1099px)")
  };
})();
