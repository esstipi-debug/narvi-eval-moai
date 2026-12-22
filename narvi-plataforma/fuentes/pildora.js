/* Thinking Pill, de Louis Studios (https://studios.lou15.com), publicada en 21st.dev.
   Pasada de React a JS sin framework. El shader es el original; cambia el armado:
   el reloj se integra (cambiar la velocidad no produce saltos) y los colores se
   funden de un estado al otro en vez de reiniciar la pieza. */
(function () {
  "use strict";
  var DEFAULT_COLORS = ["#b4501a", "#b07a0c", "#86a032", "#52b06a", "#19a7b5", "#075a8c", "#4a5cb0", "#9a35ad", "#8a06a2", "#560a9e"];
  var LOOP = 12, STOPS = 10, FONT = 0.34, TAU = Math.PI * 2;

  var VERT = "attribute vec2 aPos;\nvoid main() { gl_Position = vec4(aPos, 0.0, 1.0); }";

  var FRAG = `
precision highp float;
uniform vec2 uRes;
uniform float uPx;    // un pixel CSS en pixeles de dispositivo
uniform float uPh;    // fase del ciclo, 0..2pi
uniform float uOn;    // fuerza de la aurora, 0..1
uniform vec3 uCol[10];

const float TAU = 6.2831853;

vec3 palette(float x) {
  x = clamp(x, 0.0, 1.0) * 9.0;
  vec3 c = uCol[0];
  for (int i = 1; i < 10; i++) {
    float f = clamp(x - float(i - 1), 0.0, 1.0);
    c = mix(c, uCol[i], f * f * (3.0 - 2.0 * f));
  }
  return c;
}

float crest(float u, float ph) {
  float e = 0.4873
    + 0.1265 * sin(TAU * 0.6 * u - 2.6533)
    + 0.2222 * sin(TAU * 1.1 * u - 0.4660)
    + 0.1004 * sin(TAU * 1.7 * u + 0.2938)
    + 0.0232 * sin(TAU * 2.4 * u - 2.7535)
    + 0.040 * exp(-pow((u - 0.14) / 0.075, 2.0))
    + 0.015 * exp(-pow((u - 0.8) / 0.1, 2.0));
  float r = 0.060 * (sin(TAU * 1.15 * u - 3.0 * ph + 0.7) - sin(TAU * 1.15 * u + 0.7))
          + 0.040 * (sin(TAU * 1.9 * u + 4.0 * ph + 1.9) - sin(TAU * 1.9 * u + 1.9))
          + 0.018 * (sin(TAU * 3.1 * u - 6.0 * ph + 2.5) - sin(TAU * 3.1 * u + 2.5))
          + 0.020 * (sin(ph + 0.4) - sin(0.4));
  return e + r;
}

float hash(vec2 p) { return fract(sin(dot(p, vec2(12.9898, 78.233))) * 43758.5453); }

void main() {
  vec2 fc = vec2(gl_FragCoord.x, uRes.y - gl_FragCoord.y);
  float H = uRes.y;
  float u = fc.x / uRes.x;
  float y = fc.y / H;
  float ph = uPh;

  float R = 0.5 * H;
  vec2 q = abs(fc - 0.5 * uRes) - vec2(0.5 * uRes.x - R, 0.0);
  float sd = length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - R;
  float din = max(-sd, 0.0) / H;

  float e = crest(u, ph);
  float d = y - e;
  float mid = exp(-pow((u - 0.5) / 0.15, 2.0));
  float hx = u + mid * (0.04 - 0.17 * smoothstep(0.0, 0.22, d))
    + 0.070 * (sin(TAU * 0.8 * u - ph + 1.0) - sin(TAU * 0.8 * u + 1.0))
    + 0.035 * (sin(TAU * 1.7 * u + 2.0 * ph + 0.3) - sin(TAU * 1.7 * u + 0.3))
    + 0.030 * (sin(TAU * 1.15 * u - 3.0 * ph + 0.7) - sin(TAU * 1.15 * u + 0.7));
  vec3 c = palette(hx);
  c *= 1.0 + 0.15 * (sin(TAU * 1.4 * u - 3.0 * ph) - sin(TAU * 1.4 * u))
           + 0.07 * (sin(TAU * 2.3 * u + 4.0 * ph + 1.2) - sin(TAU * 2.3 * u + 1.2));

  vec3 ink = vec3(0.055, 0.020, 0.133);
  vec3 col = ink;

  float haze = exp(-pow((u - 0.52) / 0.09, 2.0));
  float up = max(-d, 0.0) / (1.0 + 1.6 * haze);
  col += uOn * pow(c, vec3(2.6)) * 1.0 * exp(-up / 0.03);
  col += uOn * c * (0.06 + 0.05 * haze) * exp(-up / 0.07);

  float body = smoothstep(0.004 - 0.034 * haze, 0.045 + 0.04 * haze, d);
  float frost = 1.0 - (1.0 - smoothstep(0.03, 0.4, d)) * (1.0 - 0.85 * smoothstep(0.6, 0.76, y));
  float lum = mix(0.53, 0.60, smoothstep(0.65, 0.9, y)) + 0.03 * sin(ph * 2.0 + 0.5) * smoothstep(0.4, 0.9, y);
  vec3 chroma = c / max(dot(c, vec3(0.3333)), 0.06);
  float stain = mix(0.24, 0.06, smoothstep(0.72, 0.97, y)) * (1.0 + 0.9 * smoothstep(0.6, 0.95, u));
  vec3 milk = lum * mix(vec3(1.0), chroma, stain);
  vec3 band = mix(c, milk, frost);
  float rib = d - 0.11 - 0.035 * sin(TAU * 1.6 * u + 3.0 * ph + 0.8) - 0.02 * sin(TAU * 2.7 * u - 5.0 * ph);
  band += c * 0.11 * exp(-rib * rib / 0.0025) * (0.6 + 0.4 * sin(TAU * 0.9 * u - 2.0 * ph + 2.0));
  col = mix(col, band, body * uOn);

  vec3 rest = mix(ink, vec3(0.20, 0.19, 0.24), smoothstep(0.35, 1.0, y) * 0.5);
  col = mix(rest, col, uOn);

  float low = smoothstep(0.4, 0.95, y);
  vec3 rimTint = mix(vec3(0.44, 0.43, 0.53), vec3(0.98), low);
  float inner = exp(-din / mix(0.035, 0.065, low)) * mix(0.42, 0.75, low);
  col = mix(col, rimTint, clamp(inner, 0.0, 1.0));
  float line = exp(-max(-sd, 0.0) / (1.0 * uPx));
  col = mix(col, mix(vec3(0.34, 0.33, 0.44), vec3(0.95), low), line * 0.8);

  col += (hash(fc) - 0.5) * (2.5 / 255.0);
  col = clamp(col, 0.0, 1.0);
  float a = clamp(0.5 - sd, 0.0, 1.0);
  gl_FragColor = vec4(col * a, a);
}
`;

  function readColor(css, ctx) {
    var hex = String(css).trim().match(/^#([0-9a-f]{3}|[0-9a-f]{6})$/i);
    if (hex) {
      var h = hex[1].length === 3 ? hex[1].replace(/./g, "$&$&") : hex[1];
      return [parseInt(h.slice(0, 2), 16) / 255, parseInt(h.slice(2, 4), 16) / 255, parseInt(h.slice(4, 6), 16) / 255];
    }
    if (!ctx) return [0.5, 0.5, 0.5];
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = "#000";
    ctx.fillStyle = css;
    ctx.fillRect(0, 0, 1, 1);
    var d = ctx.getImageData(0, 0, 1, 1).data;
    return [d[0] / 255, d[1] / 255, d[2] / 255];
  }

  // Cualquier cantidad de colores -> STOPS paradas parejas, aplanadas para uniform3fv.
  function resample(colors) {
    var ctx = null;
    var list = colors && colors.length ? colors : DEFAULT_COLORS;
    if (list.some(function (c) { return !/^#([0-9a-f]{3}|[0-9a-f]{6})$/i.test(String(c).trim()); })) {
      var cv = document.createElement("canvas");
      cv.width = cv.height = 1;
      ctx = cv.getContext("2d", { willReadFrequently: true });
    }
    var src = list.map(function (c) { return readColor(c, ctx); });
    if (src.length === 1) src.push(src[0]);
    var out = new Float32Array(STOPS * 3);
    for (var i = 0; i < STOPS; i++) {
      var x = (i / (STOPS - 1)) * (src.length - 1);
      var a = Math.floor(x), b = Math.min(a + 1, src.length - 1), f = x - a;
      for (var k = 0; k < 3; k++) out[i * 3 + k] = src[a][k] * (1 - f) + src[b][k] * f;
    }
    return out;
  }

  function createThinkingPill(host, opts) {
    var st = { label: "Thinking", dots: true, speed: 1, colors: DEFAULT_COLORS, active: true, shimmer: true };
    var k;
    for (k in opts) st[k] = opts[k];

    function span(cls) { var s = document.createElement("span"); s.className = cls; return s; }
    var fb = span("pill-fb"); fb.hidden = true;
    var canvas = document.createElement("canvas"); canvas.setAttribute("aria-hidden", "true");
    var text = span("pill-text"), inner = span("pill-inner"), word = span("pill-word");
    var wordTxt = document.createTextNode(st.label);
    var glint = span("pill-glint"); glint.setAttribute("aria-hidden", "true"); glint.textContent = st.label;
    word.appendChild(wordTxt); word.appendChild(glint);
    var dotsEl = span("pill-dots"); dotsEl.setAttribute("aria-hidden", "true");
    var dots = [0, 1, 2].map(function () { var i = document.createElement("i"); i.textContent = "."; dotsEl.appendChild(i); return i; });
    inner.appendChild(word); inner.appendChild(dotsEl); text.appendChild(inner);
    host.appendChild(fb); host.appendChild(canvas); host.appendChild(text);

    var gl = null;
    try { gl = canvas.getContext("webgl", { premultipliedAlpha: true, alpha: true, antialias: false }); } catch (e) { gl = null; }
    var reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    var dpr = 1, pw = 1, phh = 1, raf = 0, visible = true;
    var on = st.active ? 1 : 0, last = performance.now(), phase = 0;
    var prog = null, vs = null, fs = null, buf = null, uRes = null, uPx = null, uPh = null, uOn = null, uCol = null;
    var colTgt = resample(st.colors), colCur = new Float32Array(colTgt), colMoving = false;

    function compile(type, src) {
      var s = gl.createShader(type);
      gl.shaderSource(s, src);
      gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS) && !gl.isContextLost()) console.error(gl.getShaderInfoLog(s));
      return s;
    }
    function build() {
      prog = gl.createProgram();
      vs = compile(gl.VERTEX_SHADER, VERT);
      fs = compile(gl.FRAGMENT_SHADER, FRAG);
      if (!prog) return false;
      gl.attachShader(prog, vs); gl.attachShader(prog, fs); gl.linkProgram(prog);
      if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) { prog = null; return false; }
      gl.useProgram(prog);
      buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
      var loc = gl.getAttribLocation(prog, "aPos");
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
      uRes = gl.getUniformLocation(prog, "uRes");
      uPx = gl.getUniformLocation(prog, "uPx");
      uPh = gl.getUniformLocation(prog, "uPh");
      uOn = gl.getUniformLocation(prog, "uOn");
      uCol = gl.getUniformLocation(prog, "uCol");
      gl.uniform3fv(uCol, colCur);
      gl.viewport(0, 0, pw, phh);
      gl.clearColor(0, 0, 0, 0);
      return true;
    }

    function paintFallback() {
      var sweep = st.colors && st.colors.length ? st.colors : DEFAULT_COLORS;
      fb.style.setProperty("--pill-sweep", "linear-gradient(90deg," + sweep.join(",") + "," + sweep[0] + ")");
      fb.style.setProperty("--pill-dur", (LOOP / Math.max(st.speed, 0.01)) + "s");
      fb.classList.toggle("is-on", !!st.active);
      inner.style.opacity = st.active ? "1" : "0.6";
    }
    function setFallback(v) {
      fb.hidden = !v;
      canvas.style.visibility = v ? "hidden" : "";
      host.classList.toggle("pill--fb", v);
      if (v) paintFallback();
    }

    function frame(now) {
      raf = 0;
      if (!prog) return;
      var dt = Math.min((now - last) / 1000, 0.1);
      if (!(dt > 0)) dt = 0.016;
      last = now;
      if (!reduce) phase = (phase + dt * Math.max(st.speed, 0) * TAU / LOOP) % TAU;
      var ph = reduce ? 0 : phase;
      var target = st.active ? 1 : 0;
      on = reduce ? target : on + (target - on) * (1 - Math.exp(-dt * 6));
      if (Math.abs(target - on) < 0.002) on = target;
      if (colMoving) {
        var kk = reduce ? 1 : 1 - Math.exp(-dt * 5), far = 0;
        for (var i = 0; i < colCur.length; i++) {
          colCur[i] += (colTgt[i] - colCur[i]) * kk;
          far = Math.max(far, Math.abs(colTgt[i] - colCur[i]));
        }
        if (far < 0.004) { colCur.set(colTgt); colMoving = false; }
        gl.uniform3fv(uCol, colCur);
      }
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.uniform2f(uRes, pw, phh);
      gl.uniform1f(uPx, dpr);
      gl.uniform1f(uPh, ph);
      gl.uniform1f(uOn, on);
      gl.drawArrays(gl.TRIANGLES, 0, 3);

      // Etiqueta y puntos van con el mismo reloj.
      var live = !reduce && st.active;
      for (var d = 0; d < dots.length; d++) {
        var w = live ? 0.5 + 0.5 * Math.cos(ph * 8 + 0.95 - d * 0.95) : 1;
        dots[d].style.opacity = String(0.4 + 0.6 * w);
        dots[d].style.transform = live ? "translateY(" + (-0.035 * w * w).toFixed(4) + "em)" : "";
      }
      var g = live && st.shimmer ? ((ph / TAU) * 2) % 1 : 0;
      glint.style.backgroundPosition = (100 - Math.min(g * 1.6, 1) * 100).toFixed(2) + "% 0";
      inner.style.opacity = String(0.6 + 0.4 * on);

      if (visible && (live || on !== target || colMoving)) raf = requestAnimationFrame(frame);
    }
    function kick() {
      if (!raf && prog) { last = performance.now(); raf = requestAnimationFrame(frame); }
    }

    function size() {
      var w = host.clientWidth || 1, h = host.clientHeight || 1;
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      pw = Math.max(1, Math.round(w * dpr));
      phh = Math.max(1, Math.round(h * dpr));
      text.style.fontSize = (h * FONT) + "px";
      if (canvas.width !== pw || canvas.height !== phh) { canvas.width = pw; canvas.height = phh; }
      if (gl && prog) gl.viewport(0, 0, pw, phh);
      kick();
    }

    function set(next) {
      var colorsChanged = false, n;
      next = next || {};
      for (n in next) {
        if (n === "colors" && next.colors.join("|") !== st.colors.join("|")) colorsChanged = true;
        st[n] = next[n];
      }
      wordTxt.nodeValue = st.label;
      glint.textContent = st.label;
      glint.style.display = st.shimmer ? "" : "none";
      dotsEl.style.display = st.dots ? "" : "none";
      if (colorsChanged) { colTgt = resample(st.colors); colMoving = true; }
      if (!fb.hidden) paintFallback();
      kick();
    }

    size();
    if (!gl) {
      setFallback(true);
    } else {
      canvas.addEventListener("webglcontextlost", function (e) {
        e.preventDefault();
        cancelAnimationFrame(raf); raf = 0;
        prog = vs = fs = buf = null;
        setFallback(true);
      });
      canvas.addEventListener("webglcontextrestored", function () {
        if (build()) { setFallback(false); kick(); }
      });
      if (gl.isContextLost() || !build()) setFallback(true);
    }
    var ro = new ResizeObserver(size); ro.observe(host);
    var io = new IntersectionObserver(function (es) { visible = es[0].isIntersecting; if (visible) kick(); });
    io.observe(host);
    set({});

    return {
      set: set,
      usaFallback: function () { return !fb.hidden; },
      destroy: function () { cancelAnimationFrame(raf); ro.disconnect(); io.disconnect(); }
    };
  }

  window.createThinkingPill = createThinkingPill;
  window.PILL_DEFAULT_COLORS = DEFAULT_COLORS;
})();
