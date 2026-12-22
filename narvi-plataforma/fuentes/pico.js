/* Gráfico de pico: una serie que se dibuja sola, deja un punto que late donde importa y
   cuenta la cifra principal hasta su valor. Al cambiar los datos, la línea se transforma.
   Hecho a partir de la descripción pública del Peak Chart de Louis Studios (21st.dev);
   no es su código. Se le agregó lo que una pantalla de decisión necesita: la línea de
   umbral, el recorrido con teclado y el color tomado del estado. */
(function () {
  "use strict";
  var U = window.NU;
  var uid = 0;

  /**
   * @param {HTMLElement} host  contenedor (un <div>, o un <button> si la tarjeta entera se elige)
   * @param {object} o  { ys, xs, unidad, dec, acento, valor, valorTxt, sufijo, titulo, leyenda,
   *                      nota, chip, umbral: {v, etq} | null, marca: "ultimo" | "max", chico, sujeto }
   */
  function createPeakChart(host, o) {
    var esBoton = host.tagName === "BUTTON";
    host.classList.add("pk");
    var top = U.el("div", "pk-top"), nota = U.el("span"), chip = U.el("span", "gd-status");
    top.appendChild(nota);
    top.appendChild(chip);
    var plot = U.el("div", "pk-plot");
    plot.appendChild(U.el("div", "pk-rejilla"));
    var pie = U.el("div", "pk-pie");
    var titulo = U.el("p", "pk-titulo"), valor = U.el("p", "pk-valor"), leyenda = U.el("p", "pk-leyenda");
    var cifra = document.createTextNode(""), sufijo = U.el("small");
    valor.appendChild(cifra);
    valor.appendChild(sufijo);
    pie.appendChild(titulo);
    pie.appendChild(valor);
    pie.appendChild(leyenda);
    host.appendChild(top);
    host.appendChild(plot);
    host.appendChild(pie);
    if (!esBoton) {
      plot.tabIndex = 0;
      plot.setAttribute("role", "img");
    }

    var st = null, geo = null, puntos = null, rafMorph = 0, rafCifra = 0, mostrado = null, primera = true;
    var g = { id: "pk" + (++uid) };

    function limpios(ys) {
      // Un hueco (null) se dibuja con el último valor conocido y se avisa en el globo.
      var out = [], falta = [], ult = 0, i;
      for (i = 0; i < ys.length; i++) if (ys[i] != null) { ult = ys[i]; break; }
      for (i = 0; i < ys.length; i++) {
        if (ys[i] == null) { out.push(ult); falta.push(true); } else { ult = ys[i]; out.push(ult); falta.push(false); }
      }
      return { ys: out, falta: falta };
    }
    function remuestrear(arr, n) {
      if (arr.length === n) return arr.slice();
      var out = [];
      for (var i = 0; i < n; i++) {
        var x = arr.length === 1 ? 0 : (i / (n - 1)) * (arr.length - 1), a = Math.floor(x), b = Math.min(a + 1, arr.length - 1);
        out.push(arr[a] + (arr[b] - arr[a]) * (x - a));
      }
      return out;
    }

    function armar() {
      var viejo = plot.querySelector("svg");
      if (viejo) viejo.remove();
      var W = plot.clientWidth || 240, H = plot.clientHeight || 130;
      var x0 = 16, x1 = W - 24, y0 = 22, y1 = H - 14;
      var raiz = U.svg("svg", { viewBox: "0 0 " + W + " " + H, "aria-hidden": "true" });
      var defs = U.svg("defs", {});
      var grad = U.svg("linearGradient", { id: g.id + "g", gradientUnits: "userSpaceOnUse", x1: x0, y1: 0, x2: x1, y2: 0 });
      [[0, 0.05], [0.42, 0.5], [1, 1]].forEach(function (p) {
        var s = U.svg("stop", { offset: p[0], "stop-opacity": p[1] });
        s.style.stopColor = "var(--ac)";
        grad.appendChild(s);
      });
      var fl = U.svg("filter", { id: g.id + "f", x: "-20%", y: "-60%", width: "140%", height: "220%" });
      fl.appendChild(U.svg("feGaussianBlur", { stdDeviation: "4", result: "b" }));
      var mg = U.svg("feMerge", {});
      mg.appendChild(U.svg("feMergeNode", { "in": "b" }));
      mg.appendChild(U.svg("feMergeNode", { "in": "SourceGraphic" }));
      fl.appendChild(mg);
      defs.appendChild(grad);
      defs.appendChild(fl);
      raiz.appendChild(defs);

      var lu = U.svg("line", { "class": "pk-umbral", x1: 0, x2: W });
      var tu = U.svg("text", { "class": "pk-umbral-t", x: 16, "text-anchor": "start" });
      var camino = U.svg("path", { fill: "none", stroke: "url(#" + g.id + "g)", "stroke-width": 2.6, "stroke-linecap": "round", "stroke-linejoin": "round", filter: "url(#" + g.id + "f)" });
      var marca = U.svg("g", {});
      var pulso = U.svg("circle", { r: 7, "class": "pk-pulso" });
      pulso.style.fill = "var(--ac)";
      var aro = U.svg("circle", { r: 7.5 });
      aro.style.fill = "var(--aro)";
      var punto = U.svg("circle", { r: 5 });
      punto.style.fill = "var(--punto)";
      marca.appendChild(pulso);
      marca.appendChild(aro);
      marca.appendChild(punto);
      var cruz = U.svg("g", { visibility: "hidden" });
      var lc = U.svg("line", { "class": "pk-cruz", y1: y0 - 8, y2: y1 + 6 });
      var ac = U.svg("circle", { r: 6.5 });
      ac.style.fill = "var(--aro)";
      var pc = U.svg("circle", { r: 4 });
      pc.style.fill = "var(--ink)";
      cruz.appendChild(lc);
      cruz.appendChild(ac);
      cruz.appendChild(pc);
      raiz.appendChild(lu);
      raiz.appendChild(tu);
      raiz.appendChild(camino);
      raiz.appendChild(cruz);
      raiz.appendChild(marca);
      plot.appendChild(raiz);
      geo = { W: W, H: H, x0: x0, x1: x1, y0: y0, y1: y1, camino: camino, marca: marca, cruz: cruz, lc: lc, ac: ac, pc: pc, lu: lu, tu: tu, i: -1 };
    }

    function escala(ys) {
      var vals = ys.slice();
      if (st.umbral) vals.push(st.umbral.v);
      var mn = Math.min.apply(null, vals), mx = Math.max.apply(null, vals);
      if (mx - mn < 1e-9) { mx += 1; mn -= 1; }
      var pad = (mx - mn) * 0.1;
      return { mn: mn - pad, mx: mx + pad };
    }
    function dibujar(ys, esc) {
      var n = ys.length, pts = [];
      for (var i = 0; i < n; i++) {
        pts.push([geo.x0 + (geo.x1 - geo.x0) * (n === 1 ? 0.5 : i / (n - 1)), geo.y1 - (geo.y1 - geo.y0) * (ys[i] - esc.mn) / (esc.mx - esc.mn)]);
      }
      geo.camino.setAttribute("d", U.monotone(pts));
      var im = n - 1;
      if (st.marca === "max") { im = 0; for (var k = 1; k < n; k++) if (ys[k] > ys[im]) im = k; }
      geo.marca.setAttribute("transform", "translate(" + pts[im][0].toFixed(1) + "," + pts[im][1].toFixed(1) + ")");
      if (st.umbral) {
        var yu = Math.round(geo.y1 - (geo.y1 - geo.y0) * (st.umbral.v - esc.mn) / (esc.mx - esc.mn)) + 0.5;
        geo.lu.setAttribute("y1", yu);
        geo.lu.setAttribute("y2", yu);
        geo.lu.removeAttribute("visibility");
        // El rótulo va arriba de la línea, salvo que ahí no quepa.
        geo.tu.setAttribute("y", yu < geo.y0 + 6 ? yu + 13 : yu - 5);
        geo.tu.textContent = st.umbral.etq;
      } else {
        geo.lu.setAttribute("visibility", "hidden");
        geo.tu.textContent = "";
      }
      geo.pts = pts;
      geo.ys = ys;
    }

    // La cifra principal cuenta desde lo que mostraba hasta el valor nuevo.
    function cifraA(destino) {
      cancelAnimationFrame(rafCifra);
      if (destino == null) { cifra.nodeValue = "—"; mostrado = null; return; }
      if (mostrado == null || U.REDUCE.matches) { cifra.nodeValue = formato(destino); mostrado = destino; return; }
      var desde = mostrado, t0 = performance.now();
      (function paso(ahora) {
        var k = U.clamp((ahora - t0) / 620, 0, 1), e = 1 - Math.pow(1 - k, 3);
        mostrado = k < 1 ? desde + (destino - desde) * e : destino;
        cifra.nodeValue = formato(mostrado);
        if (k < 1) rafCifra = requestAnimationFrame(paso);
      })(t0);
    }
    function formato(v) {
      if (st.signo) return (v >= 0 ? "+" : "−") + U.num(Math.abs(v), st.dec || 0);
      return U.num(v, st.dec || 0);
    }

    function set(o2) {
      var previa = st ? limpios(st.ys).ys : null;
      st = o2;
      host.style.setProperty("--ac", st.acento || "var(--alert)");
      host.classList.toggle("pk--s", !!st.chico);
      nota.textContent = st.nota || "";
      chip.textContent = st.chip || "";
      chip.hidden = !st.chip;
      titulo.textContent = st.titulo || "";
      sufijo.textContent = st.sufijo || "";
      leyenda.textContent = st.leyenda || "";
      var lim = limpios(st.ys);
      g.falta = lim.falta;
      if (!geo || Math.abs(plot.clientWidth - geo.W) > 1 || Math.abs(plot.clientHeight - geo.H) > 1) armar();
      var esc = escala(lim.ys);
      cancelAnimationFrame(rafMorph);
      if (primera || !previa || U.REDUCE.matches) {
        dibujar(lim.ys, esc);
        if (primera && !U.REDUCE.matches && geo.camino.getTotalLength) {
          var largo = geo.camino.getTotalLength();
          geo.camino.style.strokeDasharray = largo + " " + largo;
          geo.camino.animate([{ strokeDashoffset: largo }, { strokeDashoffset: 0 }], { duration: 1000, easing: "cubic-bezier(0.22, 1, 0.36, 1)" })
            .onfinish = function () { geo.camino.style.strokeDasharray = ""; };
          geo.marca.animate([{ opacity: 0 }, { opacity: 0, offset: 0.7 }, { opacity: 1 }], { duration: 1100, easing: "ease-out" });
        }
        if (primera && st.valor != null && !U.REDUCE.matches) mostrado = 0;
        cifraA(st.valor);
        primera = false;
      } else {
        // Transformación: la línea vieja se estira hasta la nueva, y la escala la acompaña.
        var desde = remuestrear(previa, lim.ys.length), escDesde = geo.esc || esc, t0 = performance.now();
        (function paso(ahora) {
          var k = U.clamp((ahora - t0) / 560, 0, 1), e = 1 - Math.pow(1 - k, 3);
          var ys = lim.ys.map(function (v, i) { return desde[i] + (v - desde[i]) * e; });
          dibujar(ys, { mn: escDesde.mn + (esc.mn - escDesde.mn) * e, mx: escDesde.mx + (esc.mx - escDesde.mx) * e });
          if (k < 1) rafMorph = requestAnimationFrame(paso);
          else dibujar(lim.ys, esc);
        })(t0);
        cifraA(st.valor);
      }
      geo.esc = esc;
      geo.ysFin = lim.ys;
      var n = lim.ys.length;
      var resumen = (st.sujeto ? st.sujeto + ". " : "") + (st.titulo || "") + ": de " + U.num(lim.ys[0], st.dec || 0) + " a " + U.num(lim.ys[n - 1], st.dec || 0) + " " + (st.unidad || "") +
        " en " + n + " semanas." + (st.umbral ? " " + st.umbral.etq + "." : "");
      if (!esBoton) plot.setAttribute("aria-label", resumen + " Con las flechas se recorren los puntos.");
      else host.setAttribute("aria-label", resumen + " " + (st.leyenda || ""));
    }

    function foco(i) {
      if (!geo || !geo.pts) return;
      if (i < 0) { geo.i = -1; geo.cruz.setAttribute("visibility", "hidden"); U.tipHide(); return; }
      i = U.clamp(i, 0, geo.pts.length - 1);
      geo.i = i;
      var p = geo.pts[i];
      geo.lc.setAttribute("x1", p[0]);
      geo.lc.setAttribute("x2", p[0]);
      geo.ac.setAttribute("cx", p[0]);
      geo.ac.setAttribute("cy", p[1]);
      geo.pc.setAttribute("cx", p[0]);
      geo.pc.setAttribute("cy", p[1]);
      geo.cruz.setAttribute("visibility", "visible");
      var r = plot.getBoundingClientRect(), v = geo.ysFin[i];
      U.tipShow(r.left + p[0], r.top + p[1], function (caja) {
        caja.appendChild(U.el("div", "tv", g.falta[i] ? "sin dato" : U.num(v, st.dec || 0) + " " + (st.unidad || "")));
        caja.appendChild(U.el("div", null, (st.xs[i] || "") + " · " + (st.etq || st.titulo || "")));
      });
    }
    plot.addEventListener("pointermove", function (e) {
      if (!geo || !geo.pts) return;
      var r = plot.getBoundingClientRect(), n = geo.pts.length;
      foco(Math.round((e.clientX - r.left - geo.x0) / (geo.x1 - geo.x0) * (n - 1)));
    });
    plot.addEventListener("pointerleave", function () { foco(-1); });
    if (!esBoton) {
      plot.addEventListener("keydown", function (e) {
        if (!geo || !geo.pts) return;
        if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
          e.preventDefault();
          foco((geo.i < 0 ? geo.pts.length - 1 : geo.i) + (e.key === "ArrowLeft" ? -1 : 1));
        } else if (e.key === "Escape") foco(-1);
      });
      plot.addEventListener("focus", function () { if (geo && geo.pts && plot.matches(":focus-visible")) foco(geo.pts.length - 1); });
      plot.addEventListener("blur", function () { foco(-1); });
    }
    var ro = new ResizeObserver(function () {
      if (st && geo && (Math.abs(plot.clientWidth - geo.W) > 1 || Math.abs(plot.clientHeight - geo.H) > 1)) {
        armar();
        dibujar(limpios(st.ys).ys, escala(limpios(st.ys).ys));
        geo.esc = escala(limpios(st.ys).ys);
        geo.ysFin = limpios(st.ys).ys;
      }
    });
    ro.observe(plot);

    set(o);
    return { set: set, destroy: function () { cancelAnimationFrame(rafMorph); cancelAnimationFrame(rafCifra); ro.disconnect(); } };
  }

  window.createPeakChart = createPeakChart;
})();
