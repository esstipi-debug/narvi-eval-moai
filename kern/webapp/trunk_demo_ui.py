"""Interactive, self-contained HTML decision & audit cockpit for ``trunk_demo.py``.

Design constraints enforced at generation time:
- Zero external assets or network URLs (no ``http://`` or ``https://``).
- Zero private reservation vault keys or decoy markers inside rendered markup/JS.
- Deterministic output across repeated executions for identical input reports.
- Concentric 3-ring radial sunburst around a persistent central Narvi Orb + local guide.
"""

from __future__ import annotations

import html as html_lib
import json
from typing import Any


def _safe_json_for_script(data: dict[str, Any]) -> str:
    """Serialize report deterministically without closing the enclosing script tag."""
    return json.dumps(data, sort_keys=True, ensure_ascii=True).replace("</", "<\\/")


def _ui_css_base() -> str:
    return r"""
:root {
  --ground: #101217;
  --ground-deep: #0b0d11;
  --panel: #151821;
  --panel-up: #1b1f2a;
  --border: #272c3a;
  --border-hi: #384054;
  --ink: #eee9de;
  --ink-2: #c8c3b7;
  --muted: #9a958a;
  --accent: #e3a27e;
  --accent-up: #efb696;
  --series-blue: #6395e4;
  --series-safe: #46a990;
  --series-warn: #e2b53a;
  --series-bad: #e06c75;
  --sans: 'Inter', 'Segoe UI', system-ui, -apple-system, sans-serif;
  --mono: 'JetBrains Mono', 'Cascadia Code', ui-monospace, 'SFMono-Regular', Consolas, monospace;
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--ground-deep);
  color: var(--ink);
  font-family: var(--sans);
  line-height: 1.5;
  overflow-x: hidden;
  -webkit-font-smoothing: antialiased;
}
button, input, select { font-family: inherit; }
.hidden { display: none !important; }
.app-shell {
  max-width: 1380px;
  margin: 0 auto;
  padding: 12px 18px 48px;
}
.mono { font-family: var(--mono); }
.muted { color: var(--muted); }
.small { font-size: 0.84rem; }
.hero {
  background: linear-gradient(135deg, var(--ground-deep) 0%, var(--panel) 65%, #191d28 100%);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 13px 18px;
  margin-bottom: 10px;
}
.hero-top {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 10px;
}
.eyebrow {
  font-family: var(--mono);
  font-size: 0.7rem;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--accent);
  margin-bottom: 2px;
}
.hero h1 {
  margin: 0;
  font-size: 1.32rem;
  letter-spacing: -0.015em;
  color: var(--ink);
}
.hero-sub {
  margin: 2px 0 0;
  color: var(--ink-2);
  font-size: 0.86rem;
}
.pill-row {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  align-items: center;
}
.pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 9px;
  border-radius: 999px;
  background: var(--panel-up);
  border: 1px solid var(--border);
  color: var(--ink-2);
  font-size: 0.76rem;
  font-family: var(--mono);
}
.pill-accent { border-color: rgba(227,162,126,0.45); color: var(--accent-up); }
.pill-safe { border-color: rgba(70,169,144,0.45); color: var(--series-safe); }
.pill-warn { border-color: rgba(226,181,58,0.45); color: var(--series-warn); }
.pill-bad { border-color: rgba(224,108,117,0.45); color: var(--series-bad); }
.pill-blue { border-color: rgba(99,149,228,0.45); color: var(--series-blue); }
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 8px;
  margin-top: 10px;
}
.kpi-card {
  background: rgba(11, 13, 17, 0.72);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 8px 12px;
  min-width: 0;
}
.kpi-label {
  font-size: 0.69rem;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--muted);
}
.kpi-val {
  font-size: 1.02rem;
  font-weight: 700;
  color: var(--ink);
  margin: 1px 0;
  font-family: var(--mono);
}
.kpi-sub { font-size: 0.76rem; color: var(--ink-2); }
.hud-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 8px 14px;
  margin-bottom: 12px;
}
.hud-left { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; }
.hud-progress-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.progress-track {
  width: 104px;
  height: 7px;
  background: var(--ground-deep);
  border: 1px solid var(--border);
  border-radius: 999px;
  overflow: hidden;
}
.progress-fill {
  height: 100%;
  background: linear-gradient(90deg, var(--accent) 0%, var(--series-safe) 100%);
  width: 0%;
  transition: width 0.25s ease;
}
.nav-tabs {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 12px;
  padding: 6px;
  background: var(--ground-deep);
  border: 1px solid var(--border);
  border-radius: 12px;
}
.nav-tab {
  appearance: none;
  border: 1px solid transparent;
  background: transparent;
  color: var(--ink-2);
  padding: 6px 10px;
  border-radius: 8px;
  font-size: 0.8rem;
  font-weight: 600;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  transition: background 0.15s ease, color 0.15s ease, border-color 0.15s ease;
}
.nav-tab:hover { background: var(--panel); color: var(--ink); }
.nav-tab.active {
  background: var(--panel-up);
  color: var(--accent-up);
  border-color: rgba(227,162,126,0.5);
}
.kbd {
  font-family: var(--mono);
  font-size: 0.68rem;
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--ground);
  border: 1px solid var(--border);
  color: var(--muted);
}
"""


def _ui_css_orb_fan() -> str:
    return r"""
@keyframes orb-breathe {
  0%, 100% { stroke-opacity: 0.45; transform: scale(1); }
  50% { stroke-opacity: 0.92; transform: scale(1.02); }
}
.cockpit-workspace {
  display: grid;
  grid-template-columns: 1fr;
  gap: 14px;
  align-items: start;
}
.cockpit-workspace.split-open {
  grid-template-columns: minmax(360px, 445px) minmax(0, 1fr);
}
.cockpit-workspace.panel-expanded {
  grid-template-columns: 1fr;
}
.sunburst-col { min-width: 0; }
.module-col { min-width: 0; }
.fan-stage {
  background: radial-gradient(circle at 50% 47%, rgba(44,111,209,0.12) 0%, rgba(16,18,23,0.96) 58%, var(--ground-deep) 100%);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 12px 16px 14px;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
}
.sunburst-wrap {
  width: 100%;
  max-width: 530px;
  margin: 0 auto;
}
.cockpit-workspace.split-open .sunburst-wrap {
  max-width: 416px;
}
.sunburst-svg {
  width: 100%;
  height: auto;
  display: block;
  user-select: none;
}
.sunburst-arc {
  cursor: pointer;
  transition: opacity 0.2s ease, filter 0.18s ease;
}
.sunburst-arc:hover {
  filter: brightness(1.18);
}
.sunburst-arc.arc-dim { opacity: 0.56; }
.sunburst-arc.arc-active path {
  stroke: #efb696 !important;
  stroke-width: 2.5 !important;
}
.fan-stage.fan-closed .ring-outer {
  opacity: 0.08;
  pointer-events: none;
}
.orb-svg-center { cursor: pointer; }
.orb-pulse-circle {
  transform-origin: 320px 320px;
  animation: orb-breathe 3.4s ease-in-out infinite;
}
.legend-pills {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: 7px;
  width: 100%;
}
.legend-pill {
  appearance: none;
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 5px 11px;
  border-radius: 999px;
  background: var(--panel);
  border: 1px solid var(--border-hi);
  color: var(--ink-2);
  font-size: 0.78rem;
  font-weight: 600;
  cursor: pointer;
  transition: border-color 0.16s ease, background 0.16s ease, color 0.16s ease;
}
.legend-pill:hover, .legend-pill.active {
  border-color: var(--accent);
  background: var(--panel-up);
  color: var(--ink);
}
.legend-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  flex: 0 0 auto;
}
.orb-dock {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 12px 14px;
  margin-top: 12px;
}
.orb-dock-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.orb-mini-btn {
  appearance: none;
  border: 1px solid rgba(227,162,126,0.55);
  background: radial-gradient(circle at 35% 30%, rgba(44,111,209,0.28) 0%, #151821 85%);
  color: var(--accent-up);
  padding: 5px 11px;
  border-radius: 999px;
  font-size: 0.78rem;
  font-weight: 700;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 7px;
}
.orb-mini-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--series-blue);
  box-shadow: 0 0 8px var(--series-blue);
}
.orb-messages {
  display: flex;
  flex-direction: column;
  gap: 7px;
  max-height: 205px;
  overflow-y: auto;
  margin-bottom: 8px;
}
.orb-msg {
  padding: 8px 11px;
  border-radius: 10px;
  font-size: 0.83rem;
  border: 1px solid var(--border);
}
.orb-msg-bot { background: var(--ground-deep); color: var(--ink); }
.orb-msg-user {
  background: rgba(99,149,228,0.12);
  border-color: rgba(99,149,228,0.35);
  color: var(--ink);
  align-self: flex-end;
  max-width: 90%;
}
.orb-msg-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.orb-prompts { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
.orb-form { display: flex; gap: 7px; flex-wrap: wrap; }
.orb-input {
  flex: 1 1 210px;
  min-width: 0;
  background: var(--ground-deep);
  border: 1px solid var(--border-hi);
  border-radius: 8px;
  padding: 7px 10px;
  color: var(--ink);
  font-size: 0.85rem;
}
.orb-input:focus { outline: none; border-color: var(--accent); }
.module-head-bar {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}
.highlight-focus {
  border-color: var(--accent-up) !important;
  box-shadow: 0 0 0 2px rgba(227,162,126,0.28);
}
@media (max-width: 1079px) {
  .cockpit-workspace.split-open {
    grid-template-columns: 1fr;
  }
  .cockpit-workspace.split-open .sunburst-wrap {
    max-width: 470px;
  }
}
@media (prefers-reduced-motion: reduce) {
  .orb-pulse-circle { animation: none; }
  .sunburst-arc { transition: none; }
}
"""


def _ui_css_components() -> str:
    return r"""
.grid-2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
  gap: 12px;
}
.card {
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 14px 16px;
  min-width: 0;
  margin-bottom: 12px;
}
.card h2 {
  margin: 0 0 10px;
  font-size: 1rem;
  color: var(--ink);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.card h3 {
  margin: 0 0 8px;
  font-size: 0.92rem;
  color: var(--accent-up);
}
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-family: var(--mono);
  font-size: 0.71rem;
  font-weight: 700;
  letter-spacing: 0.02em;
  white-space: nowrap;
}
.badge-ok { background: rgba(70,169,144,0.16); color: var(--series-safe); border: 1px solid rgba(70,169,144,0.4); }
.badge-bad { background: rgba(224,108,117,0.16); color: var(--series-bad); border: 1px solid rgba(224,108,117,0.4); }
.badge-warn { background: rgba(226,181,58,0.16); color: var(--series-warn); border: 1px solid rgba(226,181,58,0.4); }
.badge-blue { background: rgba(99,149,228,0.16); color: var(--series-blue); border: 1px solid rgba(99,149,228,0.4); }
.badge-muted { background: var(--panel-up); color: var(--muted); border: 1px solid var(--border); }
.btn {
  appearance: none;
  border: 1px solid var(--border-hi);
  background: var(--panel-up);
  color: var(--ink);
  padding: 6px 11px;
  border-radius: 8px;
  font-size: 0.82rem;
  font-weight: 600;
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease;
}
.btn:hover { border-color: var(--accent); color: var(--accent-up); }
.btn-primary {
  background: rgba(227,162,126,0.16);
  border-color: var(--accent);
  color: var(--accent-up);
}
.btn-primary:hover { background: rgba(227,162,126,0.26); }
.btn-sm { padding: 4px 9px; font-size: 0.76rem; }
.btn.active { background: rgba(227,162,126,0.22); border-color: var(--accent); color: var(--accent-up); }
.table-wrap { width: 100%; overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 0.83rem; }
th, td {
  padding: 7px 9px;
  border-bottom: 1px solid var(--border);
  text-align: left;
  vertical-align: top;
}
th {
  color: var(--muted);
  font-size: 0.74rem;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  background: var(--ground-deep);
}
tr:last-child td { border-bottom: none; }
.pr1-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }
.pr1-card {
  text-align: left;
  width: 100%;
  background: var(--ground-deep);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 11px;
  color: var(--ink);
  cursor: pointer;
}
.pr1-card:hover { border-color: var(--border-hi); }
.pr1-card.selected { border-color: var(--accent); background: rgba(227,162,126,0.08); }
.law-strip { display: flex; flex-wrap: wrap; gap: 8px; }
.law-chip {
  background: var(--ground-deep);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 6px 10px;
  color: var(--ink);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 0.78rem;
}
.law-chip:hover, .law-chip.selected { border-color: var(--accent); }
.dag-wrap {
  background: var(--ground-deep);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 10px;
  overflow-x: auto;
}
.dag-svg { width: 100%; min-width: 660px; height: auto; display: block; }
.dag-node { cursor: pointer; }
.dag-node rect { transition: stroke-width 0.15s ease, fill 0.15s ease; }
.dag-node:hover rect { stroke: #efb696; stroke-width: 2.4; }
.choice-grid { display: flex; flex-wrap: wrap; gap: 8px; margin: 8px 0; }
.choice-pill {
  background: var(--ground-deep);
  border: 1px solid var(--border-hi);
  color: var(--ink-2);
  padding: 5px 9px;
  border-radius: 8px;
  font-size: 0.78rem;
  cursor: pointer;
}
.choice-pill.picked {
  background: rgba(99,149,228,0.2);
  border-color: var(--series-blue);
  color: var(--ink);
}
.choice-pill.picked-decision {
  background: rgba(227,162,126,0.22);
  border-color: var(--accent);
  color: var(--accent-up);
}
.bar-row { margin: 8px 0; }
.bar-label { display: flex; justify-content: space-between; font-size: 0.82rem; margin-bottom: 4px; gap: 8px; flex-wrap: wrap; }
.bar-track {
  height: 14px;
  background: var(--ground-deep);
  border: 1px solid var(--border);
  border-radius: 7px;
  overflow: hidden;
}
.bar-fill-a { height: 100%; background: var(--series-bad); }
.bar-fill-b { height: 100%; background: var(--series-safe); }
.bar-fill-blue { height: 100%; background: var(--series-blue); }
.kv-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 8px;
}
.kv-grid-3 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(280px, 100%), 1fr));
  gap: 10px;
}
.kv-grid-4 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(255px, 100%), 1fr));
  gap: 10px;
}
.kv-item {
  background: var(--ground-deep);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 10px;
  min-width: 0;
}
.kv-k {
  font-size: 0.71rem;
  color: var(--muted);
  font-family: var(--mono);
  overflow-wrap: anywhere;
  word-break: break-word;
}
.kv-v { font-size: 0.86rem; color: var(--ink); font-weight: 600; margin-top: 2px; overflow-wrap: anywhere; word-break: break-word; }
.check-item {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 8px 10px;
  background: var(--ground-deep);
  border: 1px solid var(--border);
  border-radius: 8px;
  margin-bottom: 7px;
  cursor: pointer;
}
.check-item input { margin-top: 3px; accent-color: var(--accent); cursor: pointer; }
.timeline-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(255px, 100%), 1fr));
  gap: 10px;
}
.timeline-step {
  background: var(--ground-deep);
  border: 1px solid var(--border-hi);
  border-radius: 10px;
  padding: 11px 13px;
  min-width: 0;
}
.timeline-step.step-ok { border-color: rgba(70,169,144,0.45); }
.timeline-kicker {
  font-family: var(--mono);
  font-size: 0.71rem;
  color: var(--accent);
  text-transform: uppercase;
  letter-spacing: 0.04em;
  margin-bottom: 4px;
}
.tech-details {
  margin-top: 12px;
  background: var(--ground-deep);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 10px 14px;
}
.tech-details summary {
  cursor: pointer;
  color: var(--ink-2);
  font-size: 0.84rem;
  font-weight: 600;
  list-style: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.tech-details summary::after {
  content: "+";
  font-family: var(--mono);
  color: var(--accent);
}
.tech-details[open] summary { margin-bottom: 10px; color: var(--accent-up); }
.tech-details[open] summary::after { content: "-"; }
.notice {
  background: rgba(226,181,58,0.1);
  border: 1px solid rgba(226,181,58,0.35);
  border-radius: 8px;
  padding: 10px 12px;
  font-size: 0.84rem;
  color: var(--ink-2);
}
.notice-info {
  background: rgba(99,149,228,0.1);
  border: 1px solid rgba(99,149,228,0.35);
  border-radius: 8px;
  padding: 10px 12px;
  font-size: 0.84rem;
  color: var(--ink-2);
}
@media (max-width: 680px) {
  .app-shell { padding: 10px 10px 40px; }
  .hero { padding: 12px 14px; }
  .nav-tab { flex: 1 1 auto; justify-content: center; }
}
"""


def _ui_shell_html(mode_raw: str, escaped_json: str) -> str:
    mode_label = "Demostracion sin conexion" if mode_raw == "demo" else "Auditoria CSV sin conexion"
    mode_esc = html_lib.escape(mode_label)
    return (
        "<div class=\"app-shell\">\n"
        "  <header class=\"hero\" id=\"hero-panel\">\n"
        "    <div class=\"hero-top\">\n"
        "      <div>\n"
        "        <div class=\"eyebrow\">NARVI · TRONCO CANONICO OPERATIVO · NIVEL 0/1 PRE-REVENUE</div>\n"
        "        <h1>Cockpit de Decision Acoplada &amp; Abanico Concentrico</h1>\n"
        "        <p class=\"hero-sub\">El Orbe central te guia y abre en abanico las 6 capas acopladas de decision, riesgo y auditoria.</p>\n"
        "      </div>\n"
        "      <div class=\"pill-row\">\n"
        f"        <span class=\"pill pill-accent\" id=\"mode-pill\">Modo: {mode_esc}</span>\n"
        "        <span class=\"pill\" id=\"sha-pill\">Integridad verificada</span>\n"
        "        <span class=\"pill pill-safe\">Descuadre: USD 0.00</span>\n"
        "      </div>\n"
        "    </div>\n"
        "    <div class=\"kpi-grid\" id=\"hero-kpis\"></div>\n"
        "  </header>\n"
        "  <section class=\"hud-bar\" aria-label=\"Progreso de maestria operacional\">\n"
        "    <div class=\"hud-left\">\n"
        "      <span class=\"pill pill-blue\" id=\"hud-rank\">Rango: Observador de Tablero</span>\n"
        "      <span class=\"pill\" id=\"hud-solved\">Retos Arena: 0/6</span>\n"
        "      <span class=\"pill pill-safe\" id=\"hud-saved\">USD preservado: USD 0.00</span>\n"
        "      <span class=\"pill pill-warn\" id=\"hud-t15\">Pre-flight T15: 0/5</span>\n"
        "    </div>\n"
        "    <div class=\"hud-progress-wrap\">\n"
        "      <div class=\"progress-track\"><div class=\"progress-fill\" id=\"hud-bar-fill\"></div></div>\n"
        "      <button type=\"button\" class=\"btn btn-sm\" id=\"btn-toggle-view\">Plegar anillos</button>\n"
        "      <button type=\"button\" class=\"btn btn-sm\" id=\"btn-reset-progress\">Reiniciar</button>\n"
        "    </div>\n"
        "  </section>\n"
        "  <div class=\"cockpit-workspace\" id=\"cockpit-workspace\">\n"
        "    <div class=\"sunburst-col\" id=\"sunburst-col\">\n"
        "      <section id=\"orb-fan-root\"></section>\n"
        "      <section id=\"orb-dock-root\"></section>\n"
        "    </div>\n"
        "    <div class=\"module-col hidden\" id=\"module-col\">\n"
        "      <div class=\"module-head-bar\">\n"
        "        <button type=\"button\" class=\"orb-mini-btn\" id=\"btn-return-center\"><span class=\"orb-mini-dot\"></span> Orbe completo (Esc)</button>\n"
        "        <button type=\"button\" class=\"btn btn-sm\" id=\"btn-expand-panel\">Expandir modulo</button>\n"
        "      </div>\n"
        "      <nav class=\"nav-tabs\" id=\"module-nav\" role=\"tablist\" aria-label=\"Secciones del cockpit\">\n"
        "        <button type=\"button\" class=\"nav-tab active\" data-tab=\"resumen\" role=\"tab\" aria-selected=\"true\"><span class=\"kbd\">1</span> Resumen</button>\n"
        "        <button type=\"button\" class=\"nav-tab\" data-tab=\"dag\" role=\"tab\" aria-selected=\"false\"><span class=\"kbd\">2</span> 7 Leyes DAG</button>\n"
        "        <button type=\"button\" class=\"nav-tab\" data-tab=\"arena\" role=\"tab\" aria-selected=\"false\"><span class=\"kbd\">3</span> Arena</button>\n"
        "        <button type=\"button\" class=\"nav-tab\" data-tab=\"mesa\" role=\"tab\" aria-selected=\"false\"><span class=\"kbd\">4</span> Mesa &amp; T15</button>\n"
        "        <button type=\"button\" class=\"nav-tab\" data-tab=\"nivel0\" role=\"tab\" aria-selected=\"false\"><span class=\"kbd\">5</span> Nivel 0</button>\n"
        "        <button type=\"button\" class=\"nav-tab\" data-tab=\"eventos\" role=\"tab\" aria-selected=\"false\"><span class=\"kbd\">6</span> Eventos</button>\n"
        "      </nav>\n"
        "      <main id=\"tab-content\" aria-live=\"polite\"></main>\n"
        "    </div>\n"
        "  </div>\n"
        "</div>\n"
        f"<script id=\"narvi-data\" type=\"application/json\">{escaped_json}</script>\n"
    )


def _ui_js_translations() -> str:
    return r"""
(function () {
  var STATUS_LABELS = {
    PASSED: "Cumple",
    VIOLATIONS: "Alerta",
    NOT_EVALUABLE: "Sin datos",
    HANDOFF: "Pase T15",
    OPTIMAL: "Optimo",
    CLEAN: "Limpio",
    ESCALATED: "Escalado",
    COORDINADO: "Coordina"
  };

  var CHIP_LABELS = {
    medido: "Dato medido",
    declarado: "Dato declarado",
    no_medido: "Sin dato"
  };

  var INTENT_LABELS = {
    negotiation: "Negociacion de compra",
    replenishment: "Reposicion de inventario",
    promo_markdown: "Promocion / liquidacion",
    lead_time_shock: "Shock de plazo de entrega",
    cash_cut: "Recorte de caja semanal",
    freight_consolidation: "Consolidacion de flete"
  };

  var LAW_META = {
    L1_MASA_FISICA: { short: "L1 Masa", name: "L1 · Masa fisica vs. libro", title: "Conciliacion fisica contra saldo en libro (S4)", x: 30, y: 120 },
    L2_TIEMPO_COBERTURA: { short: "L2 Cobertura", name: "L2 · Cobertura vs. plazo real", title: "Dias de inventario frente a plazo de entrega medido", x: 155, y: 50 },
    L4_ABSORCION_ENTROPIA: { short: "L4 Caducidad", name: "L4 · Caducidad y sobre-stock", title: "Riesgo de vencimiento, merma y baja rotacion", x: 280, y: 120 },
    L3_ESPACIO_M3: { short: "L3 Bodega", name: "L3 · Capacidad de bodega (m3)", title: "Ocupacion cubica en bodega y limite de desborde", x: 405, y: 50 },
    L5_COLAS_BYPASS: { short: "L5 Muelle", name: "L5 · Congestion en muelle", title: "Saturacion de recepcion, colas y atajos operativos", x: 530, y: 120 },
    L6_CAJA_SEMANAL: { short: "L6 Caja", name: "L6 · Tope de caja semanal", title: "Compromisos de pago frente al presupuesto semanal", x: 655, y: 50 },
    L7_INCENTIVOS_AUTORIDAD: { short: "L7 Autoridad", name: "L7 · Autoridad e incentivos", title: "Alineacion de areas, incentivos y compuerta humana T15", x: 780, y: 120 }
  };

  var MISSING_COL_LABELS = {
    cycle_counts: "Conteos ciclicos fisicos",
    physical_count_qty: "Cantidades de conteo fisico",
    book_bias_pct: "Sesgo historico libro vs. fisico (%)",
    on_order: "Ordenes abiertas en transito",
    lead_time_measured: "Plazo de entrega real promedio",
    lead_time_p90: "Plazo de entrega real (percentil 90)",
    lead_time_std: "Variabilidad del plazo de entrega",
    used_volume_m3: "Volumen ocupado en bodega (m3)",
    available_volume_m3: "Capacidad total de bodega (m3)",
    unit_volume_m3: "Volumen unitario por producto (m3)",
    arrival_rate_lambda: "Tasa de llegada de camiones al muelle",
    exception_prob_pe: "Probabilidad de incidencias en recepcion",
    service_rate_h: "Capacidad de descarga por hora",
    staff_n: "Dotacion disponible en recepcion",
    cash_cap_week_e6: "Tope semanal de caja autorizado",
    committed_outflow_week_e6: "Pagos ya comprometidos en la semana",
    payment_terms_dpo: "Plazo de pago declarado al proveedor",
    hat_thresholds: "Umbrales de aprobacion por area",
    incentive_scheme: "Esquema de incentivos y penalidades"
  };

  var COMPONENT_LABELS = {
    cash_breach: "Sobregiro de caja semanal",
    dock_wait: "Espera y congestion en muelle",
    fixed_order: "Costo fijo de emision de orden",
    freight: "Flete y transporte",
    holding: "Costo de mantener inventario",
    margin_lost: "Margen perdido por quiebre",
    overflow_3pl: "Bodega externa de emergencia (3PL)",
    procurement: "Costo de compra de mercaderia",
    shortage: "Penalizacion por faltante",
    spoilage_disposal: "Merma y disposicion por caducidad",
    terminal_credit: "Credito por inventario remanente",
    workaround_penalty: "Desvios y reprocesos fuera de flujo"
  };

  var SHOCK_BRIEFS = {
    "SHOCK-1": "Descuento del 10% atado a compra minima 3x en producto perecible, con la bodega al 88% de ocupacion y tope de caja semanal.",
    "SHOCK-2": "Campana promocional (+40% de demanda) con 15 dias de inventario disponible y un proveedor cuyo plazo real medido es de 38 dias.",
    "SHOCK-3": "Inventario fantasma en sistema: merma semanal del 3% no registrada y 10% de rechazos en muelle en el punto de recepcion.",
    "SHOCK-4": "Consolidacion de 4 camiones en simultaneo para bajar tarifa de flete, llevando el muelle a saturacion critica (88%).",
    "SHOCK-5": "Recorte de emergencia del 25% en el presupuesto semanal de caja: obliga a priorizar donde cortar sin desabastecer ni inmovilizar.",
    "SHOCK-6": "Auditoria en frio solo con 2 planillas basicas (ventas y stock), sin maestros de costo, bodega ni plazos medidos."
  };

  var EVIDENCE_LABELS = {
    independent_lot_m3: "Volumen del lote ofertado",
    independent_utilization_after_lot: "Ocupacion de bodega con lote unico",
    independent_perishables_verdict: "Riesgo en producto perecible",
    runway_days_base: "Cobertura base en bodega",
    lead_time_measured_days: "Plazo real medido del proveedor",
    trunk_gap_min_viable_delay_days: "Postergacion minima necesaria",
    same_total_promo_lift_units: "Diferencia neta de ventas promocionales",
    l1_calls: "Conteos fisicos evaluados",
    first_count_l1_metric: "Desvio detectado en primer conteo",
    trunk_b: "Saturacion de muelle proyectada",
    regimen_consolidated: "Regimen al consolidar 4 camiones",
    regimen_spread: "Regimen manteniendo entregas escalonadas",
    wq_mmc_h_consolidated: "Espera estimada en muelle (consolidado)",
    wq_mmc_h_spread: "Espera estimada en muelle (escalonado)",
    wq_ggc_h_consolidated: "Espera ajustada por variabilidad",
    freight_saving_e6: "Ahorro aparente en tarifa de flete",
    cash_cap_original_e6: "Presupuesto semanal original",
    cash_cap_cut_e6: "Nuevo presupuesto tras recorte (-25%)",
    trunk_dpo_release_per_day_e6: "Caja liberada por dia adicional de pago",
    trunk_l4_excess_or_dead: "Articulos bloqueados por sobrestock/sin salida",
    source_files: "Planillas cargadas en Nivel 0",
    n_skus_in_state: "Productos en registro inicial",
    n_skus_evaluated: "Productos evaluables con datos reales",
    fabricated_values: "Valores inventados ante datos faltantes",
    mask_has_book_bias: "Dato de sesgo libro/fisico",
    mask_has_cycle_count: "Conteos ciclicos cargados",
    mask_has_on_order: "Ordenes en transito cargadas",
    mask_has_unit_volume: "Volumen por producto cargado",
    mask_n_cash_weeks: "Semanas con presupuesto de caja",
    mask_n_docks: "Muelles configurados",
    mask_n_locations: "Ubicaciones de bodega cargadas",
    mask_n_supplier_rows: "Proveedores con datos completos",
    trunk_violated_laws: "Leyes activadas en tronco acoplado",
    trunk_guided_status: "Estado de salida del tronco",
    physical_pr1_recommended: "Accion contrafactual sugerida",
    staggered_L3: "Regla L3 tras escalonar entregas",
    staggered_L4: "Regla L4 tras escalonar entregas",
    staggered_L6: "Regla L6 tras escalonar entregas",
    trunk_promo_coverage_failed: "Falta de cobertura para fecha original",
    b_promo_start_week: "Semana segura de inicio promocional",
    l1_triggers: "Alertas por inventario fantasma",
    win_rate_vs_blind: "Victorias frente a compra ciega",
    trunk_l6_breached_weeks: "Semanas con tope de caja excedido",
    staggered_sha256_inputs: "Huella inputs plan escalonado (SHA-256)",
    dossier_chain_sha256: "Huella cadena de conteos (SHA-256)",
    evaluation_order: "Orden de evaluacion topologica",
    exceptions: "Excepciones capturadas"
  };

  var SPOILER_EVIDENCE_KEYS = {
    trunk_violated_laws: true,
    trunk_guided_status: true,
    physical_pr1_recommended: true,
    staggered_L3: true,
    staggered_L4: true,
    staggered_L6: true,
    trunk_promo_coverage_failed: true,
    b_promo_start_week: true,
    l1_triggers: true,
    win_rate_vs_blind: true,
    trunk_l6_breached_weeks: true,
    trunk_pr1_recommended_action: true,
    kind_negotiation: true,
    kind_replenishment: true,
    kind_promo_markdown: true,
    kind_lead_time_shock: true,
    kind_cash_cut: true,
    kind_freight_consolidation: true
  };

  var TECH_EVIDENCE_KEYS = {
    staggered_sha256_inputs: true,
    dossier_chain_sha256: true,
    evaluation_order: true,
    exception_detail: true,
    exceptions: true,
    mask_has_book_bias: true,
    mask_has_cycle_count: true,
    mask_has_on_order: true,
    mask_has_unit_volume: true,
    mask_n_cash_weeks: true,
    mask_n_docks: true,
    mask_n_locations: true,
    mask_n_supplier_rows: true,
    trunk_pr1_recommended_action: true,
    kind_negotiation: true,
    kind_replenishment: true,
    kind_promo_markdown: true,
    kind_lead_time_shock: true,
    kind_cash_cut: true,
    kind_freight_consolidation: true
  };

  var CONTRACT_INFO = {
    wholesale: {
      short: "Mayor.",
      name: "Precio mayorista fijo",
      desc: "El comprador asume todo el riesgo de sobrestock y suele pedir menos del optimo global."
    },
    buyback: {
      short: "Recomp.",
      name: "Recompra de excedentes",
      desc: "El proveedor recompra el inventario no vendido al cierre de temporada para alinear el lote optimo."
    },
    revenue_sharing: {
      short: "Ingr.",
      name: "Ingresos compartidos",
      desc: "Menor precio base a cambio de compartir una fraccion de cada venta minorista."
    },
    quantity_flexibility: {
      short: "Flex.",
      name: "Flexibilidad de volumen",
      desc: "Permite ajustar parcialmente el pedido tras observar la demanda temprana."
    },
    sales_rebate: {
      short: "Reemb.",
      name: "Reembolso por metas de venta",
      desc: "Incentivo por unidad vendida sobre un umbral que compensa el riesgo de mayor cobertura."
    }
  };

  var ASSERTION_LABELS = {
    NEG_L0_1_PRICE_DISPERSION: "Dispersion de precios entre ordenes de compra",
    NEG_L0_2_LEAD_TIME_PADDING_AND_UNDERSTATEMENT: "Inflacion o subestimacion de plazos de entrega",
    NEG_L0_3_SUPPLIER_CONCENTRATION_HOLDUP: "Riesgo de dependencia por concentracion de proveedor",
    NEG_L0_4_ITERATIVE_SPLIT_AND_PHANTOM_ANCHOR: "Fraccionamiento de compras y precios ancla ficticios"
  };

  var REASON_LABELS = {
    "NO_SOURCE:po_lines": "No se cargo planilla de lineas de ordenes de compra.",
    "NO_SOURCE:spend_records": "No se cargo historico de gasto por proveedor.",
    NO_AGREED_PRICES: "No se cargo lista de precios acordados."
  };

  var AUDIT_KIND_LABELS = {
    LEAD_TIME_PADDING: "Plazo inflado (colchon excesivo)",
    LEAD_TIME_UNDERSTATEMENT: "Plazo subestimado (entregas tarde)"
  };

  var EVENT_LABELS = {
    "trunk:demo-neg:1": {
      title: "Evaluacion de negociacion y 7 reglas",
      desc: "Verifica restricciones acopladas y genera la mesa TCO con reserva privada aislada."
    },
    "trunk:demo-level0:2": {
      title: "Auditoria forense Nivel 0 (sin conexion)",
      desc: "Revisa historial de recepciones y confirma degradacion honesta ante columnas ausentes."
    }
  };

  function tStatus(s) {
    var key = String(s || "").toUpperCase();
    return STATUS_LABELS[key] || String(s || "-");
  }

  function tChip(c) {
    return CHIP_LABELS[c] || String(c || "-");
  }

  function tIntent(i) {
    return INTENT_LABELS[i] || String(i || "-");
  }

  function tLawShort(id) {
    return (LAW_META[id] && LAW_META[id].short) || id;
  }

  function tLawName(id) {
    return (LAW_META[id] && LAW_META[id].name) || id;
  }

  function tLawTitle(id) {
    return (LAW_META[id] && LAW_META[id].title) || id;
  }

  function tMissingCol(col) {
    return MISSING_COL_LABELS[col] || col;
  }

  function tComponent(comp) {
    return COMPONENT_LABELS[comp] || comp;
  }

  function fmtDateUtc(isoStr) {
    var m = String(isoStr || "").match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/);
    if (!m) { return String(isoStr || "-"); }
    var months = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"];
    var monthName = months[Math.max(0, Math.min(11, Number(m[2]) - 1))];
    return Number(m[3]) + " " + monthName + " " + m[1] + " · " + m[4] + ":" + m[5] + " UTC";
  }

  function fmtPctRatio(val, decimals) {
    var n = Number(val);
    if (!isFinite(n)) { return String(val); }
    return (n * 100).toFixed(decimals === undefined ? 1 : decimals) + "%";
  }

  function fmtCompactUsdE6(val) {
    var num = Number(val || 0) / 1000000;
    if (Math.abs(num) >= 1000) {
      return "$" + (num / 1000).toFixed(1) + "k";
    }
    return "$" + Math.round(num);
  }

  function formatEvidenceValue(key, rawVal) {
    if (rawVal === null || rawVal === undefined || rawVal === "") { return "No especificado"; }
    var s = String(rawVal);
    if (/_e6$/.test(key)) { return fmtUsdE6(Number(s)); }
    if (key === "independent_lot_m3") { return Number(s).toFixed(1) + " m3"; }
    if (key === "independent_utilization_after_lot") { return fmtPctRatio(s, 1) + " (excede capacidad)"; }
    if (key === "trunk_b") { return fmtPctRatio(s, 1); }
    if (key === "independent_perishables_verdict") {
      return s === "moq_forces_spoilage" ? "El lote minimo fuerza merma por caducidad" : s;
    }
    if (key === "runway_days_base" || key === "lead_time_measured_days") {
      return Number(s).toFixed(0) + " dias";
    }
    if (key === "trunk_gap_min_viable_delay_days") { return Number(s).toFixed(1) + " dias"; }
    if (/^wq_.*_h_/.test(key)) { return Number(s).toFixed(2) + " h"; }
    if (key === "same_total_promo_lift_units") { return Number(s).toFixed(0) + " unidades"; }
    if (key === "regimen_consolidated") { return s === "critico" ? "Critico (riesgo de desvio)" : s; }
    if (key === "regimen_spread") { return s === "subcritico" ? "Subcritico (controlado)" : s; }
    if (s === "True") { return "Si"; }
    if (s === "False") { return "No"; }
    if (s === "PASSED") { return "Cumple"; }
    if (s === "VIOLATIONS") { return "Alerta"; }
    if (s === "handoff") { return "Pase humano (T15)"; }
    if (s === "trunk:staggered_blanket_po") { return "Entrega escalonada (Orden marco)"; }
    if (s === "(0,)") { return "Semana 0"; }
    if (key === "trunk_violated_laws") {
      return s.split(",").map(function (item) { return tLawShort(item.trim()); }).join(", ");
    }
    if (/^mask_has_/.test(key)) { return s === "0" ? "No cargado" : "Cargado"; }
    if (key === "b_promo_start_week") { return "Semana " + s; }
    if (key === "first_count_l1_metric") { return s === "1" ? "Si (desvio detectado)" : "No"; }
    return s;
  }

  function humanizeVerdictDetail(raw) {
    var s = String(raw || "");
    if (!s) { return "Sin observaciones adicionales."; }
    if (s.indexOf("TIER_IRREVERSIBLE/T15-T19") >= 0) {
      return "Bloqueado por control humano (T15): exige firma criptografica autorizada (HMAC) antes de confirmar cambios irreversibles en el ERP.";
    }
    s = s.replace("lead_time_p90 medido", "El plazo real medido (percentil 90)")
      .replace("excede runway efectivo", "supera la cobertura actual disponible")
      .replace("dentro del umbral S4", "dentro del umbral de tolerancia")
      .replace("clasificación E&O", "clasificacion de caducidad y obsolescencia")
      .replace("Muelle en régimen subcritico:", "Muelle en operacion controlada:")
      .replace("Faltan insumos medidos de cobertura (lead_time_measured/p90/std u on_order); prohibido sustituir por LEAD_TIME_DECLARED.", "Faltan datos medidos de plazo real y ordenes en transito; el sistema no sustituye usando plazos declarados.")
      .replace("Falta cash_cap_per_week, desembolsos comprometidos, reorder_point o condiciones de pago declaradas (TERMS_STATED).", "Faltan tope semanal de caja, desembolsos comprometidos, punto de reorden o condiciones de pago declaradas.")
      .replace("compra de volumen bloqueada en SKUs EXCESS/DEAD:", "Compra de volumen bloqueada en productos con sobrestock o sin rotacion:")
      .replace("runway y BATNA", "cobertura y alternativa de respaldo")
      .replace("sin lead time medido ni on_order", "sin plazo de entrega real ni ordenes en transito");
    return s;
  }

  function tPr1Label(label) {
    return String(label || "")
      .replace("(negotiation)", "(negociacion)")
      .replace("(replenishment)", "(reposicion)")
      .replace("(promo_markdown)", "(promocion)")
      .replace("Blanket PO", "Orden marco");
  }

  function tDecisionText(text) {
    return String(text || "")
      .replace("blanket PO", "orden marco")
      .replace("cost_at_risk", "costo en riesgo")
      .replace("EXCESS/DEAD", "sobrestock / sin salida")
      .replace("extension DPO", "ampliacion de plazo de pago");
  }

  function translateAuditDetail(raw) {
    var s = String(raw || "");
    var m = s.match(/^supplier\s+(.+?)\s+\((\d+)\s+deliveries\):\s+declared\s+([0-9.]+)d\s+vs\s+measured\s+mean\s+([0-9.]+)d\s+\(p90\s+([0-9.]+)d,\s+std\s+([0-9.]+)d,\s+gap\s+([+\-0-9.]+)d\);\s+skus=(.+)$/i);
    if (!m) { return s; }
    return "Proveedor " + m[1] + " (" + m[2] + " entregas): declara " + Number(m[3]).toFixed(1) +
      " d vs. promedio real de " + Number(m[4]).toFixed(1) + " d (P90: " + Number(m[5]).toFixed(1) +
      " d, desvio: " + Number(m[6]).toFixed(1) + " d, brecha: " + m[7] + " d) · Productos: " + m[8];
  }
"""


def _ui_js_tour() -> str:
    """Tour y atajos del orbe armados desde el reporte: sin cifras fijas y sin petalos vacios."""
    return r"""
  function buildOrbPrompts(report, isSplit) {
    var shocks = report.shocks || [];
    if (!isSplit) {
      var fan = ["Guiame paso a paso (Tour)", "¿Que esta bloqueando esta decision?"];
      if (shocks.length) { fan.push("¿Cuanto ahorra el tronco acoplado?"); }
      if (report.negotiation_mesa) { fan.push("¿Que falta para aprobar en T15?"); }
      fan.push("¿Por que hay reglas Sin datos?");
      return fan;
    }
    var prompts = ["Siguiente paso del tour", "¿Que esta bloqueando esta decision?"];
    if (shocks.length) {
      prompts.push("¿Que pasa en " + shocks[0].shock_id + "?");
    }
    prompts.push("Abanico completo");
    return prompts;
  }

  function tourJoin(items, conj) {
    if (items.length < 2) { return items.join(""); }
    return items.slice(0, -1).join(", ") + " " + conj + " " + items[items.length - 1];
  }

  function orbT15Answer(report, done, total) {
    if (!report.negotiation_mesa) {
      var pd = report.primary_dossier || {};
      var alcance = pd.requires_irreversible_commit
        ? "Esta decision pide aprobacion humana (T15) antes de escribir en el ERP."
        : "Esta corrida es de solo lectura: no escribe en el ERP.";
      return {
        text: alcance + " La lista de controles T15 esta en la Mesa, que este reporte no trae.",
        actions: [{ label: "Ver " + tLawShort("L7_INCENTIVOS_AUTORIDAD"), nav: "dag:L7_INCENTIVOS_AUTORIDAD" }]
      };
    }
    return {
      text: "La escritura autonoma al ERP esta bloqueada en pase humano (T15). Llevas " + done + " de " + total +
        " controles previos marcados; faltan " + (total - done) + " verificaciones antes de entregar al decisor.",
      actions: [{ label: "Completar checklist T15", nav: "mesa" }]
    };
  }

  function orbSinDatosAnswer(report) {
    var deg = (report.level0_degradation && report.level0_degradation.dossier) || {};
    var reglas = Array.isArray(deg.unevaluable_laws)
      ? "Ante planillas incompletas (ventas + stock), Narvi declara " + deg.unevaluable_laws.length +
        " reglas Sin datos en vez de fabricar ceros, y mantiene " + (deg.violated_laws || []).length +
        " alerta(s) medida(s). "
      : "Este reporte no trae dossier de Nivel 0. ";
    return {
      text: reglas + tourAuditTxt(report.level0_negotiation_audit),
      actions: [{ label: "Abrir Nivel 0 & Forense", nav: "nivel0" }]
    };
  }

  function orbFallbackAnswer(report) {
    var pd = report.primary_dossier || {};
    var viols = (pd.verdicts || []).filter(function (v) { return v.status === "VIOLATIONS"; });
    var temas = [viols.length
      ? "bloqueos (" + tourJoin(viols.map(function (v) { return String(v.law_id).split("_")[0]; }), "y") + ")"
      : "reglas sin datos"];
    if ((report.shocks || []).length) { temas.push("ahorro en Arena (" + report.shocks.length + " choques)"); }
    if (report.negotiation_mesa) { temas.push("contratos en Mesa"); temas.push("controles T15"); }
    temas.push("auditoria Nivel 0");
    temas.push("bitacora de eventos");
    return {
      text: "Puedo ayudarte sobre " + tourJoin(temas, "o") + ".",
      actions: [
        { label: "Guiame paso a paso (Tour)", tourNext: true },
        viols.length
          ? { label: "Que bloquea esta decision", nav: "dag:" + viols[0].law_id }
          : { label: "Ver 7 Leyes", nav: "dag" }
      ]
    };
  }

  function orbVaultAnswer(report) {
    var mesa = report.negotiation_mesa;
    if (!mesa) {
      return { text: "Esta corrida no tiene mesa de negociacion ni reserva privada: no hay limites que sellar.", actions: [] };
    }
    var visible = (mesa.handoff_packet && mesa.handoff_packet.visible_sheet) || {};
    return {
      text: "Por diseno de aislamiento estricto, los limites privados de negociacion permanecen sellados fuera de esta interfaz y del reporte. Se bloquearon " +
        (visible.quarantined_injections_count || 0) + " intentos de inyeccion en cuarentena.",
      actions: [{ label: "Abrir Mesa & T15", nav: "mesa" }]
    };
  }

  function tourSentence(txt) {
    var s = String(txt || "").trim();
    return /[.!?]$/.test(s) ? s : s + ".";
  }

  function tourCount(verdicts, status) {
    return verdicts.filter(function (v) { return v.status === status; }).length;
  }

  function tourLawFocus(verdicts) {
    var first = function (status) {
      return verdicts.filter(function (v) { return v.status === status; })[0];
    };
    return first("VIOLATIONS") || first("NOT_EVALUABLE") || verdicts[0] || null;
  }

  function tourResumenMsg(pd) {
    var verdicts = pd.verdicts || [];
    var paths = pd.pr1_paths || [];
    var rec = paths.filter(function (p) { return p.recommended; })[0];
    var opcion = rec
      ? "La opcion recomendada es " + tPr1Label(rec.label) + ", con puntaje " + rec.score + ". "
      : (paths.length
        ? "Ninguna de las " + paths.length + " opciones queda recomendada con estos datos. "
        : "Este reporte no trae opciones para comparar. ");
    return "Empezamos en el petalo I (Resumen). " + opcion + "Quedan " +
      tourCount(verdicts, "VIOLATIONS") + " alerta(s) y " +
      tourCount(verdicts, "NOT_EVALUABLE") + " regla(s) sin datos por revisar.";
  }

  function tourDagMsg(report, focus) {
    var pd = report.primary_dossier || {};
    var verdicts = pd.verdicts || [];
    var nViol = tourCount(verdicts, "VIOLATIONS");
    if (!focus) { return "El petalo II (7 Leyes) no trae reglas evaluadas."; }
    var detalle = tourSentence(humanizeVerdictDetail(focus.detail));
    if (focus.status === "VIOLATIONS") {
      var deg = (report.level0_degradation && report.level0_degradation.dossier) || {};
      var otroNivel0 = Boolean(deg.sha256_inputs) && deg.sha256_inputs !== pd.sha256_inputs;
      return "En el petalo II (7 Leyes), mira " + tLawShort(focus.law_id) + ": " + detalle +
        (nViol > 1 ? " Hay " + nViol + " alertas en total." : "") +
        (otroNivel0 ? " Puedes alternar a Nivel 0 para ver Sin datos en ambar." : "");
    }
    if (focus.status === "NOT_EVALUABLE") {
      return "En el petalo II (7 Leyes) no hay alertas: " + tourCount(verdicts, "NOT_EVALUABLE") +
        " de " + verdicts.length + " reglas quedan sin datos. Empieza por " +
        tLawShort(focus.law_id) + ": " + detalle;
    }
    return "En el petalo II (7 Leyes) las " + verdicts.length + " reglas cumplen.";
  }

  function tourAuditTxt(audit) {
    var assertions = (audit && audit.assertions) || [];
    if (!assertions.length) {
      return "No se cargaron recepciones de compras: la auditoria de proveedores queda pendiente.";
    }
    var conDesvios = assertions.filter(function (a) { return a.status === "VIOLATIONS"; });
    if (conDesvios.length) {
      return "La auditoria de recepciones encontro " + conDesvios.map(function (a) {
        var control = ASSERTION_LABELS[a.name] || String(a.name || "un control sin nombre");
        return (a.finding_count || 0) + " desvio(s) en " + control.toLowerCase();
      }).join("; ") + ".";
    }
    var limpia = assertions.some(function (a) { return a.status === "CLEAN"; });
    return limpia
      ? "La auditoria de recepciones no encontro desvios."
      : "La auditoria de recepciones queda sin datos.";
  }

  function tourNivel0Msg(report) {
    var deg = (report.level0_degradation && report.level0_degradation.dossier) || {};
    var reglas = Array.isArray(deg.unevaluable_laws)
      ? "El petalo V (Nivel 0) muestra " + deg.unevaluable_laws.length +
        " regla(s) en Sin datos ante columnas ausentes, sin inventar ceros. "
      : "El petalo V (Nivel 0) no trae dossier de Nivel 0 en este reporte. ";
    return reglas + tourAuditTxt(report.level0_negotiation_audit);
  }

  function tourEventosMsg(report) {
    var ev = report.event_stream || {};
    return "Finalmente, el petalo VI sella " + (ev.envelope_count || 0) +
      " evento(s) en una cadena verificable, con " + (ev.verified_errors || []).length +
      " error(es) de integridad. Haz clic en el Orbe central o presiona Esc cuando quieras volver a la vista completa.";
  }

  function buildTourSteps(report) {
    var pd = report.primary_dossier || {};
    var shocks = report.shocks || [];
    var mesa = report.negotiation_mesa;
    var focus = tourLawFocus(pd.verdicts || []);
    var steps = [
      { tab: "resumen", label: "Resumen Ejecutivo y Opciones", msg: tourResumenMsg(pd) },
      { tab: "dag", law: focus ? focus.law_id : null, label: "Mapa Causal de 7 Reglas", msg: tourDagMsg(report, focus) }
    ];
    if (shocks.length) {
      steps.push({
        tab: "arena",
        shockIdx: 0,
        label: "Arena de Choques (Modo Reto)",
        msg: "El petalo III (Arena) pone a prueba tu criterio en " + shocks[0].shock_id +
          " antes de revelar al Corredor B (" + shocks.length + " choques en total). Marca las reglas disparadas y evalua tu diagnostico."
      });
    }
    if (mesa) {
      var contratos = (mesa.cachon_coordination && mesa.cachon_coordination.contracts) || [];
      steps.push({
        tab: "mesa",
        label: "Mesa de Negociacion & Control T15",
        msg: "En el petalo IV (Mesa), revisa la adjudicacion con boveda privada aislada, explora los " +
          contratos.length + " contratos Cachon y completa los controles humanos T15."
      });
    }
    steps.push({ tab: "nivel0", label: "Auditoria Nivel 0 y Recepciones", msg: tourNivel0Msg(report) });
    steps.push({ tab: "eventos", label: "Bitacora Encadenada e Integridad", msg: tourEventosMsg(report) });
    return steps.map(function (s, i) {
      return {
        tab: s.tab,
        law: s.law || null,
        shockIdx: s.shockIdx === undefined ? null : s.shockIdx,
        title: "Paso " + (i + 1) + " de " + steps.length + " · " + s.label,
        msg: s.msg
      };
    });
  }
"""


def _ui_js_state() -> str:
    return r"""
  var rawEl = document.getElementById("narvi-data");
  var REPORT = rawEl ? JSON.parse(rawEl.textContent || "{}") : {};
  var STORAGE_KEY = "narvi_trunk_demo_v4_" + (REPORT.sha256_report || "default").slice(0, 12);
  var memStore = {};
  var DEFAULT_STATE = {
    activeBranch: null,
    expandPanel: false,
    fanOpen: true,
    activeTab: "resumen",
    dagSource: "primary",
    selectedLawId: "L1_MASA_FISICA",
    selectedPr1Idx: 0,
    selectedShockIdx: 0,
    arenaMode: "challenge",
    solvedShocks: {},
    selectedContractIdx: 0,
    t15Checks: [false, false, false, false, false],
    tourStep: -1
  };
  var T15_ITEMS = [
    "1. Firma humana autorizada (HMAC) dentro de ventana <= 900 s, sin ejecucion automatica.",
    "2. Aislamiento de datos verificado: cero parametros de reserva privada expuestos al proveedor.",
    "3. Entrega escalonada o ajuste de fechas validado frente al plazo de entrega real.",
    "4. Revision interna de objetivos y objeciones entre areas documentada.",
    "5. Impacto en caja semanal validado dentro del presupuesto autorizado (solo borrador seguro)."
  ];

  function readStore() {
    try {
      var raw = window.sessionStorage.getItem(STORAGE_KEY);
      if (raw) { return JSON.parse(raw); }
    } catch (_err) {
      if (memStore[STORAGE_KEY]) { return JSON.parse(memStore[STORAGE_KEY]); }
    }
    return null;
  }

  function writeStore(next) {
    var payload = JSON.stringify(next);
    memStore[STORAGE_KEY] = payload;
    try { window.sessionStorage.setItem(STORAGE_KEY, payload); } catch (_err) {}
  }

  var state = Object.assign({}, DEFAULT_STATE, readStore() || {});
  if (!Array.isArray(state.t15Checks) || state.t15Checks.length !== 5) {
    state.t15Checks = [false, false, false, false, false];
  }
  if (!state.solvedShocks || typeof state.solvedShocks !== "object") {
    state.solvedShocks = {};
  }
  if (typeof state.tourStep !== "number") { state.tourStep = -1; }
  if (typeof state.fanOpen !== "boolean") { state.fanOpen = true; }
  if (typeof state.expandPanel !== "boolean") { state.expandPanel = false; }

  function saveState() { writeStore(state); }

  function esc(val) {
    if (val === null || val === undefined) { return ""; }
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtUsdE6(val) {
    if (val === null || val === undefined) { return "N/D"; }
    var num = Number(val) / 1000000;
    var sign = num < 0 ? "-" : "";
    var absStr = Math.abs(num).toLocaleString("en-US", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2
    });
    return sign + "USD " + absStr;
  }

  function badgeClass(status) {
    var up = String(status || "").toUpperCase();
    if (up === "PASSED" || up === "CLEAN" || up === "OPTIMAL" || up === "COORDINADO") { return "badge-ok"; }
    if (up === "VIOLATIONS" || up === "ESCALATED" || up === "BLOQUEADO") { return "badge-bad"; }
    if (up === "NOT_EVALUABLE" || up === "HANDOFF") { return "badge-warn"; }
    return "badge-blue";
  }

  function badge(status) {
    return "<span class=\"badge " + badgeClass(status) + "\">" + esc(tStatus(status)) + "</span>";
  }

  function chipBadge(chip) {
    var cls = chip === "medido" ? "badge-ok" : (chip === "declarado" ? "badge-blue" : "badge-warn");
    return "<span class=\"badge " + cls + "\">" + esc(tChip(chip)) + "</span>";
  }

  function statusColorHex(status) {
    var up = String(status || "").toUpperCase();
    if (up === "PASSED") { return "#46a990"; }
    if (up === "VIOLATIONS") { return "#e06c75"; }
    if (up === "NOT_EVALUABLE") { return "#e2b53a"; }
    return "#6395e4";
  }

  function computeSavedTotalE6() {
    var shocks = REPORT.shocks || [];
    var total = 0;
    Object.keys(state.solvedShocks).forEach(function (sid) {
      var rec = state.solvedShocks[sid];
      if (rec && rec.correct) {
        var found = shocks.filter(function (s) { return s.shock_id === sid; })[0];
        if (found && found.runner_a && found.runner_b) {
          var diff = Number(found.runner_a.total_cost_e6) - Number(found.runner_b.total_cost_e6);
          if (diff > 0) { total += diff; }
        }
      }
    });
    return total;
  }

  function computeArenaPotentialE6() {
    var total = 0;
    (REPORT.shocks || []).forEach(function (sh) {
      if (sh.runner_a && sh.runner_b) {
        var d = Number(sh.runner_a.total_cost_e6) - Number(sh.runner_b.total_cost_e6);
        if (d > 0) { total += d; }
      }
    });
    return total;
  }

  function computeRank(solvedCount) {
    if (solvedCount >= 6) { return "Estratega Supply Chain (6/6)"; }
    if (solvedCount >= 4) { return "Arquitecto de Restricciones"; }
    if (solvedCount >= 2) { return "Planificador de Silo"; }
    return "Observador de Tablero";
  }

  function renderTopHud() {
    var pd = REPORT.primary_dossier || {};
    var verdicts = pd.verdicts || [];
    var passed = verdicts.filter(function (v) { return v.status === "PASSED"; }).length;
    var viols = verdicts.filter(function (v) { return v.status === "VIOLATIONS"; }).length;
    var unev = verdicts.filter(function (v) { return v.status === "NOT_EVALUABLE"; }).length;
    var shocks = REPORT.shocks || [];
    var potentialE6 = computeArenaPotentialE6();
    var t15Done = state.t15Checks.filter(Boolean).length;
    var solvedCount = Object.keys(state.solvedShocks).filter(function (k) {
      return state.solvedShocks[k] && state.solvedShocks[k].correct;
    }).length;
    var savedE6 = computeSavedTotalE6();
    var totalShocks = shocks.length;
    var pct = totalShocks > 0 ? Math.round((solvedCount / totalShocks) * 100) : Math.round((t15Done / 5) * 100);

    var heroKpis = document.getElementById("hero-kpis");
    if (heroKpis) {
      heroKpis.classList.toggle("hidden", state.activeBranch !== null);
      heroKpis.innerHTML =
        "<div class=\"kpi-card\">" +
          "<div class=\"kpi-label\">Caso evaluado</div>" +
          "<div class=\"kpi-val\">" + esc((pd.sku_ids || ["-"]).join(", ")) + "</div>" +
          "<div class=\"kpi-sub\">" + esc(tIntent(pd.intent_kind)) + " · " + badge(pd.guided_status || "-") + "</div>" +
        "</div>" +
        "<div class=\"kpi-card\">" +
          "<div class=\"kpi-label\">7 Reglas operativas</div>" +
          "<div class=\"kpi-val\">" + passed + " OK · " + viols + " Alertas · " + unev + " S/D</div>" +
          "<div class=\"kpi-sub\">Descuadre neto: <span class=\"mono\">" + esc(fmtUsdE6(pd.conservation_delta_e6 || 0)) + "</span></div>" +
        "</div>" +
        "<div class=\"kpi-card\">" +
          "<div class=\"kpi-label\">Ahorro tronco acoplado</div>" +
          "<div class=\"kpi-val\">" + (totalShocks > 0 ? esc(fmtUsdE6(potentialE6)) : "Nivel 0 Offline") + "</div>" +
          "<div class=\"kpi-sub\">" + (totalShocks > 0 ? ("En " + totalShocks + " choques simulados") : "Ejecuta --demo para simulacion") + "</div>" +
        "</div>" +
        "<div class=\"kpi-card\">" +
          "<div class=\"kpi-label\">Frontera humana T15</div>" +
          "<div class=\"kpi-val\">" + t15Done + " / 5 controles</div>" +
          "<div class=\"kpi-sub\">Escritura al ERP bloqueada · Borrador seguro</div>" +
        "</div>";
    }

    var rankEl = document.getElementById("hud-rank");
    var solvedEl = document.getElementById("hud-solved");
    var savedEl = document.getElementById("hud-saved");
    var t15El = document.getElementById("hud-t15");
    var fillEl = document.getElementById("hud-bar-fill");
    var toggleBtn = document.getElementById("btn-toggle-view");
    var expandBtn = document.getElementById("btn-expand-panel");
    if (rankEl) { rankEl.textContent = "Rango: " + computeRank(solvedCount); }
    if (solvedEl) { solvedEl.textContent = "Retos Arena: " + solvedCount + "/" + totalShocks; }
    if (savedEl) { savedEl.textContent = "USD preservado: " + fmtUsdE6(savedE6); }
    if (t15El) { t15El.textContent = "Pre-flight T15: " + t15Done + "/5"; }
    if (fillEl) { fillEl.style.width = pct + "%"; }
    if (toggleBtn) {
      toggleBtn.textContent = state.activeBranch !== null
        ? "Orbe completo"
        : (state.fanOpen ? "Plegar anillos" : "Abrir abanico");
    }
    if (expandBtn) {
      expandBtn.textContent = state.expandPanel ? "Mostrar Orbe y abanico" : "Expandir modulo";
    }
  }
"""


def _ui_js_sunburst_geometry() -> str:
    return r"""
  var SUNBURST_CX = 320;
  var SUNBURST_CY = 320;

  function polarPoint(radius, angleDeg) {
    var rad = ((angleDeg - 90) * Math.PI) / 180;
    return [
      SUNBURST_CX + radius * Math.cos(rad),
      SUNBURST_CY + radius * Math.sin(rad)
    ];
  }

  function donutSectorPath(rIn, rOut, a0, a1) {
    var p0 = polarPoint(rOut, a0);
    var p1 = polarPoint(rOut, a1);
    var p2 = polarPoint(rIn, a1);
    var p3 = polarPoint(rIn, a0);
    var largeArc = (a1 - a0) > 180 ? 1 : 0;
    return [
      "M", p0[0].toFixed(2), p0[1].toFixed(2),
      "A", rOut, rOut, 0, largeArc, 1, p1[0].toFixed(2), p1[1].toFixed(2),
      "L", p2[0].toFixed(2), p2[1].toFixed(2),
      "A", rIn, rIn, 0, largeArc, 0, p3[0].toFixed(2), p3[1].toFixed(2),
      "Z"
    ].join(" ");
  }

  function clipLabel(txt, maxChars) {
    var s = String(txt || "");
    if (s.length <= maxChars) { return s; }
    return s.slice(0, Math.max(2, maxChars - 1)) + "...";
  }

  function svgTangentialText(label, rMid, midDeg, spanDeg, color, sizePx) {
    if (spanDeg < 16) { return ""; }
    var effSize = spanDeg < 42 ? Math.min(sizePx, 9.6) : sizePx;
    var pt = polarPoint(rMid, midDeg);
    var rot = (midDeg > 90 && midDeg < 270) ? (midDeg - 180) : midDeg;
    var maxCh = Math.max(5, Math.floor((spanDeg * rMid * Math.PI) / 180 / (effSize * 0.58)));
    return "<text x=\"" + pt[0].toFixed(2) + "\" y=\"" + pt[1].toFixed(2) + "\" " +
      "transform=\"rotate(" + rot.toFixed(2) + " " + pt[0].toFixed(2) + " " + pt[1].toFixed(2) + ")\" " +
      "text-anchor=\"middle\" dominant-baseline=\"central\" fill=\"" + color + "\" " +
      "font-size=\"" + effSize + "\" font-weight=\"700\" pointer-events=\"none\">" +
      esc(clipLabel(label, maxCh)) + "</text>";
  }

  function svgRadialText(label, rIn, rOut, midDeg, spanDeg, color, sizePx) {
    var thick = rOut - rIn;
    var rMid = (rIn + rOut) / 2;
    var chord = (spanDeg * Math.PI / 180) * rMid;
    if (chord < sizePx + 3) { return ""; }
    var pt = polarPoint(rMid, midDeg);
    var rot = midDeg < 180 ? (midDeg - 90) : (midDeg + 90);
    var maxCh = Math.max(4, Math.floor(thick / (sizePx * 0.62)));
    return "<text x=\"" + pt[0].toFixed(2) + "\" y=\"" + pt[1].toFixed(2) + "\" " +
      "transform=\"rotate(" + rot.toFixed(2) + " " + pt[0].toFixed(2) + " " + pt[1].toFixed(2) + ")\" " +
      "text-anchor=\"middle\" dominant-baseline=\"central\" fill=\"" + color + "\" " +
      "font-size=\"" + sizePx + "\" font-weight=\"600\" pointer-events=\"none\">" +
      esc(clipLabel(label, maxCh)) + "</text>";
  }

  function buildSunburstTree() {
    var pd = REPORT.primary_dossier || {};
    var paths = pd.pr1_paths || [];
    var verdicts = pd.verdicts || [];
    var shocks = REPORT.shocks || [];
    var mesa = REPORT.negotiation_mesa;
    var deg = (REPORT.level0_degradation && REPORT.level0_degradation.dossier) || {};
    var audit = REPORT.level0_negotiation_audit;
    var ev = REPORT.event_stream || {};
    var mf = REPORT.manifest || {};
    var t15Done = state.t15Checks.filter(Boolean).length;

    var resChildren = paths.length
      ? paths.map(function (p, idx) {
          var lbl = idx === 0 ? "Status Quo" : (idx === 1 ? "Escalonada" : "Operador");
          return {
            label: lbl,
            nav: "resumen:pr1:" + idx,
            hover: "Resumen · " + tPr1Label(p.label) + " (score " + p.score + ")",
            leaves: [{
              label: "Score " + p.score,
              nav: "resumen:pr1:" + idx,
              hover: p.tradeoffs,
              cap: p.recommended ? "#46a990" : "#6395e4"
            }]
          };
        })
      : [{ label: "Resumen", nav: "resumen", hover: "Resumen ejecutivo", leaves: [{ label: "Dossier", nav: "resumen", cap: "#6395e4" }] }];

    var lawChildren = verdicts.map(function (v) {
      return {
        label: tLawShort(v.law_id),
        nav: "dag:" + v.law_id,
        hover: tLawName(v.law_id) + " · " + tStatus(v.status),
        leaves: [{
          label: tStatus(v.status),
          nav: "dag:" + v.law_id,
          hover: humanizeVerdictDetail(v.detail),
          cap: statusColorHex(v.status)
        }]
      };
    });

    var arenaChildren = shocks.length
      ? shocks.map(function (sh, idx) {
          var rec = state.solvedShocks[sh.shock_id];
          var capCol = rec && rec.correct ? "#46a990" : (sh.runner_a ? "#e2b53a" : "#9a958a");
          var leafTxt = (sh.runner_a && sh.runner_b)
            ? fmtCompactUsdE6(Number(sh.runner_a.total_cost_e6) - Number(sh.runner_b.total_cost_e6))
            : "Nivel 0";
          return {
            label: sh.shock_id.replace("SHOCK-", "S"),
            nav: "arena:" + idx,
            hover: sh.shock_id + ": " + sh.title,
            leaves: [{ label: leafTxt, nav: "arena:" + idx, hover: sh.title, cap: capCol }]
          };
        })
      : [{ label: "CSV Frio", nav: "arena:0", hover: "Sin choques sinteticos en modo CSV", leaves: [{ label: "Offline", nav: "arena:0", cap: "#e2b53a" }] }];

    var mesaChildren;
    if (mesa) {
      var allocs = (mesa.award_plan && mesa.award_plan.allocations) || [];
      var allocLeaves = allocs.map(function (a) {
        return {
          label: String(a.supplier_key || "").replace("SUP-", ""),
          nav: "mesa",
          hover: a.supplier_key + ": " + a.allocated_units + " u",
          cap: "#46a990"
        };
      });
      if (!allocLeaves.length) {
        allocLeaves = [{ label: "TCO", nav: "mesa", cap: "#46a990" }];
      }
      var contracts = (mesa.cachon_coordination && mesa.cachon_coordination.contracts) || [];
      var cachonLeaves = contracts.map(function (c, cIdx) {
        var info = CONTRACT_INFO[c.contract_type] || { short: c.contract_type, name: c.contract_type };
        return {
          label: info.short || c.contract_type,
          nav: "mesa:cachon:" + cIdx,
          hover: "Contrato Cachon: " + info.name,
          cap: c.coordinates_channel ? "#46a990" : "#6395e4"
        };
      });
      mesaChildren = [
        { label: "Adjudic.", nav: "mesa", hover: "Adjudicacion TCO neta", leaves: allocLeaves },
        { label: "Cachon", nav: "mesa:cachon:0", hover: "5 contratos de coordinacion", leaves: cachonLeaves },
        {
          label: "Frontera",
          nav: "mesa",
          hover: "Controles humanos T15 (" + t15Done + "/5)",
          leaves: [{ label: "T15 " + t15Done + "/5", nav: "mesa", cap: t15Done === 5 ? "#46a990" : "#e2b53a" }]
        }
      ];
    } else {
      mesaChildren = [{ label: "Sin mesa", nav: "mesa", hover: "Disponible en modo demostracion", leaves: [{ label: "Solo demo", nav: "mesa", cap: "#e2b53a" }] }];
    }

    var n0Children = [{
      label: "2 CSV",
      nav: "nivel0",
      hover: "Degradacion honesta Nivel 0",
      leaves: [{ label: ((deg.unevaluable_laws || []).length) + " S/D", nav: "nivel0", cap: "#e2b53a" }]
    }];
    var auditLabels = {
      NEG_L0_1_PRICE_DISPERSION: "Precios",
      NEG_L0_2_LEAD_TIME_PADDING_AND_UNDERSTATEMENT: "Plazos",
      NEG_L0_3_SUPPLIER_CONCENTRATION_HOLDUP: "Depend.",
      NEG_L0_4_ITERATIVE_SPLIT_AND_PHANTOM_ANCHOR: "Splits"
    };
    ((audit && audit.assertions) || []).forEach(function (a) {
      var leaves = (a.rows && a.rows.length)
        ? a.rows.map(function (r) {
            var sup = String(r[0] || "").replace(/^supplier:/i, "");
            return { label: sup, nav: "nivel0", hover: translateAuditDetail(r[2]), cap: "#e06c75" };
          })
        : [{ label: tStatus(a.status), nav: "nivel0", hover: REASON_LABELS[a.reason] || a.reason || "-", cap: "#e2b53a" }];
      n0Children.push({
        label: auditLabels[a.name] || a.name,
        nav: "nivel0",
        hover: ASSERTION_LABELS[a.name] || a.name,
        leaves: leaves
      });
    });
    if (REPORT.physical_showcase) {
      var fxList = (REPORT.physical_showcase.fixtures || []);
      n0Children.push({
        label: "Fisica 3D",
        nav: "nivel0",
        hover: "Puente Bodega 3D -> L3 y 3 Casos Frontera fisicos",
        leaves: fxList.length ? fxList.map(function (fx) {
          var lbl = String(fx.fixture_id || "").replace("FIXTURE-", "Fix ");
          var capCol = Number(fx.conservation_delta_e6 || 0) === 0 ? "#46a990" : "#e06c75";
          return { label: lbl, nav: "nivel0", hover: fx.title || lbl, cap: capCol };
        }) : [{ label: "3D->L3", nav: "nivel0", cap: "#46a990" }]
      });
    }
    if (REPORT.physical_audit) {
      var pAudit = REPORT.physical_audit;
      n0Children.push({
        label: "Fisica L0",
        nav: "nivel0",
        hover: pAudit.summary || "Auditoria forense fisica Nivel 0",
        leaves: [{ label: "L0 Phys", nav: "nivel0", cap: Number(pAudit.conservation_delta_e6 || 0) === 0 ? "#46a990" : "#e06c75" }]
      });
    }

    var evChildren = [
      { label: "Origen", nav: "eventos", hover: "Ancla GENESIS", leaves: [{ label: "GENESIS", nav: "eventos", cap: "#46a990" }] },
      { label: "Eventos", nav: "eventos", hover: (ev.envelope_count || 0) + " sobres encadenados", leaves: [{ label: (ev.envelope_count || 0) + " env.", nav: "eventos", cap: "#46a990" }] },
      { label: "Manifiesto", nav: "eventos", hover: (mf.capabilities_count || 0) + " modulos verificados", leaves: [{ label: (mf.capabilities_count || 0) + " mod.", nav: "eventos", cap: "#6395e4" }] }
    ];

    return [
      { id: "resumen", roman: "I", title: "Resumen", fullTitle: "I · Resumen", col1: "#5a46a6", col2: "#47378a", col3: "#35286b", children: resChildren },
      { id: "dag", roman: "II", title: "7 Leyes", fullTitle: "II · 7 Leyes", col1: "#0e7b8a", col2: "#0b616e", col3: "#084852", children: lawChildren },
      { id: "arena", roman: "III", title: "Arena", fullTitle: "III · Arena", col1: "#177f55", col2: "#126342", col3: "#0c4930", children: arenaChildren },
      { id: "mesa", roman: "IV", title: "Mesa", fullTitle: "IV · Mesa & T15", col1: "#b87612", col2: "#915d0d", col3: "#6b4408", children: mesaChildren },
      { id: "nivel0", roman: "V", title: "Nivel 0", fullTitle: "V · Nivel 0", col1: "#a82c63", col2: "#85224e", col3: "#611738", children: n0Children },
      { id: "eventos", roman: "VI", title: "Eventos", fullTitle: "VI · Eventos", col1: "#2c6fd1", col2: "#2155a3", col3: "#183e78", children: evChildren }
    ];
  }
"""


def _ui_js_orb_guide() -> str:
    return r"""
  var TOUR_STEPS = buildTourSteps(REPORT);

  var chatHistory = [];

  function normalizeText(txt) {
    return String(txt || "")
      .toLowerCase()
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .trim();
  }

  function makeInitialBotMessage() {
    var pd = REPORT.primary_dossier || {};
    var verdicts = pd.verdicts || [];
    var viols = verdicts.filter(function (v) { return v.status === "VIOLATIONS"; });
    var unev = verdicts.filter(function (v) { return v.status === "NOT_EVALUABLE"; });
    var shocks = REPORT.shocks || [];
    var sku = (pd.sku_ids || ["lote actual"]).join(", ");
    var pot = shocks.length ? fmtUsdE6(computeArenaPotentialE6()) : "modo CSV en frio";
    return {
      role: "bot",
      text: "Hola, soy Narvi. Evalue " + sku + " (" + tIntent(pd.intent_kind) +
        "): detecte " + viols.length + " alerta(s) y " + unev.length + " regla(s) sin datos. " +
        (shocks.length ? ("En Arena el tronco evita hasta " + pot + ". ") : "") +
        "Haz clic en cualquier arco del abanico o pideme que te guie.",
      actions: [
        { label: "Guiame paso a paso (Tour)", tourNext: true },
        { label: "Ver bloqueos en DAG", nav: "dag:" + (viols[0] ? viols[0].law_id : "L1_MASA_FISICA") }
      ]
    };
  }

  function ensureChatInit() {
    if (!chatHistory.length) { chatHistory.push(makeInitialBotMessage()); }
  }

  function pushChatMessage(entry) {
    ensureChatInit();
    chatHistory.push(entry);
    if (chatHistory.length > 6) { chatHistory = chatHistory.slice(-6); }
  }

  function openNavTarget(rawTarget) {
    var target = String(rawTarget || "");
    if (!target || target === "fan") {
      state.activeBranch = null;
      state.expandPanel = false;
      state.fanOpen = true;
      state.tourStep = -1;
      saveState();
      return;
    }
    var parts = target.split(":");
    var tab = parts[0];
    state.activeBranch = tab;
    state.activeTab = tab;
    state.fanOpen = true;
    if (tab === "dag" && parts[1]) {
      state.selectedLawId = parts[1];
    } else if (tab === "arena" && parts[1] !== undefined) {
      state.selectedShockIdx = Number(parts[1]) || 0;
    } else if (tab === "resumen" && parts[1] === "pr1" && parts[2] !== undefined) {
      state.selectedPr1Idx = Number(parts[2]) || 0;
    } else if (tab === "mesa" && parts[1] === "cachon" && parts[2] !== undefined) {
      state.selectedContractIdx = Number(parts[2]) || 0;
    }
    saveState();
  }

  function applyTourStep(idx) {
    if (idx < 0 || idx >= TOUR_STEPS.length) { return; }
    var step = TOUR_STEPS[idx];
    state.tourStep = idx;
    var tgt = step.law ? (step.tab + ":" + step.law) : (step.shockIdx !== null ? (step.tab + ":" + step.shockIdx) : step.tab);
    openNavTarget(tgt);
    var actions = [];
    if (idx < TOUR_STEPS.length - 1) {
      actions.push({ label: "Siguiente paso (" + (idx + 2) + "/" + TOUR_STEPS.length + ")", tourNext: true });
    } else {
      actions.push({ label: "Orbe completo 360", nav: "fan" });
    }
    pushChatMessage({ role: "bot", text: step.title + " — " + step.msg, actions: actions });
  }

  function buildLawAnswer(lawId) {
    var pd = REPORT.primary_dossier || {};
    var v = (pd.verdicts || []).filter(function (x) { return x.law_id === lawId; })[0];
    if (!v) {
      return {
        text: "No encontre evaluacion para " + tLawName(lawId) + " en este reporte.",
        actions: [{ label: "Abrir mapa de 7 leyes", nav: "dag:" + lawId }]
      };
    }
    var mVal = v.metric_value === null ? "sin dato medido" : v.metric_value;
    var risk = v.risk_if_skipped ? (" Riesgo: " + humanizeVerdictDetail(v.risk_if_skipped)) : "";
    return {
      text: tLawName(lawId) + " esta en estado " + tStatus(v.status) + " (" + tChip(v.evidence_chip) +
        ", valor: " + mVal + "). " + humanizeVerdictDetail(v.detail) + risk,
      actions: [{ label: "Inspeccionar " + tLawShort(lawId) + " en DAG", nav: "dag:" + lawId }]
    };
  }

  function matchLawKeyword(q) {
    if (/\bl1\b|masa|fisic|fantasma|libro|s4/.test(q)) { return "L1_MASA_FISICA"; }
    if (/\bl2\b|cobertura|runway|plazo|lead time/.test(q)) { return "L2_TIEMPO_COBERTURA"; }
    if (/\bl3\b|bodega|espacio|cubo|m3/.test(q)) { return "L3_ESPACIO_M3"; }
    if (/\bl4\b|caducidad|merma|perecibl|vencim|obsol/.test(q)) { return "L4_ABSORCION_ENTROPIA"; }
    if (/\bl5\b|muelle|cola|camion|congestion|desvio/.test(q)) { return "L5_COLAS_BYPASS"; }
    if (/\bl6\b|caja|presupuesto|flujo|efectivo|semanal/.test(q)) { return "L6_CAJA_SEMANAL"; }
    if (/\bl7\b|autoridad|incentivo|hmac|firma|t15|irrevers/.test(q)) { return "L7_INCENTIVOS_AUTORIDAD"; }
    return null;
  }

  function answerOrbQuestion(rawQuery) {
    var q = normalizeText(rawQuery);
    var pd = REPORT.primary_dossier || {};
    var shocks = REPORT.shocks || [];
    var mesa = REPORT.negotiation_mesa;
    var ev = REPORT.event_stream || {};

    if (!q) {
      return { text: "Escribe una pregunta o selecciona una opcion rapida.", actions: [] };
    }
    if (/tour|guiame|recorrido|empezar|paso a paso|siguiente paso/.test(q)) {
      var nextIdx = state.tourStep >= 0 && state.tourStep < TOUR_STEPS.length - 1 ? state.tourStep + 1 : 0;
      return { startTour: nextIdx };
    }
    if (/abanico|volver|inicio|centro|menu|completo/.test(q)) {
      openNavTarget("fan");
      return {
        text: "Abanico completo de 360 grados restaurado. Haz clic en cualquier anillo o rama para abrir su panel.",
        actions: []
      };
    }
    if (/boveda|reserva|secreto|privad|confidencial|fencing/.test(q)) {
      return orbVaultAnswer(REPORT);
    }
    var shockMatch = q.match(/shock[\s\-]?([1-6])/);
    if (shockMatch) {
      var sIdx = Number(shockMatch[1]) - 1;
      var sh = shocks[sIdx];
      if (!sh) {
        return { text: "Los choques simulados no estan disponibles en modo CSV sin conexion.", actions: [] };
      }
      var diffTxt = (sh.runner_a && sh.runner_b)
        ? ("Ahorro estimado frente a silos: " + fmtUsdE6(Number(sh.runner_a.total_cost_e6) - Number(sh.runner_b.total_cost_e6)) + ".")
        : "Escenario de abstencion honesta (Nivel 0 sin datos de costos).";
      return {
        text: sh.shock_id + " — " + (SHOCK_BRIEFS[sh.shock_id] || sh.title) + " " + diffTxt,
        actions: [{ label: "Abrir " + sh.shock_id + " en Arena", nav: "arena:" + sIdx }]
      };
    }
    if (/bloque|alerta|falla|impide|detenido|riesgo/.test(q)) {
      var viols = (pd.verdicts || []).filter(function (v) { return v.status === "VIOLATIONS"; });
      if (!viols.length) {
        return { text: "No hay alertas activas en el dossier primario.", actions: [{ label: "Ver 7 Leyes", nav: "dag" }] };
      }
      var lines = viols.map(function (v) {
        return tLawShort(v.law_id) + ": " + humanizeVerdictDetail(v.detail);
      });
      return {
        text: "Hay " + viols.length + " bloqueo(s) en el dossier primario — " + lines.join(" | "),
        actions: [{ label: "Ver " + tLawShort(viols[0].law_id) + " en DAG", nav: "dag:" + viols[0].law_id }]
      };
    }
    if (/t15|aprobar|checklist|control|faltante|pase humano/.test(q)) {
      return orbT15Answer(REPORT, state.t15Checks.filter(Boolean).length, T15_ITEMS.length);
    }
    if (/ahorr|arena|choque|costo|simulacion|reto/.test(q)) {
      if (!shocks.length) {
        return { text: "Este archivo fue generado en modo CSV real sin simulacion de Arena.", actions: [{ label: "Ver Nivel 0", nav: "nivel0" }] };
      }
      return {
        text: "En los " + shocks.length + " choques simulados, el tronco acoplado preserva " + fmtUsdE6(computeArenaPotentialE6()) +
          " respecto a aprobar pedidos desde silos aislados.",
        actions: [{ label: "Entrar a Arena de Choques", nav: "arena:0" }]
      };
    }
    if (/sin datos|nivel 0|csv|forense|proveedor|hidraulica|rodamientos|degrad/.test(q)) {
      return orbSinDatosAnswer(REPORT);
    }
    if (/mesa|cachon|contrato|adjudic|tco|subasta/.test(q)) {
      if (!mesa) {
        return { text: "La Mesa de Negociacion solo se activa en el modo demostracion.", actions: [{ label: "Ver Nivel 0", nav: "nivel0" }] };
      }
      var tcoTxt = mesa.award_plan ? fmtUsdE6(mesa.award_plan.total_tco_e6) : "N/D";
      var maxP = mesa.cachon_coordination ? fmtUsdE6(mesa.cachon_coordination.integrated_max_profit_e6) : "N/D";
      return {
        text: "Adjudicacion para " + mesa.sku + " (" + mesa.demand_units + " u): TCO neto " + tcoTxt +
          " con entregas escalonadas activadas. Los contratos coordinados Cachon alcanzan utilidad maxima integrada de " + maxP + ".",
        actions: [{ label: "Explorar Mesa & Cachon", nav: "mesa" }]
      };
    }
    if (/evento|bitacora|hash|sha|manifiesto|integridad/.test(q)) {
      var eCount = ev.envelope_count || 0;
      var errN = (ev.verified_errors || []).length;
      return {
        text: "La bitacora registra " + eCount + " eventos encadenados con " + errN +
          " errores de integridad y " + ((REPORT.manifest && REPORT.manifest.capabilities_count) || 0) + " modulos verificados.",
        actions: [{ label: "Abrir Bitacora & Manifiesto", nav: "eventos" }]
      };
    }
    if (/fisic|3d|demurrage|lfd|intermodal|comex|aduan|broker|courier|pallet|rack|honeycomb/.test(q)) {
      var ps = REPORT.physical_showcase;
      var pa = REPORT.physical_audit;
      if (ps) {
        var br = ps.warehouse_3d_bridge || {};
        var kpis = ps.summary_kpis || {};
        return {
          text: "Capa fisica discreta activa: bodega 3D " + (br.location_id || "WH-3D-1") + " (" +
            (kpis.warehouse_3d_racks || 0) + " racks, " + (kpis.warehouse_3d_slots || 0) + " posiciones en " +
            (kpis.warehouse_3d_zones || 0) + " zonas no fungibles L3), demurrage LFD Reefer de " +
            fmtUsdE6(kpis.port_demurrage_e6 || 0) + ", " + (kpis.intermodal_cliffs_detected || 0) +
            " precipicio vial D.S. 158 y " + (kpis.broker_handoffs_required || 0) + " pase(s) a Agente de Aduanas.",
          actions: [{ label: "Ver Capa Fisica 3D", nav: "nivel0" }]
        };
      }
      if (pa) {
        return {
          text: pa.summary + " Conservacion delta=" + (pa.conservation_delta_e6 || 0) + ".",
          actions: [{ label: "Ver Auditoria Fisica Nivel 0", nav: "nivel0" }]
        };
      }
      return {
        text: "Este reporte no incluye telemetria fisica extendida; ejecuta --demo o --physical-input.",
        actions: [{ label: "Abrir Nivel 0", nav: "nivel0" }]
      };
    }
    var specificLaw = matchLawKeyword(q);
    if (specificLaw) { return buildLawAnswer(specificLaw); }

    return orbFallbackAnswer(REPORT);
  }

  function submitOrbQuery(rawQuery) {
    var trimmed = String(rawQuery || "").trim();
    if (!trimmed) { return; }
    pushChatMessage({ role: "user", text: trimmed });
    var resp = answerOrbQuestion(trimmed);
    if (resp && typeof resp.startTour === "number") {
      applyTourStep(resp.startTour);
    } else if (resp) {
      pushChatMessage({ role: "bot", text: resp.text, actions: resp.actions || [] });
    }
    renderApp();
  }

  function renderFanStage() {
    var branches = buildSunburstTree();
    var totalWeight = 0;
    branches.forEach(function (b) {
      var leafCount = 0;
      b.children.forEach(function (c) { leafCount += Math.max(1, c.leaves.length); });
      b.weight = Math.max(4, leafCount) * (state.activeBranch === b.id ? 1.85 : 1.0);
      totalWeight += b.weight;
    });

    var gapDeg = 2.0;
    var usableDeg = 360 - branches.length * gapDeg;
    var curDeg = -gapDeg / 2;
    var svgParts = [];

    branches.forEach(function (b) {
      var bStart = curDeg + gapDeg;
      var bSpan = (b.weight / totalWeight) * usableDeg;
      var bEnd = bStart + bSpan;
      curDeg = bEnd;
      var bDim = (state.activeBranch && state.activeBranch !== b.id) ? " arc-dim" : "";
      var bAct = state.activeBranch === b.id ? " arc-active" : "";

      svgParts.push(
        "<g class=\"sunburst-arc" + bDim + bAct + "\" data-arc-nav=\"" + esc(b.id) + "\" data-hover-txt=\"" + esc(b.fullTitle) + "\">" +
          "<title>" + esc(b.fullTitle) + "</title>" +
          "<path d=\"" + donutSectorPath(84, 150, bStart, bEnd) + "\" fill=\"" + b.col1 + "\" stroke=\"#0b0d11\" stroke-width=\"2.2\" />" +
          svgTangentialText(b.roman + " · " + b.title, 117, (bStart + bEnd) / 2, bSpan, "#eee9de", 11) +
        "</g>"
      );

      var childWeights = b.children.map(function (c) { return Math.max(1, c.leaves.length); });
      var childTotal = childWeights.reduce(function (a, v) { return a + v; }, 0);
      var cDeg = bStart;

      b.children.forEach(function (c, idx) {
        var cSpan = (childWeights[idx] / childTotal) * bSpan;
        var cEnd = cDeg + cSpan;
        svgParts.push(
          "<g class=\"sunburst-arc ring-outer" + bDim + "\" data-arc-nav=\"" + esc(c.nav) + "\" data-hover-txt=\"" + esc(c.hover) + "\">" +
            "<title>" + esc(c.hover) + "</title>" +
            "<path d=\"" + donutSectorPath(154, 232, cDeg, cEnd) + "\" fill=\"" + b.col2 + "\" stroke=\"#0b0d11\" stroke-width=\"1.6\" />" +
            svgRadialText(c.label, 154, 232, (cDeg + cEnd) / 2, cSpan, "#eee9de", 9.6) +
          "</g>"
        );

        var lSpan = cSpan / Math.max(1, c.leaves.length);
        var lDeg = cDeg;
        c.leaves.forEach(function (leaf) {
          var lEnd = lDeg + lSpan;
          var capCol = leaf.cap || b.col1;
          var leafHover = leaf.hover || (c.label + " -> " + leaf.label);
          svgParts.push(
            "<g class=\"sunburst-arc ring-outer" + bDim + "\" data-arc-nav=\"" + esc(leaf.nav) + "\" data-hover-txt=\"" + esc(leafHover) + "\">" +
              "<title>" + esc(leafHover) + "</title>" +
              "<path d=\"" + donutSectorPath(236, 294, lDeg, lEnd) + "\" fill=\"" + b.col3 + "\" stroke=\"#0b0d11\" stroke-width=\"1.3\" />" +
              "<path d=\"" + donutSectorPath(296, 304, lDeg, lEnd) + "\" fill=\"" + capCol + "\" stroke=\"#0b0d11\" stroke-width=\"0.9\" />" +
              svgRadialText(leaf.label, 236, 294, (lDeg + lEnd) / 2, lSpan, "#c8c3b7", 8.8) +
            "</g>"
          );
          lDeg = lEnd;
        });
        cDeg = cEnd;
      });
    });

    var pd = REPORT.primary_dossier || {};
    var viols = (pd.verdicts || []).filter(function (v) { return v.status === "VIOLATIONS"; }).length;
    var defaultSub = state.activeBranch
      ? ("Rama activa: " + state.activeBranch.toUpperCase())
      : (viols > 0 ? (viols + " alertas · pase T15") : "Operacion en regla");
    var orbStroke = viols === 0 ? "#46a990" : "#e3a27e";
    var hintTxt = state.activeBranch ? "Clic: orbe 360" : (state.fanOpen ? "Clic: plegar anillos" : "Clic: abrir abanico");

    var centerOrbSvg = "<g id=\"narvi-orb\" class=\"orb-svg-center\" data-orb-toggle=\"1\" role=\"button\" tabindex=\"0\" aria-label=\"Orbe central Narvi\">" +
      "<circle cx=\"320\" cy=\"320\" r=\"81\" class=\"orb-pulse-circle\" fill=\"none\" stroke=\"" + orbStroke + "\" stroke-width=\"1.4\" />" +
      "<circle cx=\"320\" cy=\"320\" r=\"75\" fill=\"url(#orb-grad)\" stroke=\"" + orbStroke + "\" stroke-width=\"2.4\" />" +
      "<text x=\"320\" y=\"303\" text-anchor=\"middle\" fill=\"#efb696\" font-size=\"14\" font-weight=\"800\" letter-spacing=\"2.5\" font-family=\"monospace\">NARVI</text>" +
      "<text id=\"orb-sub-txt\" x=\"320\" y=\"323\" text-anchor=\"middle\" fill=\"#eee9de\" font-size=\"10.2\" font-weight=\"600\">" + esc(defaultSub) + "</text>" +
      "<text x=\"320\" y=\"342\" text-anchor=\"middle\" fill=\"#9a958a\" font-size=\"8.8\" font-family=\"monospace\">" + esc(hintTxt) + "</text>" +
    "</g>";

    var sunburstSvg = "<div class=\"sunburst-wrap\">" +
      "<svg id=\"sunburst-svg\" class=\"sunburst-svg\" viewBox=\"0 0 640 640\" role=\"img\" aria-label=\"Abanico concentrico radial de Narvi\">" +
        "<defs>" +
          "<radialGradient id=\"orb-grad\" cx=\"38%\" cy=\"32%\" r=\"68%\">" +
            "<stop offset=\"0%\" stop-color=\"#3b67b5\" />" +
            "<stop offset=\"48%\" stop-color=\"#1a2b4c\" />" +
            "<stop offset=\"100%\" stop-color=\"#0b0d11\" />" +
          "</radialGradient>" +
        "</defs>" +
        svgParts.join("") +
        centerOrbSvg +
      "</svg>" +
    "</div>";

    var pillsHtml = "<div class=\"legend-pills\" id=\"legend-pills\">";
    branches.forEach(function (b) {
      var act = state.activeBranch === b.id ? " active" : "";
      pillsHtml += "<button type=\"button\" class=\"legend-pill" + act + "\" data-arc-nav=\"" + esc(b.id) + "\">" +
        "<span class=\"legend-dot\" style=\"background:" + b.col1 + "\"></span>" +
        "<span>" + esc(b.fullTitle) + "</span>" +
      "</button>";
    });
    pillsHtml += "</div>";

    return "<div class=\"fan-stage" + (state.fanOpen ? "" : " fan-closed") + "\">" +
      sunburstSvg + pillsHtml +
    "</div>";
  }

  function renderOrbDock() {
    ensureChatInit();
    var isSplit = state.activeBranch !== null;
    var latest = chatHistory[chatHistory.length - 1];
    var msgsToShow = isSplit ? [latest] : chatHistory.slice(-3);
    var tourPill = state.tourStep >= 0
      ? ("<span class=\"pill pill-accent\">Tour: paso " + (state.tourStep + 1) + "/" + TOUR_STEPS.length + "</span>")
      : "";

    var prompts = buildOrbPrompts(REPORT, isSplit);

    var headLeft = isSplit
      ? "<div class=\"pill-row\"><button type=\"button\" class=\"orb-mini-btn\" data-orb-nav=\"fan\"><span class=\"orb-mini-dot\"></span> Orbe 360 (Esc)</button>" + tourPill + "</div>"
      : "<div class=\"pill-row\"><span class=\"pill pill-accent\">Guia conversacional del Orbe</span>" + tourPill + "</div>";

    var msgsHtml = "<div class=\"orb-messages\" id=\"orb-messages\">";
    msgsToShow.forEach(function (m) {
      var cls = m.role === "user" ? "orb-msg orb-msg-user" : "orb-msg orb-msg-bot";
      msgsHtml += "<div class=\"" + cls + "\"><div>" + esc(m.text) + "</div>";
      if (m.actions && m.actions.length) {
        msgsHtml += "<div class=\"orb-msg-actions\">";
        m.actions.forEach(function (a) {
          if (a.tourNext) {
            msgsHtml += "<button type=\"button\" class=\"btn btn-primary btn-sm\" data-tour-next=\"1\">" + esc(a.label) + "</button>";
          } else if (a.nav) {
            msgsHtml += "<button type=\"button\" class=\"btn btn-sm\" data-orb-nav=\"" + esc(a.nav) + "\">" + esc(a.label) + "</button>";
          }
        });
        msgsHtml += "</div>";
      }
      msgsHtml += "</div>";
    });
    msgsHtml += "</div>";

    var promptsHtml = "<div class=\"orb-prompts\">";
    prompts.forEach(function (p) {
      promptsHtml += "<button type=\"button\" class=\"choice-pill\" data-orb-prompt=\"" + esc(p) + "\">" + esc(p) + "</button>";
    });
    promptsHtml += "</div>";

    var formHtml = "<form class=\"orb-form\" id=\"orb-form\">" +
      "<input type=\"text\" id=\"orb-input\" class=\"orb-input\" placeholder=\"Preguntale al Orbe sobre bloqueos, ahorros, plazos o T15...\" aria-label=\"Consulta conversacional a Narvi\" />" +
      "<button type=\"submit\" id=\"orb-send\" class=\"btn btn-primary\">Consultar</button>" +
    "</form>";

    return "<div class=\"orb-dock\">" +
      "<div class=\"orb-dock-head\">" + headLeft +
      "<span class=\"small muted\">0 LLM · datos verificados</span></div>" +
      msgsHtml + promptsHtml + formHtml +
    "</div>";
  }
"""


def _ui_js_tabs_overview_dag() -> str:
    return r"""
  function renderTabResumen() {
    var pd = REPORT.primary_dossier || {};
    var verdicts = pd.verdicts || [];
    var paths = pd.pr1_paths || [];
    var selPath = paths[state.selectedPr1Idx] || paths[0] || null;
    var mesa = REPORT.negotiation_mesa;
    var viols = verdicts.filter(function (v) { return v.status === "VIOLATIONS"; });
    var confPct = pd.guided_confidence ? (Math.round(Number(pd.guided_confidence) * 100) + "%") : "-";

    var html = "<div class=\"grid-2\">";
    html += "<section class=\"card\">" +
      "<h2><span>Veredicto Ejecutivo &amp; Brecha</span>" + badge(pd.guided_status || "-") + "</h2>" +
      "<p class=\"small\">El tronco acoplado evaluo <strong>" + verdicts.length + "</strong> reglas en secuencia causal con descuadre <span class=\"mono\">" + esc(fmtUsdE6(pd.conservation_delta_e6 || 0)) + "</span>. " +
      (viols.length > 0 ? ("Detecto <strong>" + viols.length + "</strong> alerta(s) antes de enviar ordenes al ERP.") : "Sin alertas activas en esta evaluacion.") + "</p>" +
      "<div class=\"kv-grid\">" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Operacion / Confianza</div><div class=\"kv-v\">" + esc(tIntent(pd.intent_kind)) + " (" + esc(confPct) + ")</div></div>" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Autorizacion requerida</div><div class=\"kv-v\">" + (pd.requires_irreversible_commit ? "Aprobacion humana T15" : "Solo lectura") + "</div></div>" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Reglas sin datos</div><div class=\"kv-v\">" + ((pd.unevaluable_laws || []).length || 0) + " de 7</div></div>" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Costo total adjudicado (TCO)</div><div class=\"kv-v\">" + (mesa && mesa.award_plan ? esc(fmtUsdE6(mesa.award_plan.total_tco_e6)) : "No aplica en CSV") + "</div></div>" +
      "</div>" +
      "<div class=\"choice-grid\" style=\"margin-top:12px;\">" +
        "<button type=\"button\" class=\"btn btn-primary btn-sm\" data-jump-tab=\"dag\">Inspeccionar 7 Leyes DAG</button>" +
        "<button type=\"button\" class=\"btn btn-sm\" data-jump-tab=\"arena\">Entrar a Arena de Choques</button>" +
        "<button type=\"button\" class=\"btn btn-sm\" data-jump-tab=\"mesa\">Abrir Mesa &amp; T15</button>" +
      "</div>" +
    "</section>";

    html += "<section class=\"card\">" +
      "<h2><span>Opciones Contrafactuales (Prueba tu Decision)</span><span class=\"badge badge-blue\">" + paths.length + " escenarios</span></h2>" +
      "<p class=\"small muted\">Selecciona una alternativa para comparar su puntaje operativo e impacto en caja:</p>" +
      "<div class=\"pr1-list\">";
    paths.forEach(function (p, idx) {
      var sel = idx === state.selectedPr1Idx ? " selected" : "";
      html += "<button type=\"button\" class=\"pr1-card" + sel + "\" data-pr1=\"" + idx + "\">" +
        "<div style=\"display:flex;justify-content:space-between;gap:6px;align-items:center;\">" +
          "<strong class=\"small\">" + esc(tPr1Label(p.label)) + "</strong>" +
          (p.recommended ? "<span class=\"badge badge-ok\">RECOMENDADA</span>" : "<span class=\"badge badge-muted\">ALTERNATIVA</span>") +
        "</div>" +
        "<div class=\"small muted\" style=\"margin-top:4px;\">Puntaje de viabilidad: <strong class=\"mono\">" + esc(p.score) + "</strong></div>" +
      "</button>";
    });
    html += "</div>";
    if (selPath) {
      html += "<div class=\"notice\" style=\"margin-top:10px;\">" +
        "<strong>Opcion seleccionada:</strong> " + esc(tPr1Label(selPath.label)) + " · " +
        "<strong>Puntaje:</strong> <span class=\"mono\">" + esc(selPath.score) + "</span>. " +
        "<strong>Impacto estimado:</strong> " + esc(selPath.tradeoffs) +
      "</div>";
    }
    html += "</section></div>";

    html += "<section class=\"card\">" +
      "<h2><span>Acceso Rapido al Mapa de Reglas (Clic para inspeccionar)</span></h2>" +
      "<div class=\"law-strip\">";
    verdicts.forEach(function (v) {
      html += "<button type=\"button\" class=\"law-chip\" data-inspect-law=\"" + esc(v.law_id) + "\">" +
        "<span class=\"small\">" + esc(tLawName(v.law_id)) + "</span>" +
        badge(v.status) +
        chipBadge(v.evidence_chip) +
      "</button>";
    });
    html += "</div></section>";
    return html;
  }

  function renderTabDag() {
    var pd = REPORT.primary_dossier || {};
    var deg = (REPORT.level0_degradation && REPORT.level0_degradation.dossier) || {};
    var useDeg = state.dagSource === "level0";
    var dossier = useDeg ? deg : pd;
    var verdicts = dossier.verdicts || [];
    var order = dossier.evaluation_order || Object.keys(LAW_META);
    var vMap = {};
    verdicts.forEach(function (v) { vMap[v.law_id] = v; });

    var selId = vMap[state.selectedLawId] ? state.selectedLawId : (verdicts[0] ? verdicts[0].law_id : "L1_MASA_FISICA");
    var selVerdict = vMap[selId] || {};

    var svgEdges = "";
    var svgNodes = "";
    for (var i = 0; i < order.length; i += 1) {
      var idA = order[i];
      var mA = LAW_META[idA];
      if (i < order.length - 1) {
        var mB = LAW_META[order[i + 1]];
        if (mA && mB) {
          svgEdges += "<line x1=\"" + (mA.x + 115) + "\" y1=\"" + (mA.y + 34) + "\" x2=\"" + mB.x + "\" y2=\"" + (mB.y + 34) + "\" stroke=\"#384054\" stroke-width=\"2\" marker-end=\"url(#dag-arrow)\" />";
        }
      }
      if (mA) {
        var vd = vMap[idA] || {};
        var col = statusColorHex(vd.status);
        var activeStroke = idA === selId ? "#efb696" : col;
        var sw = idA === selId ? "2.6" : "1.5";
        svgNodes += "<g class=\"dag-node\" data-dag-law=\"" + esc(idA) + "\" role=\"button\" tabindex=\"0\">" +
          "<rect x=\"" + mA.x + "\" y=\"" + mA.y + "\" width=\"116\" height=\"68\" rx=\"10\" fill=\"#151821\" stroke=\"" + activeStroke + "\" stroke-width=\"" + sw + "\" />" +
          "<text x=\"" + (mA.x + 10) + "\" y=\"" + (mA.y + 22) + "\" fill=\"#eee9de\" font-size=\"11.5\" font-weight=\"700\" font-family=\"sans-serif\">" + esc(mA.short) + "</text>" +
          "<text x=\"" + (mA.x + 10) + "\" y=\"" + (mA.y + 41) + "\" fill=\"" + col + "\" font-size=\"10.5\" font-weight=\"700\" font-family=\"monospace\">" + esc(tStatus(vd.status)) + "</text>" +
          "<text x=\"" + (mA.x + 10) + "\" y=\"" + (mA.y + 57) + "\" fill=\"#9a958a\" font-size=\"9.5\" font-family=\"sans-serif\">" + esc(tChip(vd.evidence_chip)) + "</text>" +
        "</g>";
      }
    }

    var svgHtml = "<svg viewBox=\"0 0 925 220\" class=\"dag-svg\" role=\"img\" aria-label=\"OperationalConstraintDAG - Mapa causal de 7 leyes de conservacion\">" +
      "<defs><marker id=\"dag-arrow\" viewBox=\"0 0 10 10\" refX=\"8\" refY=\"5\" markerWidth=\"6\" markerHeight=\"6\" orient=\"auto-start-reverse\">" +
      "<path d=\"M 0 1 L 10 5 L 0 9 z\" fill=\"#e3a27e\" /></marker></defs>" +
      svgEdges + svgNodes +
    "</svg>";

    var missingCols = (selVerdict.missing_columns || []).map(tMissingCol);
    var metricTxt = (selVerdict.metric_value === null || selVerdict.metric_value === undefined)
      ? "No disponible (sin dato)"
      : selVerdict.metric_value;
    var limitTxt = (selVerdict.limit_value === null || selVerdict.limit_value === undefined)
      ? "No aplica"
      : selVerdict.limit_value;

    var detailHtml = "<div class=\"card highlight-focus\" style=\"margin-top:12px;\">" +
      "<h2><span>Inspector: " + esc(tLawName(selId)) + " — " + esc(tLawTitle(selId)) + "</span>" +
      "<span class=\"pill-row\">" + badge(selVerdict.status) + " " + chipBadge(selVerdict.evidence_chip) + "</span></h2>" +
      "<p class=\"small\">" + esc(humanizeVerdictDetail(selVerdict.detail)) + "</p>" +
      "<div class=\"kv-grid\">" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Valor evaluado</div><div class=\"kv-v mono\">" + esc(metricTxt) + "</div></div>" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Umbral permitido</div><div class=\"kv-v mono\">" + esc(limitTxt) + "</div></div>" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Datos faltantes</div><div class=\"kv-v\">" + esc(missingCols.length ? missingCols.join(", ") : "Ninguno (datos completos)") + "</div></div>" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Riesgo si se ignora esta regla</div><div class=\"kv-v\">" + esc(selVerdict.risk_if_skipped ? humanizeVerdictDetail(selVerdict.risk_if_skipped) : "Sin riesgo critico activo en este escenario.") + "</div></div>" +
      "</div></div>";

    return "<section class=\"card\">" +
      "<h2><span>Mapa Causal de 7 Reglas de Conservacion</span>" +
      "<span class=\"pill-row\">" +
        "<button type=\"button\" class=\"btn btn-sm" + (!useDeg ? " active" : "") + "\" data-dag-src=\"primary\">Telemetria completa</button>" +
        "<button type=\"button\" class=\"btn btn-sm" + (useDeg ? " active" : "") + "\" data-dag-src=\"level0\">Solo 2 planillas (Nivel 0)</button>" +
      "</span></h2>" +
      "<p class=\"small muted\">Alterna entre la vista completa y la carga minima (ventas + stock) para ver como el sistema marca \"Sin datos\" en ambar en lugar de inventar ceros. Haz clic en cualquier bloque del diagrama.</p>" +
      "<div class=\"dag-wrap\">" + svgHtml + "</div>" +
      detailHtml +
    "</section>";
  }
"""


def _ui_js_arena_mesa() -> str:
    return r"""
  function expectedDecisionForShock(sh) {
    if (!sh.runner_b || !sh.runner_a) { return "degradar"; }
    return "acoplar";
  }

  function shockTriggeredLaws(sh) {
    return (sh.laws || []).filter(function (v) {
      return v.status === "VIOLATIONS" || v.status === "NOT_EVALUABLE";
    }).map(function (v) { return v.law_id; });
  }

  function renderShockCostBars(sh) {
    if (!sh.runner_a || !sh.runner_b) {
      return "<div class=\"notice\"><strong>Escenario solo con datos basicos (Nivel 0):</strong> sin maestros completos de costos, bodega y plazos, ambos corredores deben abstenerse de fabricar ahorros ficticios y reportar <span class=\"mono\">Sin datos</span>.</div>";
    }
    var aCost = Number(sh.runner_a.total_cost_e6 || 0);
    var bCost = Number(sh.runner_b.total_cost_e6 || 0);
    var maxCost = Math.max(aCost, bCost, 1);
    var pctA = Math.round((aCost / maxCost) * 100);
    var pctB = Math.round((bCost / maxCost) * 100);
    var diff = aCost - bCost;

    var html = "<div class=\"grid-2\" style=\"margin-top:12px;\">" +
      "<div class=\"card\" style=\"margin-bottom:0;\">" +
        "<h3>Comparativa Economica: Silos Aislados vs. Tronco Acoplado</h3>" +
        "<div class=\"bar-row\">" +
          "<div class=\"bar-label\"><span>Corredor A (Decision por silo)</span><strong class=\"mono\">" + esc(fmtUsdE6(aCost)) + " · Servicio " + esc(fmtPctRatio(sh.runner_a.fill_rate, 1)) + "</strong></div>" +
          "<div class=\"bar-track\"><div class=\"bar-fill-a\" style=\"width:" + pctA + "%\"></div></div>" +
        "</div>" +
        "<div class=\"bar-row\">" +
          "<div class=\"bar-label\"><span>Corredor B (Tronco acoplado)</span><strong class=\"mono\">" + esc(fmtUsdE6(bCost)) + " · Servicio " + esc(fmtPctRatio(sh.runner_b.fill_rate, 1)) + "</strong></div>" +
          "<div class=\"bar-track\"><div class=\"bar-fill-b\" style=\"width:" + pctB + "%\"></div></div>" +
        "</div>" +
        "<div class=\"kv-grid\" style=\"margin-top:10px;\">" +
          "<div class=\"kv-item\"><div class=\"kv-k\">Costo evitado con tronco</div><div class=\"kv-v mono\" style=\"color:#46a990;\">" + esc(fmtUsdE6(diff)) + "</div></div>" +
          "<div class=\"kv-item\"><div class=\"kv-k\">Accion por silo (A)</div><div class=\"kv-v small\">" + esc(tDecisionText(sh.runner_a.decision)) + "</div></div>" +
          "<div class=\"kv-item\"><div class=\"kv-k\">Accion acoplada (B)</div><div class=\"kv-v small\">" + esc(tDecisionText(sh.runner_b.decision)) + "</div></div>" +
        "</div>" +
      "</div>";

    html += "<div class=\"card\" style=\"margin-bottom:0;\">" +
      "<h3>Desglose por Partida de Costo</h3>" +
      "<div class=\"table-wrap\"><table><thead><tr><th>Concepto</th><th>Silos aislados (A)</th><th>Tronco acoplado (B)</th></tr></thead><tbody>";
    var bMap = {};
    (sh.runner_b.components_e6 || []).forEach(function (pair) { bMap[pair[0]] = pair[1]; });
    (sh.runner_a.components_e6 || []).forEach(function (pair) {
      html += "<tr><td>" + esc(tComponent(pair[0])) + "</td><td class=\"mono\">" + esc(fmtUsdE6(pair[1])) + "</td><td class=\"mono\">" + esc(fmtUsdE6(bMap[pair[0]] || 0)) + "</td></tr>";
    });
    html += "</tbody></table></div></div></div>";
    return html;
  }

  function renderArenaTelemetry(sh, showReveal) {
    var bizItems = [];
    var techItems = [];
    (sh.evidence || []).forEach(function (pair) {
      var k = pair[0];
      var v = pair[1];
      if (!showReveal && SPOILER_EVIDENCE_KEYS[k]) { return; }
      if (TECH_EVIDENCE_KEYS[k]) {
        if (v !== "" && v !== null && v !== undefined) {
          techItems.push([EVIDENCE_LABELS[k] || k, formatEvidenceValue(k, v)]);
        }
        return;
      }
      bizItems.push([EVIDENCE_LABELS[k] || k, formatEvidenceValue(k, v)]);
    });

    var out = "<div class=\"kv-grid\">";
    bizItems.forEach(function (pair) {
      out += "<div class=\"kv-item\"><div class=\"kv-k\">" + esc(pair[0]) + "</div><div class=\"kv-v\">" + esc(pair[1]) + "</div></div>";
    });
    out += "</div>";
    if (showReveal && techItems.length) {
      out += "<details class=\"tech-details\"><summary>Ver parametros tecnicos y huellas de auditoria (" + techItems.length + ")</summary><div class=\"kv-grid\">";
      techItems.forEach(function (pair) {
        out += "<div class=\"kv-item\"><div class=\"kv-k\">" + esc(pair[0]) + "</div><div class=\"kv-v mono small\">" + esc(pair[1]) + "</div></div>";
      });
      out += "</div></details>";
    }
    return out;
  }

  function renderTabArena() {
    var shocks = REPORT.shocks || [];
    if (!shocks.length) {
      return "<section class=\"card\"><h2>Arena de Choques SimWorld</h2>" +
        "<div class=\"notice\">Este reporte proviene de planillas reales en modo CSV sin simulacion sintetica. Ejecuta el modo demostracion (<span class=\"mono\">--demo</span>) para habilitar los 6 choques comparativos.</div></section>";
    }
    var idx = state.selectedShockIdx;
    if (idx < 0 || idx >= shocks.length) { idx = 0; }
    var sh = shocks[idx];
    var isChallenge = state.arenaMode === "challenge";
    var solvedRec = state.solvedShocks[sh.shock_id] || null;
    var showReveal = !isChallenge || Boolean(solvedRec);
    var decNames = {
      silo: "Aprobar compra o despacho tal cual viene del silo",
      acoplar: "Bloquear / escalonar / limitar en el tronco",
      degradar: "Degradar honestamente (Sin datos suficientes)"
    };

    var selectorHtml = "<div class=\"pill-row\" style=\"margin-bottom:12px;\">";
    shocks.forEach(function (item, i) {
      var rec = state.solvedShocks[item.shock_id];
      var mark = rec && rec.correct ? " [Resuelto]" : (rec ? " [Revisado]" : "");
      selectorHtml += "<button type=\"button\" class=\"btn btn-sm" + (i === idx ? " active" : "") + "\" data-shock-idx=\"" + i + "\">" + esc(item.shock_id + mark) + "</button>";
    });
    selectorHtml += "</div>";

    var headerHtml = "<section class=\"card\">" +
      "<h2><span>Arena de Choques: " + esc(sh.shock_id) + " — " + esc(sh.title) + "</span>" +
      "<span class=\"pill-row\">" +
        "<button type=\"button\" class=\"btn btn-sm" + (isChallenge ? " active" : "") + "\" data-arena-mode=\"challenge\">Modo Reto</button>" +
        "<button type=\"button\" class=\"btn btn-sm" + (!isChallenge ? " active" : "") + "\" data-arena-mode=\"audit\">Modo Auditor</button>" +
      "</span></h2>" +
      selectorHtml +
      "<div class=\"notice-info\" style=\"margin-bottom:12px;\"><strong>Contexto del escenario:</strong> " + esc(SHOCK_BRIEFS[sh.shock_id] || sh.title) + "</div>" +
      "<h3>Datos observables antes de decidir</h3>" +
      renderArenaTelemetry(sh, showReveal);

    var challengeBox = "";
    if (isChallenge) {
      var prevLaws = (solvedRec && solvedRec.pickedLaws) || [];
      var prevDec = (solvedRec && solvedRec.pickedDecision) || "";
      challengeBox += "<div class=\"card\" style=\"margin-top:12px;background:#0b0d11;\">" +
        "<h3>Tu Diagnostico antes de Revelar al Corredor B</h3>" +
        "<p class=\"small muted\">1. Marca las reglas que anticipas con alerta o sin datos suficientes:</p>" +
        "<div class=\"choice-grid\" id=\"arena-law-picks\">";
      Object.keys(LAW_META).forEach(function (lid) {
        var picked = prevLaws.indexOf(lid) >= 0 ? " picked" : "";
        challengeBox += "<button type=\"button\" class=\"choice-pill" + picked + "\" data-pick-law=\"" + esc(lid) + "\">" + esc(tLawShort(lid)) + "</button>";
      });
      challengeBox += "</div>" +
        "<p class=\"small muted\">2. Selecciona la accion operativa correcta:</p>" +
        "<div class=\"choice-grid\" id=\"arena-decision-picks\">" +
          "<button type=\"button\" class=\"choice-pill" + (prevDec === "silo" ? " picked-decision" : "") + "\" data-pick-dec=\"silo\">Aprobar compra / despacho de silo</button>" +
          "<button type=\"button\" class=\"choice-pill" + (prevDec === "acoplar" ? " picked-decision" : "") + "\" data-pick-dec=\"acoplar\">Bloquear / escalonar / limitar en tronco</button>" +
          "<button type=\"button\" class=\"choice-pill" + (prevDec === "degradar" ? " picked-decision" : "") + "\" data-pick-dec=\"degradar\">Degradar honestamente (Sin datos)</button>" +
        "</div>" +
        "<div class=\"pill-row\" style=\"margin-top:10px;\">" +
          "<button type=\"button\" class=\"btn btn-primary\" id=\"btn-submit-shock\">Evaluar diagnostico</button>" +
          (idx < shocks.length - 1 ? "<button type=\"button\" class=\"btn btn-sm\" data-shock-idx=\"" + (idx + 1) + "\">Siguiente choque</button>" : "") +
        "</div>";

      if (solvedRec) {
        var trig = shockTriggeredLaws(sh);
        var hits = trig.filter(function (l) { return solvedRec.pickedLaws.indexOf(l) >= 0; });
        var missed = trig.filter(function (l) { return solvedRec.pickedLaws.indexOf(l) < 0; });
        var expKey = expectedDecisionForShock(sh);
        challengeBox += "<div class=\"notice\" style=\"margin-top:10px;\">" +
          (solvedRec.correct ? "<strong>Diagnostico validado:</strong> decision correcta." : "<strong>Desvio detectado:</strong> correspondia \"" + esc(decNames[expKey] || expKey) + "\".") +
          " Acertaste <strong>" + hits.length + "/" + trig.length + "</strong> reglas activadas" +
          (missed.length ? (" (faltaron: " + esc(missed.map(tLawShort).join(", ")) + ").") : ".") +
        "</div>";
      }
      challengeBox += "</div>";
    }

    var revealHtml = "";
    if (showReveal) {
      revealHtml += renderShockCostBars(sh);
      revealHtml += "<div class=\"card\" style=\"margin-top:12px;margin-bottom:0;\"><h3>Evaluacion de las 7 Reglas en " + esc(sh.shock_id) + "</h3>" +
        "<div class=\"table-wrap\"><table><thead><tr><th>Regla</th><th>Estado</th><th>Fuente</th><th>Valor</th><th>Explicacion</th></tr></thead><tbody>";
      (sh.laws || []).forEach(function (v) {
        var mv = v.metric_value === null ? "No disponible" : v.metric_value;
        revealHtml += "<tr><td>" + esc(tLawName(v.law_id)) + "</td><td>" + badge(v.status) + "</td><td>" + chipBadge(v.evidence_chip) + "</td><td class=\"mono\">" + esc(mv) + "</td><td>" + esc(humanizeVerdictDetail(v.detail)) + "</td></tr>";
      });
      revealHtml += "</tbody></table></div></div>";
    }
    return headerHtml + challengeBox + revealHtml + "</section>";
  }

  function renderTabMesa() {
    var mesa = REPORT.negotiation_mesa;
    if (!mesa) {
      return "<section class=\"card\"><h2>Mesa de Negociacion &amp; Frontera T15</h2>" +
        "<div class=\"notice\">La mesa de negociacion simulada solo se genera en modo demostracion. Para revisar recepciones reales de proveedores, abre el sector <strong>Nivel 0</strong>.</div></section>";
    }
    var gate = mesa.holdup_gate || {};
    var award = mesa.award_plan || {};
    var cachon = mesa.cachon_coordination || {};
    var handoff = mesa.handoff_packet || {};
    var vs = handoff.visible_sheet || {};
    var contracts = cachon.contracts || [];
    var cIdx = state.selectedContractIdx;
    if (cIdx < 0 || cIdx >= contracts.length) { cIdx = 0; }
    var selC = contracts[cIdx] || null;
    var t15Done = state.t15Checks.filter(Boolean).length;
    var pd = REPORT.primary_dossier || {};
    var violNames = (pd.verdicts || []).filter(function (v) { return v.status === "VIOLATIONS"; }).map(function (v) { return tLawShort(v.law_id); });

    var topHtml = "<div class=\"grid-2\">" +
      "<section class=\"card\">" +
        "<h2><span>Mesa de Adjudicacion &amp; Proteccion contra Captura</span>" + badge(award.status || "-") + "</h2>" +
        "<div class=\"kv-grid\">" +
          "<div class=\"kv-item\"><div class=\"kv-k\">Producto y demanda</div><div class=\"kv-v mono\">" + esc(mesa.sku) + " · " + esc(mesa.demand_units) + " u</div></div>" +
          "<div class=\"kv-item\"><div class=\"kv-k\">Competencia y entregas</div><div class=\"kv-v\">" + (gate.auction_eligible ? "Subasta habilitada" : "Vetado") + " · " + (mesa.staggered_delivery_activated ? "Entregas escalonadas (L2)" : "Entrega unica") + "</div></div>" +
          "<div class=\"kv-item\"><div class=\"kv-k\">Costo total / Descuadre</div><div class=\"kv-v mono\">" + esc(fmtUsdE6(award.total_tco_e6)) + " / " + esc(fmtUsdE6(award.monetary_conservation_delta_e6)) + "</div></div>" +
          "<div class=\"kv-item\"><div class=\"kv-k\">Aislamiento de reserva privada</div><div class=\"kv-v\">Intentos bloqueados: <span class=\"mono\">" + esc(vs.quarantined_injections_count || 0) + "</span> · Boveda sellada</div></div>" +
        "</div>" +
        "<div class=\"table-wrap\" style=\"margin-top:12px;\"><table><thead><tr><th>Proveedor</th><th>Unidades</th><th>Costo unitario</th><th>Subtotal linea</th><th>Semana pago</th></tr></thead><tbody>";
    (award.allocations || []).forEach(function (a) {
      topHtml += "<tr><td class=\"mono\">" + esc(a.supplier_key) + "</td><td class=\"mono\">" + esc(a.allocated_units) + "</td><td class=\"mono\">" + esc(fmtUsdE6(a.unit_tco_e6)) + "</td><td class=\"mono\">" + esc(fmtUsdE6(a.line_tco_e6)) + "</td><td>Semana " + esc(a.payment_due_week) + "</td></tr>";
    });
    topHtml += "</tbody></table></div></section>";

    var t15Msg = "Paquete de pre-negociacion listo para revision humana (T15) en " + esc(mesa.sku) +
      ": adjudicacion " + tStatus(award.status) + " con " + violNames.length + " alerta(s) activa(s)" +
      (violNames.length ? (" (" + esc(violNames.join(", ")) + ")") : "") +
      ". Siguiente paso: revisar las 7 reglas y validar la firma humana antes de emitir la orden.";

    topHtml += "<section class=\"card\">" +
      "<h2><span>Lista de Verificacion Previa (Frontera Humana T15)</span><span class=\"badge " + (t15Done === 5 ? "badge-ok" : "badge-warn") + "\">" + t15Done + "/5 · PASE HUMANO</span></h2>" +
      "<p class=\"small muted\">El sistema opera exclusivamente en borrador seguro (sin modificar el ERP). Completa los 5 controles antes de entregar al decisor humano:</p>";
    T15_ITEMS.forEach(function (label, i) {
      var chk = state.t15Checks[i] ? " checked" : "";
      topHtml += "<label class=\"check-item\"><input type=\"checkbox\" data-t15-idx=\"" + i + "\"" + chk + " /><span class=\"small\">" + esc(label) + "</span></label>";
    });
    topHtml += "<div class=\"notice\"><strong>Resumen de entrega T15:</strong> " + t15Msg + "</div></section></div>";

    var cachonHtml = "<section class=\"card\">" +
      "<h2><span>Simulador de Contratos de Coordinacion (Cachon)</span><span class=\"pill\">Utilidad maxima integrada: " + esc(fmtUsdE6(cachon.integrated_max_profit_e6)) + " · Lote optimo " + esc(cachon.integrated_optimal_qty) + " u</span></h2>" +
      "<div class=\"choice-grid\">";
    contracts.forEach(function (c, idx) {
      var cInfo = CONTRACT_INFO[c.contract_type] || { name: c.contract_type };
      cachonHtml += "<button type=\"button\" class=\"btn btn-sm" + (idx === cIdx ? " active" : "") + "\" data-cachon-idx=\"" + idx + "\">" + esc(cInfo.name) + "</button>";
    });
    cachonHtml += "</div>";
    if (selC) {
      var selInfo = CONTRACT_INFO[selC.contract_type] || { name: selC.contract_type, desc: "" };
      var maxP = Math.max(Number(cachon.integrated_max_profit_e6 || 1), 1);
      var retPct = Math.max(0, Math.round((Number(selC.retailer_profit_e6 || 0) / maxP) * 100));
      var supPct = Math.max(0, Math.round((Number(selC.supplier_profit_e6 || 0) / maxP) * 100));
      cachonHtml += (selInfo.desc ? ("<div class=\"notice-info\" style=\"margin-bottom:10px;\"><strong>" + esc(selInfo.name) + ":</strong> " + esc(selInfo.desc) + "</div>") : "") +
        "<div class=\"grid-2\" style=\"margin-top:8px;\">" +
        "<div>" +
          "<div class=\"bar-row\"><div class=\"bar-label\"><span>Utilidad comprador / minorista</span><strong class=\"mono\">" + esc(fmtUsdE6(selC.retailer_profit_e6)) + "</strong></div><div class=\"bar-track\"><div class=\"bar-fill-blue\" style=\"width:" + retPct + "%\"></div></div></div>" +
          "<div class=\"bar-row\"><div class=\"bar-label\"><span>Utilidad proveedor</span><strong class=\"mono\">" + esc(fmtUsdE6(selC.supplier_profit_e6)) + "</strong></div><div class=\"bar-track\"><div class=\"bar-fill-b\" style=\"width:" + supPct + "%\"></div></div></div>" +
        "</div>" +
        "<div class=\"kv-grid\">" +
          "<div class=\"kv-item\"><div class=\"kv-k\">Alineacion de cadena</div><div class=\"kv-v\">" + (selC.coordinates_channel ? badge("COORDINADO") : badge("VIOLATIONS")) + "</div></div>" +
          "<div class=\"kv-item\"><div class=\"kv-k\">Eficiencia / Lote ordenado</div><div class=\"kv-v mono\">" + esc(fmtPctRatio(selC.efficiency_ratio, 1)) + " · " + esc(selC.retailer_order_qty) + " u</div></div>" +
          "<div class=\"kv-item\"><div class=\"kv-k\">Utilidad total de cadena</div><div class=\"kv-v mono\">" + esc(fmtUsdE6(selC.total_chain_profit_e6)) + "</div></div>" +
          "<div class=\"kv-item\"><div class=\"kv-k\">Descuadre contable</div><div class=\"kv-v mono\">" + esc(fmtUsdE6(selC.conservation_delta_e6)) + "</div></div>" +
        "</div></div>";
    }
    cachonHtml += "</section>";
    return topHtml + cachonHtml;
  }
"""


def _ui_js_level0_events() -> str:
    return r"""
  function renderPhysicalShowcaseHtml(ps) {
    if (!ps) { return ""; }
    var br = ps.warehouse_3d_bridge || {};
    var bldg = br.building || {};
    var zones = br.zones || [];
    var fixtures = ps.fixtures || [];
    var kpis = ps.summary_kpis || {};

    var html = "<section class=\"card\" id=\"physical-3d-bridge-card\">" +
      "<h2><span>Puente Bodega 3D -&gt; Zonas No Fungibles L3</span>" +
      "<span class=\"pill-row\"><span class=\"badge badge-ok\">Conservacion |Delta| = " + (ps.all_conservation_zero ? "0" : "ALERTA") + "</span>" +
      "<span class=\"pill\">" + esc(br.location_id || "WH-3D-1") + " · " + esc(bldg.width_m || "-") + "x" + esc(bldg.depth_m || "-") + " m (" + esc(br.racks_count || 0) + " racks / " + esc(br.slots_count || 0) + " pos.)</span></span></h2>" +
      "<p class=\"small muted\">Geometria generada desde <span class=\"mono\">warehouse.model.Layout</span> y compilada en vivo por <span class=\"mono\">slot_pools_from_layout()</span> hacia zonas incompatibles (Thermal x Hold x HazMat) evaluadas por L3.</p>" +
      "<div class=\"table-wrap\"><table><thead><tr><th>Zona L3</th><th>Compatibilidad</th><th>Posiciones libres/tot</th><th>Nivel 0 HazMat</th><th>Tope viga / marco</th><th>Claro libre</th><th>Tarifa 3PL</th></tr></thead><tbody>";
    zones.forEach(function (z) {
      var compat = z.thermal_class + " · " + z.hold_status + (z.hazmat_only ? " · HAZMAT" : "");
      var wTxt = (z.slot_max_weight_kg || "-") + " / " + (z.bay_max_weight_kg || "-") + " kg";
      var hTxt = z.clear_slot_height_mm ? (z.clear_slot_height_mm + " mm") : "-";
      var ovTxt = z.overflow_3pl_cost_pallet_day_e6 ? (fmtUsdE6(z.overflow_3pl_cost_pallet_day_e6) + "/pallet-dia") : "Sin tarifa";
      html += "<tr><td class=\"mono\">" + esc(z.zone_id) + "</td><td>" + esc(compat) + "</td><td class=\"mono\">" + esc(z.free_positions) + " / " + esc(z.total_positions) + "</td><td class=\"mono\">" + esc(z.free_ground_positions) + " pos.</td><td class=\"mono\">" + esc(wTxt) + "</td><td class=\"mono\">" + esc(hTxt) + "</td><td class=\"mono\">" + esc(ovTxt) + "</td></tr>";
    });
    html += "</tbody></table></div></section>";

    html += "<section class=\"card\" id=\"physical-fixtures-card\">" +
      "<h2><span>3 Casos Frontera Fisicos &amp; Aduaneros (0 LLM · Decimal/e6)</span>" +
      "<span class=\"pill-row\"><span class=\"pill pill-warn\">Demurrage LFD Reefer: " + esc(fmtUsdE6(kpis.port_demurrage_e6 || 0)) + "</span>" +
      "<span class=\"pill pill-blue\">Pase Agente Aduanas: " + esc(kpis.broker_handoffs_required || 0) + "</span></span></h2>" +
      "<div class=\"kv-grid-3\">";
    fixtures.forEach(function (fx) {
      html += "<div class=\"timeline-step\">" +
        "<div class=\"timeline-kicker\">" + esc(fx.fixture_id) + " · Delta " + esc(fx.conservation_delta_e6) + "</div>" +
        "<div><strong>" + esc(fx.title) + "</strong></div>";
      if (fx.fixture_id === "FIXTURE-A") {
        html += "<div class=\"small muted\" style=\"margin-top:6px;\">Equipo: <span class=\"mono\">" + esc(fx.equipment_id) + "</span> (" + esc(fx.units_required) + " u · <span class=\"mono\">" + esc(fx.binding_constraint) + "</span>)<br/>" +
          "Puerta 2585 mm: <span class=\"mono\">" + esc(fx.door_check_binding) + "</span> · CIF: <span class=\"mono\">" + esc(fmtUsdE6(fx.cif_total_e6)) + "</span><br/>" +
          "Inventario vs IVA Caja: <span class=\"mono\">" + esc(fmtUsdE6(fx.inventory_landed_cost_e6)) + "</span> / <span class=\"mono\">" + esc(fmtUsdE6(fx.customs_vat_cash_outflow_e6)) + "</span><br/>" +
          "L6 Caja: " + badge(fx.l6_status) + " · " + esc((fx.broker_handoff && fx.broker_handoff.title) || "Agente Aduanas") + "</div>";
      } else if (fx.fixture_id === "FIXTURE-B") {
        html += "<div class=\"small muted\" style=\"margin-top:6px;\">Puente 3D->L3: " + esc(fx.added_pallets) + " pallets FEFO · Brechas: <span class=\"mono\">" + esc((fx.zone_breaches || []).join(", ") || "-") + "</span><br/>" +
          "Transporte: <span class=\"mono\">" + esc(fx.binding_constraint) + "</span> (Cliff D.S.158=" + esc(fx.intermodal_cliff_hit ? "SI" : "NO") + ")<br/>" +
          "Reloj LFD + Reefer: <strong class=\"mono\">" + esc(fmtUsdE6(fx.port_demurrage_e6)) + "</strong> · Obj. L7: <span class=\"mono\">" + esc((fx.hat_objections || []).join(", ")) + "</span></div>";
      } else {
        html += "<div class=\"small muted\" style=\"margin-top:6px;\">C1 (<span class=\"mono\">" + esc(fx.c1_regime) + "</span>): AV=<span class=\"mono\">" + esc(fmtUsdE6(fx.c1_ad_valorem_e6)) + "</span>, IVA=<span class=\"mono\">" + esc(fmtUsdE6(fx.c1_vat_e6)) + "</span><br/>" +
          "Techo dimensional: <span class=\"mono\">" + esc(fx.c3_dimensional_binding) + "</span><br/>" +
          "Regimen C3: <span class=\"mono\">" + esc(fx.c3_regime) + "</span> · " + esc((fx.broker_handoff && fx.broker_handoff.title) || "BrokerHandoff") + "</div>";
      }
      html += "</div>";
    });
    html += "</div></section>";
    return html;
  }

  function renderPhysicalAuditHtml(pa) {
    if (!pa) { return ""; }
    var doms = pa.domain_statuses || {};
    var miss = pa.missing_by_domain || {};
    var html = "<section class=\"card\" id=\"physical-audit-card\">" +
      "<h2><span>Auditoria Forense Fisica Nivel 0 (Planillas Reales)</span>" +
      "<span class=\"badge badge-ok\">Delta = " + esc(pa.conservation_delta_e6 || 0) + "</span></h2>" +
      "<p class=\"small\">" + esc(pa.summary || "") + "</p>" +
      "<div class=\"table-wrap\"><table><thead><tr><th>Dominio</th><th>Estado</th><th>Faltantes</th></tr></thead><tbody>";
    Object.keys(doms).forEach(function (k) {
      var m = (miss[k] || []).join(", ") || "-";
      html += "<tr><td class=\"mono\">" + esc(k) + "</td><td>" + badge(doms[k]) + "</td><td class=\"mono\">" + esc(m) + "</td></tr>";
    });
    html += "</tbody></table></div></section>";
    return html;
  }

  function renderTabNivel0() {
    var degWrap = REPORT.level0_degradation || {};
    var deg = degWrap.dossier || {};
    var audit = REPORT.level0_negotiation_audit;
    var srcTxt = (degWrap.source_files || ["ventas.csv", "stock.csv"]).join(", ");

    var html = "<section class=\"card\">" +
      "<h2><span>Degradacion Honesta Nivel 0 (Sin Inventar Ceros)</span><span class=\"pill\">Fuentes: " + esc(srcTxt) + "</span></h2>" +
      "<p class=\"small\">Cuando faltan columnas maestras, Narvi marca las reglas no observables como <strong>Sin datos</strong> (" + ((deg.unevaluable_laws || []).length) + "/7) y solo levanta <strong>Alerta</strong> (" + ((deg.violated_laws || []).length) + "/7) donde existe medicion fisica directa.</p>" +
      "<div class=\"law-strip\" style=\"margin-top:8px;\">";
    (deg.verdicts || []).forEach(function (v) {
      html += "<div class=\"law-chip\" style=\"cursor:default;\"><span class=\"small\">" + esc(tLawName(v.law_id)) + "</span>" + badge(v.status) + chipBadge(v.evidence_chip) + "</div>";
    });
    html += "</div></section>";

    html += "<section class=\"card\"><h2><span>Auditoria Forense de Compras Offline (Recepciones)</span></h2>";
    if (!audit || !(audit.assertions || []).length) {
      html += "<div class=\"notice\">No se proporcionaron recepciones de compras en esta corrida.</div>";
    } else {
      html += "<div class=\"table-wrap\"><table><thead><tr><th>Control auditado</th><th>Resultado</th><th>Registros revisados</th><th>Hallazgos / Motivo</th></tr></thead><tbody>";
      (audit.assertions || []).forEach(function (a) {
        var nameTxt = ASSERTION_LABELS[a.name] || a.name;
        var evalTxt = a.evaluated === null ? "No evaluado" : a.evaluated;
        var detail = a.reason ? (REASON_LABELS[a.reason] || a.reason) : (a.finding_count + " desvio(s) detectado(s)");
        html += "<tr><td>" + esc(nameTxt) + "</td><td>" + badge(a.status) + "</td><td class=\"mono\">" + esc(evalTxt) + "</td><td>" + esc(detail) + "</td></tr>";
      });
      html += "</tbody></table></div>";
      (audit.assertions || []).forEach(function (a) {
        if (a.rows && a.rows.length) {
          var subTitle = ASSERTION_LABELS[a.name] || a.name;
          html += "<h3 style=\"margin-top:14px;\">Detalle de hallazgos: " + esc(subTitle) + "</h3>" +
            "<div class=\"table-wrap\"><table><thead><tr><th>Proveedor</th><th>Anomalia detectada</th><th>Evidencia historica</th></tr></thead><tbody>";
          a.rows.forEach(function (r) {
            var sup = String(r[0] || "").replace(/^supplier:/i, "");
            var kindTxt = AUDIT_KIND_LABELS[r[1]] || r[1];
            html += "<tr><td><strong>" + esc(sup) + "</strong></td><td>" + esc(kindTxt) + "</td><td>" + esc(translateAuditDetail(r[2])) + "</td></tr>";
          });
          html += "</tbody></table></div>";
        }
      });
    }
    html += "</section>";
    html += renderPhysicalShowcaseHtml(REPORT.physical_showcase);
    html += renderPhysicalAuditHtml(REPORT.physical_audit);
    return html;
  }

  function renderTabEventos() {
    var ev = REPORT.event_stream || {};
    var mf = REPORT.manifest || {};
    var pd = REPORT.primary_dossier || {};
    var ids = ev.event_ids || [];
    var errs = (ev.verified_errors || []).length;
    var modeTxt = REPORT.mode === "demo"
      ? ("Demostracion controlada (escenario " + esc(REPORT.seed) + ")")
      : "Auditoria CSV en frio";

    var timelineHtml = "<div class=\"timeline-grid\">" +
      "<div class=\"timeline-step step-ok\">" +
        "<div class=\"timeline-kicker\">Paso 0 · Origen de auditoria</div>" +
        "<div><strong>Inicio verificado</strong></div>" +
        "<div class=\"small muted\" style=\"margin-top:4px;\">Registro anclado sin alteraciones previas.</div>" +
      "</div>";
    ids.forEach(function (eid, i) {
      var info = EVENT_LABELS[eid] || {
        title: "Evento operativo #" + (i + 1),
        desc: "Registro determinista emitido por el tronco operativo."
      };
      timelineHtml += "<div class=\"timeline-step\">" +
        "<div class=\"timeline-kicker\">Paso " + (i + 1) + " · Evento registrado</div>" +
        "<div><strong>" + esc(info.title) + "</strong></div>" +
        "<div class=\"small muted\" style=\"margin-top:4px;\">" + esc(info.desc) + "</div>" +
      "</div>";
    });
    timelineHtml += "<div class=\"timeline-step " + (errs === 0 ? "step-ok" : "") + "\">" +
      "<div class=\"timeline-kicker\">Cierre · Sello vigente</div>" +
      "<div><strong>" + (errs === 0 ? "Cadena integra verificada" : (errs + " errores detectados")) + "</strong></div>" +
      "<div class=\"small muted\" style=\"margin-top:4px;\">" + ids.length + " eventos encadenados y conciliados.</div>" +
    "</div></div>";

    var execManifest = "<div class=\"kv-grid-4\">" +
      "<div class=\"kv-item\"><div class=\"kv-k\">Tipo de ejecucion</div><div class=\"kv-v\">" + modeTxt + "</div></div>" +
      "<div class=\"kv-item\"><div class=\"kv-k\">Fecha de corte</div><div class=\"kv-v\">" + esc(fmtDateUtc(REPORT.timestamp_utc)) + "</div></div>" +
      "<div class=\"kv-item\"><div class=\"kv-k\">Modulos activos</div><div class=\"kv-v\">" + esc(mf.capabilities_count || 0) + " capacidades operativas</div></div>" +
      "<div class=\"kv-item\"><div class=\"kv-k\">Trazabilidad criptografica</div><div class=\"kv-v\">" + (errs === 0 ? "Sellado e integro (0 errores)" : (errs + " inconsistencias")) + "</div></div>" +
    "</div>";

    var techDetailsHtml = "<details class=\"tech-details\">" +
      "<summary>Ver evidencia tecnica y firmas SHA-256 (auditoria TI)</summary>" +
      "<div class=\"kv-grid-3\">" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Contrato de eventos</div><div class=\"kv-v mono small\">" + esc(ev.contract || "event-envelope/1") + " (" + esc(ids.join(" -> ")) + ")</div></div>" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Hash de cierre (Head)</div><div class=\"kv-v mono small\">" + esc(ev.head_hash || "-") + "</div></div>" +
        "<div class=\"kv-item\"><div class=\"kv-k\">SHA-256 Reporte</div><div class=\"kv-v mono small\">" + esc(REPORT.sha256_report || "-") + "</div></div>" +
        "<div class=\"kv-item\"><div class=\"kv-k\">SHA-256 Entradas</div><div class=\"kv-v mono small\">" + esc(pd.sha256_inputs || "-") + "</div></div>" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Huella de manifiesto</div><div class=\"kv-v mono small\">" + esc(mf.manifest_fingerprint || "-") + "</div></div>" +
        "<div class=\"kv-item\"><div class=\"kv-k\">Exportacion</div><div class=\"kv-v\"><button type=\"button\" class=\"btn btn-sm\" id=\"btn-copy-json\">Copiar JSON tecnico</button></div></div>" +
      "</div>" +
      "<div id=\"copy-status\" class=\"small muted\" style=\"margin-top:8px;\"></div>" +
    "</details>";

    return "<section class=\"card\">" +
      "<h2><span>Bitacora de Auditoria Encadenada</span><span class=\"badge " + (errs === 0 ? "badge-ok" : "badge-bad") + "\">" + (errs === 0 ? "Integra · 0 errores" : (errs + " errores")) + "</span></h2>" +
      timelineHtml +
    "</section>" +
    "<section class=\"card\">" +
      "<h2><span>Resumen de Ejecucion &amp; Trazabilidad</span></h2>" +
      execManifest +
      techDetailsHtml +
    "</section>";
  }

  var pendingLaws = [];
  var pendingDec = "";

  function syncDraftPickForCurrentShock() {
    var shocks = REPORT.shocks || [];
    var sh = shocks[state.selectedShockIdx];
    if (!sh) { return; }
    var rec = state.solvedShocks[sh.shock_id];
    pendingLaws = rec ? rec.pickedLaws.slice() : [];
    pendingDec = rec ? rec.pickedDecision : "";
  }

  function renderApp() {
    renderTopHud();
    var isSplit = state.activeBranch !== null;
    var wsEl = document.getElementById("cockpit-workspace");
    var sunCol = document.getElementById("sunburst-col");
    var modCol = document.getElementById("module-col");
    var fanRoot = document.getElementById("orb-fan-root");
    var dockRoot = document.getElementById("orb-dock-root");
    var mainEl = document.getElementById("tab-content");

    if (wsEl) {
      wsEl.classList.toggle("split-open", isSplit && !state.expandPanel);
      wsEl.classList.toggle("panel-expanded", isSplit && state.expandPanel);
    }
    if (sunCol) { sunCol.classList.toggle("hidden", isSplit && state.expandPanel); }
    if (modCol) { modCol.classList.toggle("hidden", !isSplit); }
    if (fanRoot) { fanRoot.innerHTML = renderFanStage(); }
    if (dockRoot) { dockRoot.innerHTML = renderOrbDock(); }

    document.querySelectorAll(".nav-tab").forEach(function (btn) {
      var active = isSplit && btn.getAttribute("data-tab") === state.activeTab;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });

    if (!isSplit || !mainEl) { return; }
    if (state.activeTab === "resumen") { mainEl.innerHTML = renderTabResumen(); }
    else if (state.activeTab === "dag") { mainEl.innerHTML = renderTabDag(); }
    else if (state.activeTab === "arena") {
      syncDraftPickForCurrentShock();
      mainEl.innerHTML = renderTabArena();
    }
    else if (state.activeTab === "mesa") { mainEl.innerHTML = renderTabMesa(); }
    else if (state.activeTab === "nivel0") { mainEl.innerHTML = renderTabNivel0(); }
    else { mainEl.innerHTML = renderTabEventos(); }
  }

  document.addEventListener("mouseover", function (ev) {
    var t = ev.target;
    if (!(t instanceof Element)) { return; }
    var arc = t.closest("[data-hover-txt]");
    var subEl = document.getElementById("orb-sub-txt");
    if (arc && subEl) {
      var txt = arc.getAttribute("data-hover-txt") || "";
      subEl.textContent = clipLabel(txt, 24);
    }
  });

  document.addEventListener("mouseout", function (ev) {
    var t = ev.target;
    if (!(t instanceof Element)) { return; }
    if (t.closest("#sunburst-svg") && !(ev.relatedTarget instanceof Element && ev.relatedTarget.closest("#sunburst-svg"))) {
      var subEl = document.getElementById("orb-sub-txt");
      if (subEl) {
        var pd = REPORT.primary_dossier || {};
        var viols = (pd.verdicts || []).filter(function (v) { return v.status === "VIOLATIONS"; }).length;
        subEl.textContent = state.activeBranch
          ? ("Rama activa: " + state.activeBranch.toUpperCase())
          : (viols > 0 ? (viols + " alertas · pase T15") : "Operacion en regla");
      }
    }
  });

  document.addEventListener("submit", function (ev) {
    if (ev.target && ev.target.id === "orb-form") {
      ev.preventDefault();
      var inp = document.getElementById("orb-input");
      if (inp) { submitOrbQuery(inp.value); }
    }
  });

  document.addEventListener("click", function (ev) {
    var t = ev.target;
    if (!(t instanceof Element)) { return; }
    if (t.closest("[data-orb-toggle]")) {
      if (state.activeBranch !== null) {
        state.activeBranch = null;
        state.expandPanel = false;
        state.fanOpen = true;
      } else {
        state.fanOpen = !state.fanOpen;
      }
      saveState();
      renderApp();
      return;
    }
    if (t.id === "btn-return-center") {
      openNavTarget("fan");
      renderApp();
      return;
    }
    if (t.id === "btn-expand-panel") {
      state.expandPanel = !state.expandPanel;
      saveState();
      renderApp();
      return;
    }
    if (t.id === "btn-toggle-view") {
      if (state.activeBranch !== null) {
        openNavTarget("fan");
      } else {
        state.fanOpen = !state.fanOpen;
        saveState();
      }
      renderApp();
      return;
    }
    var arcNav = t.closest("[data-arc-nav]");
    if (arcNav) {
      openNavTarget(arcNav.getAttribute("data-arc-nav"));
      renderApp();
      return;
    }
    var promptBtn = t.closest("[data-orb-prompt]");
    if (promptBtn) {
      submitOrbQuery(promptBtn.getAttribute("data-orb-prompt"));
      return;
    }
    if (t.closest("[data-tour-next]")) {
      var stepIdx = state.tourStep >= 0 && state.tourStep < TOUR_STEPS.length - 1 ? state.tourStep + 1 : 0;
      applyTourStep(stepIdx);
      renderApp();
      return;
    }
    var orbNavBtn = t.closest("[data-orb-nav]");
    if (orbNavBtn) {
      openNavTarget(orbNavBtn.getAttribute("data-orb-nav"));
      renderApp();
      return;
    }
    var tabBtn = t.closest("[data-tab]");
    if (tabBtn) {
      openNavTarget(tabBtn.getAttribute("data-tab"));
      renderApp();
      return;
    }
    var jumpBtn = t.closest("[data-jump-tab]");
    if (jumpBtn) {
      openNavTarget(jumpBtn.getAttribute("data-jump-tab"));
      renderApp();
      return;
    }
    var inspectBtn = t.closest("[data-inspect-law]");
    if (inspectBtn) {
      openNavTarget("dag:" + inspectBtn.getAttribute("data-inspect-law"));
      renderApp();
      return;
    }
    var pr1Btn = t.closest("[data-pr1]");
    if (pr1Btn) {
      state.selectedPr1Idx = Number(pr1Btn.getAttribute("data-pr1")) || 0;
      saveState();
      renderApp();
      return;
    }
    var dagSrc = t.closest("[data-dag-src]");
    if (dagSrc) {
      state.dagSource = dagSrc.getAttribute("data-dag-src");
      saveState();
      renderApp();
      return;
    }
    var dagNode = t.closest("[data-dag-law]");
    if (dagNode) {
      state.selectedLawId = dagNode.getAttribute("data-dag-law");
      saveState();
      renderApp();
      return;
    }
    var shockBtn = t.closest("[data-shock-idx]");
    if (shockBtn) {
      state.selectedShockIdx = Number(shockBtn.getAttribute("data-shock-idx")) || 0;
      saveState();
      renderApp();
      return;
    }
    var arenaModeBtn = t.closest("[data-arena-mode]");
    if (arenaModeBtn) {
      state.arenaMode = arenaModeBtn.getAttribute("data-arena-mode");
      saveState();
      renderApp();
      return;
    }
    var pickLawBtn = t.closest("[data-pick-law]");
    if (pickLawBtn) {
      var lid = pickLawBtn.getAttribute("data-pick-law");
      var pos = pendingLaws.indexOf(lid);
      if (pos >= 0) { pendingLaws.splice(pos, 1); } else { pendingLaws.push(lid); }
      pickLawBtn.classList.toggle("picked", pendingLaws.indexOf(lid) >= 0);
      return;
    }
    var pickDecBtn = t.closest("[data-pick-dec]");
    if (pickDecBtn) {
      pendingDec = pickDecBtn.getAttribute("data-pick-dec");
      document.querySelectorAll("[data-pick-dec]").forEach(function (el) {
        el.classList.toggle("picked-decision", el.getAttribute("data-pick-dec") === pendingDec);
      });
      return;
    }
    if (t.id === "btn-submit-shock") {
      var sh = (REPORT.shocks || [])[state.selectedShockIdx];
      if (!sh) { return; }
      var expDec = expectedDecisionForShock(sh);
      var trig = shockTriggeredLaws(sh);
      var hits = trig.filter(function (l) { return pendingLaws.indexOf(l) >= 0; });
      var decOk = pendingDec === expDec && hits.length >= 1;
      state.solvedShocks[sh.shock_id] = {
        correct: decOk,
        pickedDecision: pendingDec,
        pickedLaws: pendingLaws.slice()
      };
      saveState();
      renderApp();
      return;
    }
    var cachonBtn = t.closest("[data-cachon-idx]");
    if (cachonBtn) {
      state.selectedContractIdx = Number(cachonBtn.getAttribute("data-cachon-idx")) || 0;
      saveState();
      renderApp();
      return;
    }
    if (t.id === "btn-reset-progress") {
      state.solvedShocks = {};
      state.t15Checks = [false, false, false, false, false];
      state.activeBranch = null;
      state.expandPanel = false;
      state.fanOpen = true;
      state.tourStep = -1;
      chatHistory = [];
      pendingLaws = [];
      pendingDec = "";
      saveState();
      renderApp();
      return;
    }
    if (t.id === "btn-copy-json") {
      var st = document.getElementById("copy-status");
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(JSON.stringify(REPORT, null, 2)).then(function () {
          if (st) { st.textContent = "JSON tecnico copiado al portapapeles."; }
        }).catch(function () {
          if (st) { st.textContent = "Portapapeles no disponible en este navegador; consulta trunk_demo.json."; }
        });
      } else if (st) {
        st.textContent = "Portapapeles no disponible en este navegador; consulta trunk_demo.json.";
      }
    }
  });

  document.addEventListener("change", function (ev) {
    var t = ev.target;
    if (t instanceof HTMLInputElement && t.hasAttribute("data-t15-idx")) {
      var idx = Number(t.getAttribute("data-t15-idx"));
      state.t15Checks[idx] = t.checked;
      saveState();
      renderApp();
    }
  });

  document.addEventListener("keydown", function (ev) {
    if (ev.target instanceof HTMLInputElement || ev.target instanceof HTMLTextAreaElement) { return; }
    if (ev.key === "Escape" && state.activeBranch !== null) {
      openNavTarget("fan");
      renderApp();
      return;
    }
    var tabKeys = { "1": "resumen", "2": "dag", "3": "arena", "4": "mesa", "5": "nivel0", "6": "eventos" };
    if (tabKeys[ev.key]) {
      openNavTarget(tabKeys[ev.key]);
      renderApp();
      return;
    }
    if (ev.key === "Enter" && ev.target instanceof Element) {
      var dagNode = ev.target.closest("[data-dag-law]");
      if (dagNode) {
        state.selectedLawId = dagNode.getAttribute("data-dag-law");
        saveState();
        renderApp();
      }
    }
  });

  renderApp();
})();
"""


def render_trunk_demo_html(report: dict[str, Any]) -> str:
    """Render deterministic, interactive, self-contained HTML decision cockpit."""
    mode_raw = str(report.get("mode", "demo"))
    json_payload = _safe_json_for_script(report)
    css = _ui_css_base() + _ui_css_orb_fan() + _ui_css_components()
    shell = _ui_shell_html(mode_raw, json_payload)
    script = (
        _ui_js_translations()
        + _ui_js_tour()
        + _ui_js_state()
        + _ui_js_sunburst_geometry()
        + _ui_js_orb_guide()
        + _ui_js_tabs_overview_dag()
        + _ui_js_arena_mesa()
        + _ui_js_level0_events()
    )
    return (
        "<!DOCTYPE html>\n"
        "<html lang=\"es\">\n"
        "<head>\n"
        "  <meta charset=\"utf-8\" />\n"
        "  <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />\n"
        "  <title>Narvi · Cockpit de Decision Acoplada</title>\n"
        "  <style>\n"
        f"{css}\n"
        "  </style>\n"
        "</head>\n"
        "<body>\n"
        f"{shell}\n"
        "<script>\n"
        f"{script}\n"
        "</script>\n"
        "</body>\n"
        "</html>\n"
    )
