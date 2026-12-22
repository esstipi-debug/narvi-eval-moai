# Narvi — Clean-Room Technical Evaluation Repository

> **Notice:** Proprietary codebase provided solely for time-limited, read-only technical evaluation by MoAI (`mo-ai.cl`). See [`EVALUATION_LICENSE.md`](EVALUATION_LICENSE.md) before inspecting or running this repository, and [`ARCHITECTURE_MAP.md`](ARCHITECTURE_MAP.md) for the module overview.

---

## Quickstart (3 Commands)

### 1. Create a virtual environment and install dependencies
```bash
python -m venv .venv && .venv/bin/python -m pip install --no-compile -r requirements-eval.txt
```
On Windows PowerShell:
```powershell
python -m venv .venv; .venv\Scripts\python.exe -m pip install --no-compile -r requirements-eval.txt
```

### 2. Run the full packaged verification suite
```bash
.venv/bin/python run_eval_tests.py
```
On Windows PowerShell:
```powershell
.venv\Scripts\python.exe run_eval_tests.py
```

### 3. Launch the Narvi Plataforma live UI & API (offline synthetic data)
```bash
.venv/bin/python narvi-plataforma/servir.py --puerto 8775 --no-abrir
```
On Windows PowerShell:
```powershell
.venv\Scripts\python.exe narvi-plataforma/servir.py --puerto 8775 --no-abrir
```
Once running, open `http://127.0.0.1:8775/` in a browser or inspect `GET /api/estado` (`procedencia.m5 == null`) and `GET /api/intake/estado`.
