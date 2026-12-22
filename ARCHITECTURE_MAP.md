# Architecture Map — Narvi Technical Evaluation Repository

This repository bundles the clean-room, synthetic-data evaluation snapshot of Narvi's deterministic supply-chain engine (`kern`), Procure-to-Pay control seam (`erp-control-seam`), unified executive governance dashboard (`narvi-plataforma`), and canonical hash-chained event contract (`contracts/event-envelope`).

All bundled fixtures are strictly synthetic (`procedencia.m5 == null`, zero external proprietary datasets, zero live ERP/LLM credentials required).

---

## 1. Module Inventory & Boundaries

| Component | Path | Purpose & Key Modules | Isolation / Guarantees |
|---|---|---|---|
| **Kern** | `kern/` | Deterministic supply-chain, inventory & pricing engine (`src/`), domain-agnostic fail-closed writeback control plane (`nosilo_core/`), natural-language/agent orchestrator (`scm_agent/`), background monitors (`jobs/`), FastAPI + Cockpit + MCP server (`webapp/app.py`, `webapp/mcp_server.py`, `webapp/cockpit.py`), warehouse/pack configs (`warehouse/`, `packs/`, `config/`, `data/`, `examples/`). | `nosilo_core` enforces approval/undo writeback gates (`tests/test_core_boundary.py`); deterministic financial/physical rules execute without requiring an LLM API key. |
| **ERP Control Seam** | `erp-control-seam/` | Standalone P2P control seam (**PO → Physical Receipt → 3-Way Match → External GL**) with SQLite WAL ledger, Ed25519 approval signatures, CaMeL taint isolation (`wire.py`), Level-0 ERP normalizers (`adapters/level0/`), live ERP connector stubs with fault injection (`adapters/live/`), `mesa_negociacion/`, and `narvi_taller/`. | Strict AST isolation from `kern` (`tests/test_mesa_negociacion.py`); exact integer/minor-unit currency arithmetic; conservative `NOT_EVALUABLE` / quarantine on dirty exports. |
| **Narvi Plataforma** | `narvi-plataforma/` | Browser-ready operational console (`index.html` compiled cleanly by `armar.py` from `fuentes/`), stdlib HTTP server (`servir.py`), synthetic run generator (`congelar_corrida.py`), multi-producer stream collector (`recolectar_eventos.py`, `leer_eventos.py`), and deterministic DLP egress gate (`egress_guard.py`, `cerebro.py`). | Runs 100% offline against bundled synthetic `corrida.json` + verified `eventos.json`; zero client-side build step. |
| **Event Envelope Contract** | `contracts/event-envelope/` | Standalone MIT-licensed canonical schema validator and hash-chain verifier (`envelope.py`) shared across producers via `event-envelope/1` JSONL streams. | Zero third-party dependencies; enforces strict chain integrity and rejects float serialization in envelope payloads. |

---

## 2. Portable Environment Configuration & Fallbacks

Hardcoded local paths have been refactored into relative workspace defaults with explicit environment-variable overrides:

- `NARVI_KERN_PATH`: path to `kern/` (defaults to `./kern`)
- `NARVI_SEAM_PATH`: path to `erp-control-seam/` (defaults to `./erp-control-seam`)
- `NARVI_MELLON_CONTRACT_PATH`: path to `contracts/event-envelope/envelope.py` (defaults cleanly relative)
- `NARVI_PYTHON_KERN`: Python executable used when spawning offline simulations (defaults to `sys.executable`)
- `NARVI_INTAKE_RELEASE_DIR`: optional directory containing native Rust `intake-rs` binaries. When absent (and no explicit `INTAKE_RS_DLL`/`INTAKE_RS_CLI` override points to a missing binary), `erp-control-seam/.../narvi_intake_bridge.py`, `narvi-plataforma/puente_intake.py`, and `kern/src/rust_intake_bridge.py` fall back cleanly to deterministic pure-Python implementations preserving `Decimal` currency conservation and SHA-256 pack verification.

---

## 3. Primary API & Interface Surfaces

- **Narvi Plataforma HTTP Server** (`python narvi-plataforma/servir.py --puerto 8775 --no-abrir`):
  - `GET /` — compiled operational governance dashboard
  - `GET /api/estado` — live run state and `procedencia` metadata (`procedencia.m5 == null` for synthetic evaluation)
  - `GET /api/intake/estado` — native Rust `intake-rs` availability probe (`{"disponible": false, "version": null}` in pure-Python standalone mode)
  - `POST /api/correr`, `POST /api/eventos`, `POST /api/preguntar` — local-host-only control endpoints guarded by `X-Narvi` header checks
- **Kern WebApp, Cockpit & MCP Server** (`kern/webapp/app.py`, `kern/webapp/mcp_server.py`):
  - ASGI FastAPI application exposing demo diagnostics, Cockpit approval/undo workflows (`T1`/`T2`/`T3`), job scheduling/monitors, deterministic DLP egress protection, and mounted `/mcp` FastMCP endpoints.
