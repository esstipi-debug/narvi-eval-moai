/* La esfera de Gobernanza: muestra su estado con color y movimiento. Reemplaza al ASCII Voice Orb
   (de fransederr, en el historial de git desde 13e7a14), que a tamaño de cabecera se leía como
   ruido; el dueño eligió la esfera el 2026-11-22. El dibujo es CSS («.orb» en estilos.css): acá
   solo se marcan el estado y la gravedad, y se pasa el nivel de voz mientras escucha o habla.
   Estados: idle respira, listening late, thinking cambia de tono, speaking sigue la voz; con una
   alerta, la esfera toma el color de su gravedad. También vive acá el lector de nivel de audio. */
(function () {
  "use strict";
  var REDUCE = window.matchMedia("(prefers-reduced-motion: reduce)");

  function clamp01(v) { return Math.min(1, Math.max(0, v)); }

  // Convierte un flujo de micrófono (o un <audio> que suena) en un lector de nivel 0-1.
  function createAudioLevel(source, ctx) {
    var AC = window.AudioContext || window.webkitAudioContext;
    var ac = ctx || new AC();
    var analyser = ac.createAnalyser();
    analyser.fftSize = 1024;
    var buf = new Float32Array(analyser.fftSize);
    var isStream = typeof MediaStream !== "undefined" && source instanceof MediaStream;
    var node = isStream ? ac.createMediaStreamSource(source) : ac.createMediaElementSource(source);
    node.connect(analyser);
    if (!isStream) analyser.connect(ac.destination);
    if (ac.state === "suspended") ac.resume();
    return {
      get: function () {
        analyser.getFloatTimeDomainData(buf);
        var s = 0;
        for (var i = 0; i < buf.length; i++) s += buf[i] * buf[i];
        return clamp01((Math.sqrt(s / buf.length) - 0.008) * 7);
      },
      stop: function () {
        try { node.disconnect(); analyser.disconnect(); } catch (e) { /* ya estaba suelto */ }
        if (!ctx) ac.close();
      }
    };
  }

  /** @param {HTMLElement} root  @param {{state?: string, sev?: string|null, level?: function(): number}} opts */
  function createEsfera(root, opts) {
    var st = { state: "idle", sev: null, level: null }, raf = 0, k;
    for (k in opts) st[k] = opts[k];

    function latido() {
      root.style.setProperty("--nivel", clamp01(st.level() || 0).toFixed(3));
      raf = requestAnimationFrame(latido);
    }
    function pintar() {
      root.dataset.estado = st.state;
      if (st.sev) root.dataset.sev = st.sev;
      else delete root.dataset.sev;
      var conVoz = (st.state === "listening" || st.state === "speaking") && typeof st.level === "function" && !REDUCE.matches;
      if (conVoz && !raf) raf = requestAnimationFrame(latido);
      if (!conVoz && raf) { cancelAnimationFrame(raf); raf = 0; }
      if (!conVoz) root.style.setProperty("--nivel", "0");
    }
    function set(o) {
      for (var j in o) st[j] = o[j];
      pintar();
    }
    pintar();
    return { set: set, destroy: function () { if (raf) cancelAnimationFrame(raf); raf = 0; } };
  }

  window.createEsfera = createEsfera;
  window.createAudioLevel = createAudioLevel;
})();
