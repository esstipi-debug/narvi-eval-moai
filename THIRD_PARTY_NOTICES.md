# Third-Party & Open-Source Notices

## 1. MIT-Licensed Shared Contract
- **`contracts/event-envelope/envelope.py`** — Copyright (c) 2026 Marcos Stipicich.  
  Licensed under the **MIT License**. See [`contracts/event-envelope/LICENSE`](contracts/event-envelope/LICENSE) for the full license text.

## 2. Public Statistical Reference Data
- **`erp-control-seam/docs/reference_data/hs6/HS.json`** — Pinned offline extract of the **United Nations Statistics Division (UNSD) — UN Comtrade Harmonized System (HS)** reference table (8,262 records; 6,897 6-digit headings; zero runtime network calls). See [`erp-control-seam/docs/reference_data/hs6/ATTRIBUTION.txt`](erp-control-seam/docs/reference_data/hs6/ATTRIBUTION.txt) and [`MANIFEST.json`](erp-control-seam/docs/reference_data/hs6/MANIFEST.json).

## 3. Open-Source Python Packages
Runtime and test execution in `requirements-eval.txt` rely on standard open-source Python packages from PyPI, including:
- Core numerical & tabular stack: `numpy`, `pandas`, `scipy`, `matplotlib`, `openpyxl`, `PyYAML`, `pydantic`, `cryptography`, `reportlab`, `pypdf`
- Time-series, matching & statistical extras: `statsforecast`, `statsmodels`, `pandera`, `pyarrow`, `rapidfuzz`, `python-stdnum`, `APScheduler`, `extruct`, `lxml`, `price-parser`, `chompjs`
- Web / protocol / testing tools: `fastapi`, `uvicorn`, `httpx`, `python-multipart`, `mcp`, `websockets`, `sentry-sdk`, `pytest`, `pytest-asyncio`, `hypothesis`

All packages remain governed by their respective upstream open-source licenses.
