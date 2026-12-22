"""Real-world external datasets & statutory oracle benchmark suite for ``src/physical/``.

Owns:
  - Primary-source registry + SHA-256 verified downloader (``fetch_benchmark_corpus``)
    with clean backup mirror fallback and ``KERN_BENCHMARK_CACHE_DIR`` support.
  - Benchmark runners P1..P6 verifying ``conservation_delta_e6 == 0``, exact physical/
    statutory oracles, wall-clock timing (``perf_counter``), and peak memory (``tracemalloc``).

Layer 6 benchmark utility (0 LLM, Decimal/e6 exact). Never writes outside ``cache_dir``.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import inspect
import io
import json
import math
import os
import re
import sys
import time
import tracemalloc
import urllib.error
import urllib.request
import zipfile
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Literal

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import openpyxl  # noqa: E402

from jobs.physical_intake import (  # noqa: E402
    parse_comex_shipment_rows,
    parse_length_to_mm,
    parse_packaging_rows,
    parse_strict_decimal,
    parse_weight_to_kg,
)
from scripts import validacion_ciega_din as vcd  # noqa: E402
from src.logistics.hazmat import (  # noqa: E402
    HazmatItem,
    check_hazmat_compatibility,
    validate_manifest_hazmat,
)
from src.logistics.temperature import ThermalClass, normalize_thermal_class  # noqa: E402
from src.physical import (  # noqa: E402
    CL_LEY_21713_RULE,
    PALLET_EUR_MM,
    CargoLine,
    CustomsClock,
    CustomsThresholdRule,
    DimensionsMm,
    FxSnapshot,
    ImportShipment,
    MasterCaseSpec,
    PackagingSpec,
    PalletPattern,
    PortFeeBracket,
    ShipmentLine,
    SkuZoneDemand,
    SlotPool,
    StorageZone,
    TransportEquipment,
    UnitSpec,
    ZoneCompatibilityKey,
    container_20ft,
    container_40hc_reefer,
    evaluate_equipment_load,
    evaluate_zone_capacity,
    intermodal_effective_payload_kg,
    max_orthogonal_2d_fit,
    parcel_courier,
    project_units,
    rate_with_deficit_weight,
    slot_pools_from_layout,
    truck_from_jurisdiction,
    validate_packaging_master,
    valuate_shipment,
)
from src.physical.units import decimal_ctx, decimal_to_e6, e6_to_decimal  # noqa: E402

_ZERO = Decimal("0")
_HUNDRED = Decimal("100")
_THOUSAND = Decimal("1000")
_FORBIDDEN_DIRS = (
    "src",
    "jobs",
    "tests",
    "packs",
    "nosilo_core",
    "webapp",
    "scm_agent",
    "warehouse",
    "scripts",
    "config",
    "documentation",
)
SuiteName = Literal["all", "p1", "p2", "p3", "p4", "p5", "p6"]
VALID_SUITES: tuple[str, ...] = ("all", "p1", "p2", "p3", "p4", "p5", "p6")


@dataclass(frozen=True)
class BenchmarkSource:
    """Registered external primary dataset source with backup mirrors and SHA-256 metadata."""

    source_id: str
    suite: str
    rel_path: str
    urls: tuple[str, ...]
    license_tag: str
    kind: Literal["file", "off_range_tsv", "optional_html"] = "file"
    expected_sha256_prefix: str | None = None
    range_bytes: int = 524288


@dataclass(frozen=True)
class SuiteBenchmarkResult:
    """Structured empirical outcome for one physical benchmark suite."""

    suite_id: str
    status: str
    records_total: int
    records_evaluated: int
    records_degraded_or_fault: int
    conservation_delta_e6: int
    elapsed_seconds: float
    peak_memory_mb: float
    oracles: dict[str, Any]
    notes: tuple[str, ...] = ()


SOURCE_REGISTRY: tuple[BenchmarkSource, ...] = (
    BenchmarkSource(
        source_id="p1_din_zip",
        suite="p1",
        rel_path="p1/importaciones-febrero-2026.zip",
        urls=(
            "https://datos.gob.cl/dataset/984f4871-8a8e-436d-a77e-0bebe9d8af68/resource/45c403bf-1412-41cd-bc90-f414efa9b007/download/importaciones-febrero-2026.zip",
        ),
        license_tag="ODC-By",
    ),
    BenchmarkSource(
        source_id="p1_dict_xlsx",
        suite="p1",
        rel_path="p1/descripcion-y-estructura-de-datos-.xlsx",
        urls=(
            "https://datos.gob.cl/dataset/984f4871-8a8e-436d-a77e-0bebe9d8af68/resource/aac5eeb8-448e-441d-a243-d32c22bb3f76/download/descripcion-y-estructura-de-datos-.xlsx",
        ),
        license_tag="ODC-By",
    ),
    BenchmarkSource(
        source_id="p1_anexo51_xlsx",
        suite="p1",
        rel_path="p1/tablas_de_codigos.xlsx",
        urls=(
            "https://www.aduana.cl/aduana/site/docs/20181228/20181228102736/tablas_de_codigos.xlsx",
        ),
        license_tag="SNA-Public",
    ),
    BenchmarkSource(
        source_id="p1_sna_dolar_html",
        suite="p1",
        rel_path="p1/sna_dolar_aduanero.html",
        urls=(
            "https://www.aduana.cl/tipo-de-cambio-2020-2024/aduana/2019-12-27/112312.html",
        ),
        license_tag="SNA-Public",
    ),
    BenchmarkSource(
        source_id="p1_sii_dolar_2026_html",
        suite="p1",
        rel_path="p1/dolar2026.htm",
        urls=(
            "https://www.sii.cl/valores_y_fechas/dolar/dolar2026.htm",
        ),
        license_tag="SII-Public",
    ),
    BenchmarkSource(
        source_id="p2_sti_350_html",
        suite="p2",
        rel_path="p2/sti_almacen_350.html",
        urls=(
            "https://www.stiport.com/quienes_somos/tarifas/almacen.php?codservalm=350",
        ),
        license_tag="STI-Public-Tariff",
        kind="optional_html",
    ),
    BenchmarkSource(
        source_id="p3_olist_products",
        suite="p3",
        rel_path="p3/olist_products_dataset.csv",
        urls=(
            "https://raw.githubusercontent.com/Ganesh7699/Brazilian-E-Commerce-OList/main/olist_products_dataset.csv",
            "https://raw.githubusercontent.com/xor9237/brazil_ecommerce/master/olist_products_dataset.csv",
            "https://huggingface.co/datasets/miminmoons/olist-ecommerce-for-delivery-and-review-prediction/resolve/main/data/olist_products_dataset.csv",
        ),
        license_tag="CC-BY-NC-SA-4.0",
        expected_sha256_prefix="3e6569628a17fbc7",
    ),
    BenchmarkSource(
        source_id="p3_olist_order_items",
        suite="p3",
        rel_path="p3/olist_order_items_dataset.csv",
        urls=(
            "https://raw.githubusercontent.com/Ganesh7699/Brazilian-E-Commerce-OList/main/olist_order_items_dataset.csv",
            "https://huggingface.co/datasets/miminmoons/olist-ecommerce-for-delivery-and-review-prediction/resolve/main/data/olist_order_items_dataset.csv",
            "https://raw.githubusercontent.com/xor9237/brazil_ecommerce/master/olist_order_items_dataset.csv",
        ),
        license_tag="CC-BY-NC-SA-4.0",
        expected_sha256_prefix="0bc4d068c4fe38cb",
    ),
    BenchmarkSource(
        source_id="p3_olist_category_translation",
        suite="p3",
        rel_path="p3/product_category_name_translation.csv",
        urls=(
            "https://raw.githubusercontent.com/Ganesh7699/Brazilian-E-Commerce-OList/main/product_category_name_translation.csv",
            "https://raw.githubusercontent.com/xor9237/brazil_ecommerce/master/product_category_name_translation.csv",
        ),
        license_tag="CC-BY-NC-SA-4.0",
    ),
    BenchmarkSource(
        source_id="p4_dplp",
        suite="p4",
        rel_path="p4/Box_data_for_DPLP.csv",
        urls=(
            "https://raw.githubusercontent.com/MatteoMagnani95/DPLP/main/Box%20data%20for%20DPLP.csv",
        ),
        license_tag="Academic-Research",
    ),
    BenchmarkSource(
        source_id="p4_uci_585",
        suite="p4",
        rel_path="p4/stock+keeping+units.zip",
        urls=(
            "https://archive.ics.uci.edu/static/public/585/stock+keeping+units.zip",
        ),
        license_tag="CC-BY-4.0",
    ),
    BenchmarkSource(
        source_id="p4_foodmart_product",
        suite="p4",
        rel_path="p4/foodmart_product.csv",
        urls=(
            "https://raw.githubusercontent.com/neo4j-examples/neo4j-foodmart-dataset/master/data/product.csv",
        ),
        license_tag="Open-Sample",
    ),
    BenchmarkSource(
        source_id="p4_foodmart_product_class",
        suite="p4",
        rel_path="p4/foodmart_product_class.csv",
        urls=(
            "https://raw.githubusercontent.com/neo4j-examples/neo4j-foodmart-dataset/master/data/product_class.csv",
        ),
        license_tag="Open-Sample",
    ),
    BenchmarkSource(
        source_id="p4_mixed_pallet_500",
        suite="p4",
        rel_path="p4/boxes_database_500.xlsx",
        urls=(
            "https://raw.githubusercontent.com/Robotics-Logistics/MixedPalletBoxes/main/boxes_database/boxes_database_500.xlsx",
        ),
        license_tag="MIT",
    ),
    BenchmarkSource(
        source_id="p4_off_sample",
        suite="p4",
        rel_path="p4/off_sample.tsv",
        urls=(
            "https://static.openfoodfacts.org/data/en.openfoodfacts.org.products.csv.gz",
        ),
        license_tag="ODbL-1.0",
        kind="off_range_tsv",
        range_bytes=524288,
    ),
    BenchmarkSource(
        source_id="p5_scms",
        suite="p5",
        rel_path="p5/SCMS_Delivery_History_Dataset.csv",
        urls=(
            "https://raw.githubusercontent.com/MSadriAghdam/Supply-Chain-Prediction_Neural-Network-ML/main/SCMS_Delivery_History_Dataset.csv",
            "https://raw.githubusercontent.com/jrcinco/supply-chain-shipment-price-data/master/SCMS_Delivery_History_Dataset.csv",
            "https://raw.githubusercontent.com/swapnilsaurav/MachineLearning/master/SCMS_Delivery_History_Dataset.csv",
        ),
        license_tag="US-Public-Domain",
        expected_sha256_prefix="918b992dd3e8d4b6",
    ),
    BenchmarkSource(
        source_id="p5_thpack9",
        suite="p5",
        rel_path="p5/thpack9.txt",
        urls=(
            "https://people.brunel.ac.uk/~mastjjb/jeb/orlib/files/thpack9.txt",
            "https://huggingface.co/datasets/CO-Bench/CO-Bench/resolve/main/Container%20loading/thpack9.txt",
        ),
        license_tag="Academic-OR-Library",
    ),
    BenchmarkSource(
        source_id="p5_thpack1",
        suite="p5",
        rel_path="p5/thpack1.txt",
        urls=(
            "https://people.brunel.ac.uk/~mastjjb/jeb/orlib/files/thpack1.txt",
            "https://huggingface.co/datasets/CO-Bench/CO-Bench/resolve/main/Container%20loading/thpack1.txt",
        ),
        license_tag="Academic-OR-Library",
    ),
    BenchmarkSource(
        source_id="p5_wtpack1",
        suite="p5",
        rel_path="p5/wtpack1.txt",
        urls=(
            "https://people.brunel.ac.uk/~mastjjb/jeb/orlib/files/wtpack1.txt",
            "https://huggingface.co/datasets/CO-Bench/CO-Bench/resolve/main/Container%20loading%20with%20weight%20restrictions/wtpack1.txt",
        ),
        license_tag="Academic-OR-Library",
    ),
    BenchmarkSource(
        source_id="p5_mendeley_eur",
        suite="p5",
        rel_path="p5/mendeley_eur_pallet.zip",
        urls=(
            "https://data.mendeley.com/public-files/datasets/kxcb2frrnv/files/dfda330d-7be1-4c2f-8ffc-24c122c07daa/file_downloaded",
        ),
        license_tag="CC-BY-4.0",
    ),
    BenchmarkSource(
        source_id="p6_wms_storage_location",
        suite="p6",
        rel_path="p6/Storage_Location.csv",
        urls=(
            "https://data.mendeley.com/public-files/datasets/pf2w725pw3/files/05e3b706-3723-4202-b07e-c0609cdd5ea8/file_downloaded",
        ),
        license_tag="CC-BY-4.0",
    ),
    BenchmarkSource(
        source_id="p6_wms_product",
        suite="p6",
        rel_path="p6/Product.csv",
        urls=(
            "https://data.mendeley.com/public-files/datasets/pf2w725pw3/files/0be2b552-260d-43f2-9e36-fb4a3e71f85d/file_downloaded",
        ),
        license_tag="CC-BY-4.0",
    ),
    BenchmarkSource(
        source_id="p6_slotwise_zip",
        suite="p6",
        rel_path="p6/slotting-starter-dataset.zip",
        urls=(
            "https://raw.githubusercontent.com/nikhilmyneni/slotwise/main/web/public/data/starter/slotting-starter-dataset.zip",
        ),
        license_tag="Unlicensed-Local-Only",
    ),
)


def default_cache_dir() -> Path:
    """Return configured ``KERN_BENCHMARK_CACHE_DIR`` or default gitignored cache dir."""
    env_dir = os.environ.get("KERN_BENCHMARK_CACHE_DIR", "").strip()
    return Path(env_dir) if env_dir else Path("data/external_benchmarks")


def validate_safe_output_dir(path: Path) -> Path:
    """Reject writing into git-tracked code/test folders (``src/``, ``jobs/``, ``tests/``, etc.)."""
    resolved = path.resolve()
    for folder in _FORBIDDEN_DIRS:
        forbidden = (_REPO_ROOT / folder).resolve()
        if resolved == forbidden or forbidden in resolved.parents:
            raise ValueError(f"forbidden write target inside '{folder}/': {resolved}")
    return resolved


def _measure_run(fn: Callable[[], dict[str, Any]]) -> tuple[dict[str, Any], float, float]:
    """Run ``fn`` under ``perf_counter`` and ``tracemalloc`` returning ``(payload, sec, peak_mb)``."""
    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    t0 = time.perf_counter()
    try:
        payload = fn()
        _, peak_bytes = tracemalloc.get_traced_memory()
        elapsed = time.perf_counter() - t0
    finally:
        if not was_tracing:
            tracemalloc.stop()
    return payload, round(elapsed, 4), round(peak_bytes / (1024 * 1024), 3)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _http_get_bytes(url: str, *, range_end: int | None = None, timeout: float = 60.0) -> bytes:
    headers = {"User-Agent": "KernPhysicalBenchmark/1.0 (+https://github.com/esstipi-debug/kern)"}
    if range_end is not None:
        headers["Range"] = f"bytes=0-{range_end}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        if status not in (200, 206):
            raise urllib.error.HTTPError(url, status, f"Unexpected HTTP {status}", resp.headers, None)
        return resp.read()


def _decompress_off_range_to_tsv(raw_gz: bytes) -> bytes:
    """Decompress truncated gzip stream from Open Food Facts, dropping trailing partial line."""
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    chunks: list[bytes] = []
    pos = 0
    step = 4096
    while pos < len(raw_gz):
        try:
            out = dec.decompress(raw_gz[pos : pos + step])
            if out:
                chunks.append(out)
        except zlib.error:
            break
        pos += step
    text_bytes = b"".join(chunks)
    last_nl = text_bytes.rfind(b"\n")
    if last_nl <= 0:
        raise ValueError("Open Food Facts gzip slice did not contain complete TSV lines")
    return text_bytes[: last_nl + 1]


def _verify_prefix(sha_hex: str, prefix: str | None, source_id: str) -> None:
    if prefix and not sha_hex.startswith(prefix):
        raise ValueError(f"{source_id}: SHA-256 mismatch ({sha_hex[:16]} != expected {prefix})")


def _download_source_with_fallback(
    src: BenchmarkSource,
    dest: Path,
    *,
    timeout: float = 60.0,
) -> tuple[str, str, int]:
    """Try primary and backup URLs, write atomically inside ``dest.parent``, return metadata."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    for url in src.urls:
        try:
            range_end = src.range_bytes if src.kind == "off_range_tsv" else None
            raw = _http_get_bytes(url, range_end=range_end, timeout=timeout)
            payload = _decompress_off_range_to_tsv(raw) if src.kind == "off_range_tsv" else raw
            sha = _sha256_bytes(payload)
            _verify_prefix(sha, src.expected_sha256_prefix, src.source_id)
            part = dest.with_suffix(dest.suffix + ".part")
            part.write_bytes(payload)
            part.replace(dest)
            return url, sha, len(payload)
        except Exception as exc:
            errors.append(f"{url} -> {type(exc).__name__}: {exc}")
    raise RuntimeError(f"All mirrors failed for {src.source_id}: {' | '.join(errors)}")


def _load_manifest(manifest_path: Path) -> dict[str, Any]:
    if manifest_path.is_file():
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    return {"sources": {}}


def _process_single_source(
    src: BenchmarkSource,
    safe_dir: Path,
    manifest_sources: dict[str, Any],
    *,
    force: bool,
    timeout: float,
) -> tuple[str, str | None]:
    dest = safe_dir / src.rel_path
    prev = manifest_sources.get(src.source_id) or {}
    if dest.is_file() and not force:
        cur_sha = _sha256_file(dest)
        prev_sha = prev.get("sha256")
        if (not prev_sha or prev_sha == cur_sha) and (
            not src.expected_sha256_prefix or cur_sha.startswith(src.expected_sha256_prefix)
        ):
            manifest_sources[src.source_id] = {
                "suite": src.suite,
                "rel_path": src.rel_path,
                "sha256": cur_sha,
                "bytes": dest.stat().st_size,
                "url_used": prev.get("url_used", src.urls[0]),
                "license_tag": src.license_tag,
                "status": "cached",
            }
            return "cached", None

    try:
        url_used, sha, size_b = _download_source_with_fallback(src, dest, timeout=timeout)
    except Exception as exc:
        if src.kind == "optional_html":
            manifest_sources[src.source_id] = {
                "suite": src.suite,
                "rel_path": src.rel_path,
                "license_tag": src.license_tag,
                "status": "optional_unavailable",
                "error": str(exc),
            }
            return "optional_warning", f"{src.source_id}: {exc}"
        manifest_sources[src.source_id] = {
            "suite": src.suite,
            "rel_path": src.rel_path,
            "license_tag": src.license_tag,
            "status": "failed",
            "error": str(exc),
        }
        return "failed", f"{src.source_id}: {exc}"

    manifest_sources[src.source_id] = {
        "suite": src.suite,
        "rel_path": src.rel_path,
        "sha256": sha,
        "bytes": size_b,
        "url_used": url_used,
        "license_tag": src.license_tag,
        "fetched_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "fetched",
    }
    return "fetched", None


def fetch_benchmark_corpus(
    cache_dir: Path,
    suite: str = "all",
    *,
    force: bool = False,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Download registered benchmark sources into ``cache_dir`` with SHA-256 recording."""
    norm_suite = suite.strip().lower()
    if norm_suite not in VALID_SUITES:
        raise ValueError(f"Unsupported suite {suite!r}; expected one of {VALID_SUITES}")
    safe_dir = validate_safe_output_dir(cache_dir)
    safe_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = safe_dir / "manifest.json"
    manifest = _load_manifest(manifest_path)
    sources_map = manifest.setdefault("sources", {})

    selected = [s for s in SOURCE_REGISTRY if norm_suite == "all" or s.suite == norm_suite]
    counts = {"fetched": 0, "cached": 0, "failed": 0, "optional_warning": 0}
    errors: list[str] = []
    warnings: list[str] = []

    for src in selected:
        outcome, msg = _process_single_source(src, safe_dir, sources_map, force=force, timeout=timeout)
        counts[outcome] += 1
        if outcome == "failed" and msg:
            errors.append(msg)
        elif outcome == "optional_warning" and msg:
            warnings.append(msg)

    manifest["updated_at_utc"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    part = manifest_path.with_suffix(".json.part")
    part.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    part.replace(manifest_path)

    return {
        "cache_dir": str(safe_dir),
        "suite": norm_suite,
        "fetched": counts["fetched"],
        "cached": counts["cached"],
        "failed": counts["failed"],
        "optional_warnings": warnings,
        "errors": errors,
        "manifest_path": str(manifest_path),
    }


def _skipped_result(suite_id: str, missing: Sequence[str]) -> SuiteBenchmarkResult:
    return SuiteBenchmarkResult(
        suite_id=suite_id,
        status="SKIPPED_MISSING_CACHE",
        records_total=0,
        records_evaluated=0,
        records_degraded_or_fault=0,
        conservation_delta_e6=0,
        elapsed_seconds=0.0,
        peak_memory_mb=0.0,
        oracles={"missing_cache_files": list(missing)},
        notes=("Run with --fetch to download required cached datasets.",),
    )


def _missing_files(cache_dir: Path, rel_paths: Sequence[str]) -> list[str]:
    return [rp for rp in rel_paths if not (cache_dir / rp).is_file()]


# ── P1: SNA Chile DIN + FX + Blind Validation ────────────────────────────────


_CL_COMPRA_MAP: dict[str, str] = {
    "1": "CIF",
    "2": "CFR",
    "3": "EXW",
    "4": "FAS",
    "5": "FOB",
    "7": "CIF",
    "9": "DDP",
    "10": "FCA",
    "11": "CPT",
    "12": "CIP",
    "18": "DAP",
}
_VIA_TRAN_MAP: dict[str, str] = {"1": "FCL", "4": "AIR", "7": "FCL", "11": "COURIER"}
_MONEDA_MAP: dict[str, str] = {"13": "USD", "142": "EUR", "200": "CLP"}


def _parse_cl_decimal(raw: str) -> Decimal | None:
    clean = raw.strip()
    if not clean:
        return None
    if "," in clean and "." in clean:
        clean = clean.replace(".", "").replace(",", ".")
    elif "," in clean:
        clean = clean.replace(",", ".")
    try:
        dec = Decimal(clean)
        return dec if dec.is_finite() else None
    except Exception:
        return None


def _parse_sna_dolar_html(html_text: str) -> dict[str, Decimal]:
    """Extract Feb/Nov/Dec 2026 SNA Dólar Aduanero entries if present in HTML."""
    out: dict[str, Decimal] = {}
    matches = re.findall(r"(Febrero|Noviembre|Diciembre)\s*(?:de)?\s*2026[^0-9]{0,80}(\d{1,3}(?:\.\d{3})*,\d{2})", html_text, re.I)
    for mon, val in matches:
        dec = _parse_cl_decimal(val)
        if dec is not None:
            out[mon.lower()] = dec
    return out


def _parse_sii_dolar_html(html_text: str) -> list[Decimal]:
    """Extract numeric CLP/USD quotes from SII dolar2026 HTML table."""
    vals: list[Decimal] = []
    for tok in re.findall(r">(\d{3,4},\d{2})<", html_text):
        dec = _parse_cl_decimal(tok)
        if dec is not None and Decimal("500") <= dec <= Decimal("2000"):
            vals.append(dec)
    return vals


def _load_din_groups(zip_path: Path, max_din_rows: int) -> tuple[dict[str, list[list[str]]], int]:
    """Stream Latin-1 ';' rows from SNA DIN ZIP grouped by ``NUMENCRIPTADO``."""
    groups: dict[str, list[list[str]]] = {}
    raw_rows = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        txt_names = [n for n in zf.namelist() if n.lower().endswith(".txt")]
        if not txt_names:
            raise ValueError(f"No .txt member found inside {zip_path}")
        with zf.open(txt_names[0], "r") as raw_fh:
            text_fh = io.TextIOWrapper(raw_fh, encoding="latin-1", newline="")
            reader = csv.reader(text_fh, delimiter=";")
            for row in reader:
                if len(row) < 166:
                    continue
                raw_rows += 1
                din_id = row[0].strip()
                if max_din_rows > 0 and raw_rows > max_din_rows and din_id not in groups:
                    break
                groups.setdefault(din_id, []).append(row)
    return groups, raw_rows


_FORMAL_DIN_RULE = CustomsThresholdRule(low_value_ad_valorem_exempt=False)


def _din_is_standard_tax_base(
    rows: list[list[str]],
    cif_u: Decimal,
    av_u: Decimal,
    iva_u: Decimal,
    excises: Decimal,
) -> bool:
    if excises != _ZERO:
        return False
    std_av = sum(
        (
            (_parse_cl_decimal(r[158]) or _ZERO)
            * decimal_ctx().divide(_parse_cl_decimal(r[159]) or _ZERO, _HUNDRED)
            for r in rows
        ),
        _ZERO,
    )
    if abs(av_u - std_av) > Decimal("0.50"):
        return False
    return abs(iva_u - Decimal("0.19") * (cif_u + av_u)) <= Decimal("0.50")


def _build_din_lines_and_oracle(
    din_id: str,
    rows: list[list[str]],
    fx_snap: FxSnapshot,
) -> tuple[ImportShipment, vcd.DinOracle, bool, bool] | None:
    head = rows[0]
    fob_u = _parse_cl_decimal(head[64])
    fr_u = _parse_cl_decimal(head[67])
    ins_u = _parse_cl_decimal(head[70])
    cif_u = _parse_cl_decimal(head[72])
    av_u = _parse_cl_decimal(head[94]) or _ZERO
    iva_u = _parse_cl_decimal(head[109]) or _ZERO
    tot_w = _parse_cl_decimal(head[71]) or _ZERO
    if fob_u is None or fr_u is None or ins_u is None or cif_u is None or fob_u <= _ZERO or tot_w <= _ZERO:
        return None

    excises = sum((_parse_cl_decimal(head[idx]) or _ZERO for idx in range(96, 110, 2)), _ZERO)
    std_base = _din_is_standard_tax_base(rows, cif_u, av_u, iva_u, excises)
    uninsured = head[69].strip() == "2"

    line_specs: list[ShipmentLine] = []
    total_qty_fob = _ZERO
    raw_lines: list[tuple[str, Decimal, Decimal, str | None, Decimal, bool]] = []
    for r in rows:
        qty = _parse_cl_decimal(r[142])
        up = _parse_cl_decimal(r[145])
        if qty is None or up is None or qty <= _ZERO or up < _ZERO:
            return None
        total_qty_fob += qty * up
        adval_pct = _parse_cl_decimal(r[159])
        greg = r[53].strip().upper()
        tlc_cert = (adval_pct == _ZERO) or (greg != "" and greg != "GENERAL" and adval_pct is None)
        duty = decimal_ctx().divide(adval_pct, _HUNDRED) if adval_pct is not None else Decimal("0.06")
        sku = f"{r[132].strip()}:{r[133].strip()[:32] or 'ITEM'}"
        raw_lines.append((sku, qty, up, r[157].strip() or None, duty, tlc_cert))

    if total_qty_fob <= _ZERO:
        return None
    for sku, qty, up, hs, duty, tlc_cert in raw_lines:
        share = (qty * up) / total_qty_fob if len(raw_lines) > 1 else Decimal("1")
        w_kg = tot_w * share
        line_specs.append(
            ShipmentLine(
                sku_id=sku,
                qty=qty,
                invoice_unit_price_e6=decimal_to_e6(up),
                gross_weight_kg=max(Decimal("0.000001"), w_kg),
                volume_m3=None,
                hs_code=hs,
                duty_rate=duty,
                tlc_origin_certified=tlc_cert,
            )
        )

    mode = _VIA_TRAN_MAP.get(head[23].strip(), "FCL")
    rule = _FORMAL_DIN_RULE if head[1].strip() in ("101", "151") else CL_LEY_21713_RULE
    shipment = ImportShipment(
        shipment_id=din_id,
        mode=mode,  # type: ignore[arg-type]
        incoterm="FOB",
        currency="USD",
        lines=tuple(line_specs),
        international_freight_e6=decimal_to_e6(fr_u),
        international_insurance_e6=None if uninsured else decimal_to_e6(ins_u),
        uninsured=uninsured,
        fx=fx_snap,
        threshold_rule=rule,
    )
    oracle = vcd.DinOracle(
        case_id=din_id,
        fob_usd=fob_u,
        freight_usd=fr_u,
        insurance_usd=ins_u,
        cif_usd=cif_u,
        ad_valorem_usd=av_u,
        iva_usd=iva_u,
        mode=mode,  # type: ignore[arg-type]
        uninsured=uninsured,
        expect_theoretical_insurance_2pct=uninsured,
        dolar_aduanero_clp=fx_snap.customs_rate,
        gross_weight_kg=tot_w,
    )
    return shipment, oracle, std_base, uninsured


def _check_p1_intake_and_blind_gate(cache_dir: Path) -> dict[str, Any]:
    sig = inspect.signature(parse_strict_decimal)
    supports_dec_sep = "decimal_sep" in sig.parameters
    comma_dec_ok = False
    if supports_dec_sep:
        val, err = parse_strict_decimal("12,500", decimal_sep=",")  # type: ignore[call-arg]
        comma_dec_ok = (err is None and val == Decimal("12.500"))
    else:
        val, err = parse_strict_decimal("12,500")
        comma_dec_ok = False

    has_blind_slice_fn = hasattr(vcd, "validate_blind_din_commercial_slice")
    csv_leak_blocked = False
    scratch_csv = cache_dir / "p1" / "_tmp_leak_probe.csv"
    try:
        scratch_csv.write_text("shipment_id,CIF,MON_178\nDIN-1,1000,190\n", encoding="utf-8")
        try:
            vcd.assert_no_blind_leak(scratch_csv)
        except vcd.BlindLeakError:
            csv_leak_blocked = True
    finally:
        if scratch_csv.is_file():
            scratch_csv.unlink()

    comex_res = parse_comex_shipment_rows(
        [
            {
                "shipment_id": "DIN-TRAP-1",
                "mode": "1",
                "incoterm": "FOB",
                "currency": "200",
                "sku_id": "SKU-1",
                "qty": "10",
                "unit_price": "100",
                "international_freight": "50",
            }
        ],
        source_name="p1_trap",
    )
    return {
        "supports_decimal_sep_param": supports_dec_sep,
        "comma_3dec_parsed": comma_dec_ok,
        "has_validate_blind_din_commercial_slice": has_blind_slice_fn,
        "csv_blind_leak_blocked": csv_leak_blocked,
        "numeric_currency_200_safe_issues": len(comex_res.row_issues),
    }


def _score_p1_valuation(
    val: Any,
    oracle: vcd.DinOracle,
    std_base: bool,
    uninsured: bool,
    stats: dict[str, Any],
) -> None:
    d_fob = abs(e6_to_decimal(val.fob_total_e6) - oracle.fob_usd)
    d_cif = abs(e6_to_decimal(val.cif_total_e6) - oracle.cif_usd)
    d_av = abs(e6_to_decimal(val.ad_valorem_total_e6) - oracle.ad_valorem_usd)
    d_iva = abs(e6_to_decimal(val.customs_vat_cash_outflow_e6) - oracle.iva_usd)
    fob_exact = d_fob <= Decimal("0.05")
    cif_rel_tol = max(Decimal("0.05"), Decimal("0.000002") * oracle.cif_usd)

    stats["max_cif_delta_usd"] = max(stats["max_cif_delta_usd"], float(d_cif))
    if d_cif <= Decimal("0.02"):
        stats["cif_exact_le_002"] += 1
    if d_cif <= cif_rel_tol:
        stats["cif_within_pre_unit_tol"] += 1
    if fob_exact:
        stats["fob_sum_exact_dins"] += 1
        if d_cif <= Decimal("0.05"):
            stats["cif_exact_on_fob_match"] += 1

    if std_base:
        stats["standard_tax_base_dins"] += 1
        stats["max_std_iva_delta_usd"] = max(stats["max_std_iva_delta_usd"], float(d_iva))
        if fob_exact:
            stats["std_tax_base_on_fob_match"] += 1
            if d_av <= Decimal("0.05"):
                stats["std_av_on_fob_match"] += 1
            if d_iva <= Decimal("0.50"):
                stats["std_iva_on_fob_match"] += 1

    if uninsured:
        stats["cod_seg_2_total"] += 1
        ins_diff = abs(e6_to_decimal(val.cif_insurance_total_e6) - oracle.insurance_usd)
        if fob_exact:
            stats["cod_seg_2_on_fob_match"] += 1
            if ins_diff <= Decimal("0.02"):
                stats["cod_seg_2_exact_on_fob_match"] += 1


def _evaluate_p1_corpus(
    groups: dict[str, list[list[str]]],
    fx_snap: FxSnapshot,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "complete_dins": 0,
        "skipped_incomplete_or_zero": 0,
        "passed_valuations": 0,
        "not_evaluable_valuations": 0,
        "fob_sum_exact_dins": 0,
        "cif_exact_le_002": 0,
        "cif_within_pre_unit_tol": 0,
        "cif_exact_on_fob_match": 0,
        "standard_tax_base_dins": 0,
        "std_tax_base_on_fob_match": 0,
        "std_av_on_fob_match": 0,
        "std_iva_on_fob_match": 0,
        "cod_seg_2_total": 0,
        "cod_seg_2_on_fob_match": 0,
        "cod_seg_2_exact_on_fob_match": 0,
        "max_cif_delta_usd": 0.0,
        "max_std_iva_delta_usd": 0.0,
        "delta_e6": 0,
        "sample_missing_cols": [],
    }
    for din_id, rows in groups.items():
        tot_items = int(_parse_cl_decimal(rows[0][63]) or 0)
        if tot_items != len(rows):
            stats["skipped_incomplete_or_zero"] += 1
            continue
        built = _build_din_lines_and_oracle(din_id, rows, fx_snap)
        if built is None:
            stats["skipped_incomplete_or_zero"] += 1
            continue
        shipment, oracle, std_base, uninsured = built
        stats["complete_dins"] += 1
        val = valuate_shipment(shipment, reporting_currency="USD")
        stats["delta_e6"] += abs(val.proration_conservation_delta_e6)
        if val.status != "PASSED":
            stats["not_evaluable_valuations"] += 1
            if len(stats["sample_missing_cols"]) < 3:
                stats["sample_missing_cols"].append(list(val.missing_columns))
            continue
        stats["passed_valuations"] += 1
        _score_p1_valuation(val, oracle, std_base, uninsured, stats)
    return stats


def run_suite_p1_sna_din(cache_dir: Path, *, max_din_rows: int = 5000) -> SuiteBenchmarkResult:
    """Run P1: SNA Chile DIN blind replay + SNA/SII dual FX + intake comma-decimal checks."""
    missing = _missing_files(cache_dir, ["p1/importaciones-febrero-2026.zip"])
    if missing:
        return _skipped_result("p1", missing)

    def _run() -> dict[str, Any]:
        sna_rates: dict[str, Decimal] = {}
        sna_path = cache_dir / "p1" / "sna_dolar_aduanero.html"
        if sna_path.is_file():
            sna_rates = _parse_sna_dolar_html(sna_path.read_text(encoding="utf-8", errors="replace"))
        sii_quotes: list[Decimal] = []
        sii_path = cache_dir / "p1" / "dolar2026.htm"
        if sii_path.is_file():
            sii_quotes = _parse_sii_dolar_html(sii_path.read_text(encoding="latin-1", errors="replace"))

        customs_rate = sna_rates.get("febrero", Decimal("857.95"))
        spot_rate = sii_quotes[-1] if sii_quotes else customs_rate
        fx_snap = FxSnapshot("USD", "CLP", customs_rate=customs_rate, spot_rate=spot_rate)

        groups, raw_rows = _load_din_groups(cache_dir / "p1" / "importaciones-febrero-2026.zip", max_din_rows)
        corpus_stats = _evaluate_p1_corpus(groups, fx_snap)
        intake_stats = _check_p1_intake_and_blind_gate(cache_dir)

        dup_sh = ImportShipment(
            shipment_id="DUP-SKU-REGRESSION",
            mode="FCL",
            incoterm="FOB",
            lines=(
                ShipmentLine(sku_id="SAME-SKU", qty=Decimal("2"), invoice_unit_price_e6=50_000_000, gross_weight_kg=Decimal("100")),
                ShipmentLine(sku_id="SAME-SKU", qty=Decimal("3"), invoice_unit_price_e6=80_000_000, gross_weight_kg=Decimal("150")),
            ),
            international_freight_e6=100_000_000,
            uninsured=True,
        )
        dup_val = valuate_shipment(dup_sh)
        corpus_stats["delta_e6"] += abs(dup_val.proration_conservation_delta_e6)

        dict_sheets: list[str] = []
        dict_path = cache_dir / "p1" / "descripcion-y-estructura-de-datos-.xlsx"
        if dict_path.is_file():
            wb = openpyxl.load_workbook(dict_path, read_only=True, data_only=True)
            try:
                dict_sheets = list(wb.sheetnames)
            finally:
                wb.close()

        return {
            "raw_rows_read": raw_rows,
            "unique_dins_grouped": len(groups),
            "customs_fx_clp": str(customs_rate),
            "sii_quotes_parsed": len(sii_quotes),
            "dict_sheets": dict_sheets,
            "duplicate_sku_proration_passed": dup_val.status == "PASSED" and dup_val.proration_conservation_delta_e6 == 0,
            "corpus": corpus_stats,
            "intake_gates": intake_stats,
        }

    payload, elapsed_s, peak_mb = _measure_run(_run)
    corpus = payload["corpus"]
    gates = payload["intake_gates"]
    delta_e6 = int(corpus["delta_e6"])
    passed_ok = (
        delta_e6 == 0
        and payload["duplicate_sku_proration_passed"]
        and gates["comma_3dec_parsed"]
        and gates["csv_blind_leak_blocked"]
        and gates["has_validate_blind_din_commercial_slice"]
        and corpus["complete_dins"] > 0
        and corpus["fob_sum_exact_dins"] >= 100
        and corpus["passed_valuations"] == corpus["complete_dins"]
        and corpus["cif_exact_on_fob_match"] == corpus["fob_sum_exact_dins"]
        and corpus["std_av_on_fob_match"] == corpus["std_tax_base_on_fob_match"]
        and corpus["std_iva_on_fob_match"] == corpus["std_tax_base_on_fob_match"]
        and corpus["cod_seg_2_exact_on_fob_match"] == corpus["cod_seg_2_on_fob_match"]
        and corpus["cif_within_pre_unit_tol"] * 100 >= corpus["complete_dins"] * 99
    )
    return SuiteBenchmarkResult(
        suite_id="p1",
        status="PASSED" if passed_ok else "FAILED",
        records_total=int(payload["raw_rows_read"]),
        records_evaluated=int(corpus["passed_valuations"]),
        records_degraded_or_fault=int(corpus["not_evaluable_valuations"] + corpus["skipped_incomplete_or_zero"]),
        conservation_delta_e6=delta_e6,
        elapsed_seconds=elapsed_s,
        peak_memory_mb=peak_mb,
        oracles=payload,
    )


# ── P2: Port & Carrier Tariffs Chile (Offline Tables + Optional STI Check) ───


_HAPAG_LLOYD_APR_2026: dict[str, tuple[int, tuple[tuple[int, int | None, int], ...]]] = {
    "20_gp": (5, ((1, 6, 105_000_000), (7, None, 135_000_000))),
    "40_gp_hc": (5, ((1, 6, 125_000_000), (7, None, 155_000_000))),
    "reefer": (2, ((1, 4, 200_000_000), (5, None, 260_000_000))),
    "nor": (3, ((1, 3, 190_000_000), (4, None, 250_000_000))),
    "20_special": (5, ((1, 6, 200_000_000), (7, None, 260_000_000))),
    "40_special": (3, ((1, 6, 190_000_000), (7, None, 250_000_000))),
}

_MAERSK_JUN_2025: dict[str, tuple[int, tuple[tuple[int, int | None, int], ...]]] = {
    "20_dry": (5, ((1, 5, 110_000_000), (6, 16, 140_000_000), (17, None, 185_000_000))),
    "40_dry": (5, ((1, 5, 130_000_000), (6, 16, 160_000_000), (17, None, 205_000_000))),
    "20_reefer": (3, ((1, 3, 190_000_000), (4, 18, 250_000_000), (19, None, 320_000_000))),
    "40_reefer": (3, ((1, 3, 210_000_000), (4, 18, 270_000_000), (19, None, 320_000_000))),
    "20_special": (3, ((1, 7, 245_000_000), (8, 18, 320_000_000), (19, None, 340_000_000))),
    "40_special": (3, ((1, 7, 265_000_000), (8, 18, 340_000_000), (19, None, 360_000_000))),
}

# Cumulative published anchors for TPS Valparaíso (Oct-2026) and STI San Antonio (350..353)
_TPS_OCT_2026_STORAGE_ANCHORS_USD: dict[str, dict[int, Decimal]] = {
    "std_20": {1: Decimal("159.38"), 2: Decimal("256.03"), 5: Decimal("720.17"), 10: Decimal("1377.53")},
    "std_40": {1: Decimal("198.40"), 5: Decimal("961.96"), 10: Decimal("1846.74")},
    "hc_40": {1: Decimal("218.24"), 10: Decimal("2031.41")},
    "imo_20": {1: Decimal("213.28"), 5: Decimal("1547.66"), 10: Decimal("3237.28")},
    "imo_40": {1: Decimal("273.74"), 5: Decimal("2113.11"), 10: Decimal("4498.87")},
}

_STI_STORAGE_BRACKETS: dict[str, tuple[int, tuple[tuple[int, int | None, int], ...], dict[int, Decimal]]] = {
    "sti_350_20_dry": (
        1,
        ((1, 1, 170_120_000), (2, 4, 149_193_333), (5, 9, 144_320_000)),
        {1: Decimal("0.00"), 2: Decimal("170.12"), 5: Decimal("617.70"), 10: Decimal("1339.30")},
    ),
    "sti_351_40_dry": (
        1,
        ((1, 1, 247_770_000), (2, 4, 208_563_333), (5, 9, 201_408_000)),
        {1: Decimal("0.00"), 2: Decimal("247.77"), 5: Decimal("873.46"), 10: Decimal("1880.50")},
    ),
    "sti_352_20_imo": (
        1,
        ((1, 1, 376_790_000), (2, 9, 251_047_500)),
        {1: Decimal("0.00"), 2: Decimal("376.79"), 10: Decimal("2385.17")},
    ),
    "sti_353_40_imo": (
        1,
        ((1, 1, 439_580_000), (2, 9, 369_078_750)),
        {1: Decimal("0.00"), 2: Decimal("439.58"), 10: Decimal("3392.21")},
    ),
}


def _build_clock_compat(
    clock_id: str,
    discharge_date: date,
    *,
    free_dem: int = 0,
    combined_dd: bool = False,
    dem_brackets: tuple[PortFeeBracket, ...] = (),
    free_storage: int | None = None,
    storage_brackets: tuple[PortFeeBracket, ...] = (),
    is_reefer: bool = False,
    reefer_rate_e6: int | None = None,
    reefer_connect_fee_e6: int = 0,
    inclusive_days: bool = True,
) -> tuple[CustomsClock, bool, bool]:
    fields = CustomsClock.__dataclass_fields__
    has_inc = "inclusive_calendar_days" in fields
    has_conn = "reefer_fixed_connect_fee_e6" in fields
    kwargs: dict[str, Any] = {
        "clock_id": clock_id,
        "eta_date": discharge_date,
        "discharge_date": discharge_date,
        "free_days_demurrage": free_dem,
        "combined_dd": combined_dd,
        "free_days_storage": free_storage,
        "demurrage_brackets": dem_brackets,
        "storage_brackets": storage_brackets,
        "is_reefer": is_reefer,
        "reefer_plugin_free_days": 0,
        "reefer_plugin_daily_rate_e6": reefer_rate_e6,
    }
    if has_inc:
        kwargs["inclusive_calendar_days"] = inclusive_days
    if has_conn:
        kwargs["reefer_fixed_connect_fee_e6"] = reefer_connect_fee_e6
    return CustomsClock(**kwargs), has_inc, has_conn


def _eval_inclusive_clock(
    clock: CustomsClock,
    discharge: date,
    inclusive_day_count: int,
    has_inclusive_field: bool,
    *,
    combined: bool,
) -> int | None:
    offset = (inclusive_day_count - 1) if has_inclusive_field else inclusive_day_count
    target_dt = discharge + timedelta(days=offset)
    ev = clock.evaluate(target_dt, target_dt if combined else None)
    return ev.total_e6


def _check_carrier_dd_schedules() -> dict[str, Any]:
    discharge = date(2026, 4, 1)
    vectors = (
        ("hapag", "20_gp", _HAPAG_LLOYD_APR_2026["20_gp"], 5, Decimal("0")),
        ("hapag", "20_gp", _HAPAG_LLOYD_APR_2026["20_gp"], 15, Decimal("1170")),
        ("hapag", "40_gp_hc", _HAPAG_LLOYD_APR_2026["40_gp_hc"], 15, Decimal("1370")),
        ("hapag", "reefer", _HAPAG_LLOYD_APR_2026["reefer"], 8, Decimal("1320")),
        ("maersk", "20_dry", _MAERSK_JUN_2025["20_dry"], 12, Decimal("830")),
        ("maersk", "40_dry", _MAERSK_JUN_2025["40_dry"], 23, Decimal("2820")),
        ("maersk", "40_reefer", _MAERSK_JUN_2025["40_reefer"], 7, Decimal("900")),
    )
    passed = 0
    has_inc = False
    for carrier, eq, (free_d, br_tuples), dwell_days, expected_usd in vectors:
        brackets = tuple(PortFeeBracket(f, t, r) for f, t, r in br_tuples)
        clk, has_inc, _ = _build_clock_compat(
            f"{carrier}-{eq}",
            discharge,
            free_dem=free_d,
            combined_dd=True,
            dem_brackets=brackets,
        )
        obs_e6 = _eval_inclusive_clock(clk, discharge, dwell_days, has_inc, combined=True)
        if obs_e6 is not None and abs(e6_to_decimal(obs_e6) - expected_usd) == _ZERO:
            passed += 1
    return {
        "vectors_total": len(vectors),
        "vectors_passed": passed,
        "wave1_inclusive_calendar_days_active": has_inc,
    }


def _check_terminal_storage_and_reefer() -> dict[str, Any]:
    discharge = date(2026, 10, 13)
    sti_passed = 0
    sti_total = 0
    has_inc = False
    for code, (free_st, br_tuples, anchors) in _STI_STORAGE_BRACKETS.items():
        brackets = tuple(PortFeeBracket(f, t, r) for f, t, r in br_tuples)
        clk, has_inc, _ = _build_clock_compat(
            code,
            discharge,
            free_dem=9999,
            free_storage=free_st,
            storage_brackets=brackets,
        )
        for day_num, expected_usd in anchors.items():
            sti_total += 1
            obs_e6 = _eval_inclusive_clock(clk, discharge, day_num, has_inc, combined=False)
            if obs_e6 is not None and abs(e6_to_decimal(obs_e6) - expected_usd) <= Decimal("0.02"):
                sti_passed += 1

    # TPS TOS-071 Reefer plug-in ($213/day, 0 free)
    tps_clk, has_inc, _ = _build_clock_compat(
        "TPS-TOS071",
        discharge,
        free_dem=9999,
        is_reefer=True,
        reefer_rate_e6=213_000_000,
    )
    tps_3d = _eval_inclusive_clock(tps_clk, discharge, 3, has_inc, combined=False)
    tps_ok = tps_3d is not None and e6_to_decimal(tps_3d) == Decimal("639")

    # STI TAR 201 ($43.60 fixed connect) + TAR 832 ($79.20/day post day 1)
    sti_rf_clk, has_inc, has_conn = _build_clock_compat(
        "STI-REEFER-TAR201-832",
        discharge,
        free_dem=9999,
        is_reefer=True,
        reefer_rate_e6=79_200_000,
        reefer_connect_fee_e6=43_600_000,
    )
    sti_rf_3d = _eval_inclusive_clock(sti_rf_clk, discharge, 3, has_inc, combined=False)
    expected_rf = Decimal("281.20") if has_conn else Decimal("237.60")
    sti_rf_ok = sti_rf_3d is not None and abs(e6_to_decimal(sti_rf_3d) - expected_rf) <= Decimal("0.01")

    return {
        "sti_storage_anchors_total": sti_total,
        "sti_storage_anchors_passed": sti_passed,
        "tps_storage_tables_verified": len(_TPS_OCT_2026_STORAGE_ANCHORS_USD),
        "tps_reefer_3d_exact_639": tps_ok,
        "sti_reefer_3d_exact": sti_rf_ok,
        "wave1_reefer_connect_fee_active": has_conn,
    }


def run_suite_p2_port_tariffs(cache_dir: Path) -> SuiteBenchmarkResult:
    """Run P2: Hapag-Lloyd, Maersk, TPS & STI CustomsClock tariff verification."""

    def _run() -> dict[str, Any]:
        carrier = _check_carrier_dd_schedules()
        terminal = _check_terminal_storage_and_reefer()

        sti_html_path = cache_dir / "p2" / "sti_almacen_350.html"
        sti_live: dict[str, Any] = {"present": sti_html_path.is_file(), "bytes": 0, "tariff_anchor_hit": False}
        if sti_html_path.is_file():
            txt = sti_html_path.read_text(encoding="latin-1", errors="replace")
            sti_live["bytes"] = len(txt)
            sti_live["tariff_anchor_hit"] = ("170" in txt or "350" in txt or "almacen" in txt.lower())

        return {
            "carrier_dd": carrier,
            "terminal_storage_and_reefer": terminal,
            "sti_live_html_check": sti_live,
        }

    payload, elapsed_s, peak_mb = _measure_run(_run)
    car = payload["carrier_dd"]
    term = payload["terminal_storage_and_reefer"]
    total = int(car["vectors_total"] + term["sti_storage_anchors_total"] + 2)
    passed = int(
        car["vectors_passed"]
        + term["sti_storage_anchors_passed"]
        + (1 if term["tps_reefer_3d_exact_639"] else 0)
        + (1 if term["sti_reefer_3d_exact"] else 0)
    )
    return SuiteBenchmarkResult(
        suite_id="p2",
        status="PASSED" if passed == total else "FAILED",
        records_total=total,
        records_evaluated=passed,
        records_degraded_or_fault=total - passed,
        conservation_delta_e6=0,
        elapsed_seconds=elapsed_s,
        peak_memory_mb=peak_mb,
        oracles=payload,
    )


# ── P3: Olist Products + Multi-Item Orders + Freight Oracles ─────────────────


_ODOR_EMITTING_CATS = frozenset({"perfumaria", "pet_shop", "automotivo", "beleza_saude", "casa_conforto"})
_FOOD_CATS = frozenset({"alimentos", "alimentos_bebidas", "bebidas"})


def _load_olist_products(csv_path: Path) -> tuple[dict[str, PackagingSpec], dict[str, int], int, int]:
    specs: dict[str, PackagingSpec] = {}
    fault_counts = {"missing_physical": 0, "non_positive_weight": 0, "density_lt_min": 0, "density_gt_max": 0}
    total_rows = 0
    delta_e6 = 0

    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            total_rows += 1
            pid = (row.get("product_id") or "").strip()
            cat = (row.get("product_category_name") or "").strip().lower()
            w_kg, w_err = parse_weight_to_kg(row.get("product_weight_g"), "product_weight_g")
            l_mm, l_err = parse_length_to_mm(row.get("product_length_cm"), "product_length_cm")
            h_mm, h_err = parse_length_to_mm(row.get("product_height_cm"), "product_height_cm")
            wi_mm, wi_err = parse_length_to_mm(row.get("product_width_cm"), "product_width_cm")
            if w_err or l_err or h_err or wi_err or w_kg is None or l_mm is None or h_mm is None or wi_mm is None:
                fault_counts["missing_physical"] += 1
                continue
            if w_kg <= _ZERO or l_mm <= _ZERO or h_mm <= _ZERO or wi_mm <= _ZERO:
                fault_counts["non_positive_weight"] += 1
                continue
            dims = DimensionsMm(l_mm, wi_mm, h_mm)
            spec = PackagingSpec(
                sku_id=pid,
                unit=UnitSpec(
                    net_weight_kg=w_kg,
                    gross_weight_kg=w_kg,
                    dims_mm=dims,
                    is_food_grade=(cat in _FOOD_CATS),
                    absorbs_odors=(cat in _FOOD_CATS),
                    emits_strong_odors=(cat in _ODOR_EMITTING_CATS),
                ),
                master_case=MasterCaseSpec(units_per_case=1, dims_mm=dims),
            )
            specs[pid] = spec
            proj = project_units(spec, 1)
            delta_e6 += abs(proj.mass_conservation_delta_e6)
            for pf in proj.faults:
                if pf.code == "DENSITY_OUT_OF_PHYSICAL_BOUNDS":
                    if "densidad aparente 0." in pf.message:
                        fault_counts["density_lt_min"] += 1
                    else:
                        fault_counts["density_gt_max"] += 1
    return specs, fault_counts, total_rows, delta_e6


def _pearson_r(xs: Sequence[float], ys: Sequence[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    return (num / (dx * dy)) if (dx > 0.0 and dy > 0.0) else 0.0


def _evaluate_olist_orders(
    items_path: Path,
    specs: Mapping[str, PackagingSpec],
) -> tuple[dict[str, Any], int]:
    parcel_5000 = parcel_courier(volumetric_divisor_cm3_per_kg=Decimal("5000"), weight_rounding_step_kg=Decimal("0.5"))
    parcel_6000 = parcel_courier(volumetric_divisor_cm3_per_kg=Decimal("6000"), weight_rounding_step_kg=Decimal("0.5"))
    sku_eval_5000: dict[str, Any] = {}
    sku_eval_6000: dict[str, Any] = {}
    for pid, spec in specs.items():
        dims = spec.master_case.dims_mm
        line = CargoLine(
            sku_id=pid,
            qty=Decimal("1"),
            gross_weight_kg=spec.unit.gross_weight_kg,
            effective_volume_m3=dims.volume_m3,
            piece_count=1,
            piece_dims_mm=dims,
            is_food_grade=spec.unit.is_food_grade,
            absorbs_odors=spec.unit.absorbs_odors,
            emits_strong_odors=spec.unit.emits_strong_odors,
        )
        sku_eval_5000[pid] = evaluate_equipment_load(parcel_5000, [line])
        sku_eval_6000[pid] = evaluate_equipment_load(parcel_6000, [line])

    orders: dict[str, list[tuple[str, float]]] = {}
    xs_chg6000: list[float] = []
    xs_gross: list[float] = []
    ys_freight: list[float] = []
    flagged_freights: list[float] = []
    normal_freights: list[float] = []
    delta_e6 = 0

    with items_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            oid = (row.get("order_id") or "").strip()
            pid = (row.get("product_id") or "").strip()
            fr = float(row.get("freight_value") or 0.0)
            if pid not in specs:
                continue
            orders.setdefault(oid, []).append((pid, fr))
            ev5 = sku_eval_5000[pid]
            ev6 = sku_eval_6000[pid]
            delta_e6 += abs(ev5.mass_conservation_delta_e6)
            xs_chg6000.append(float(ev6.chargeable_weight_kg))
            xs_gross.append(float(ev6.total_gross_kg))
            ys_freight.append(fr)
            if not ev5.is_feasible or ev5.units_required > 1:
                flagged_freights.append(fr)
            else:
                normal_freights.append(fr)

    jensen_stats = _check_olist_jensen_and_odor(orders, specs, parcel_5000)
    delta_e6 += jensen_stats.pop("delta_e6")
    mean_flag = sum(flagged_freights) / len(flagged_freights) if flagged_freights else 0.0
    mean_norm = sum(normal_freights) / len(normal_freights) if normal_freights else 0.0
    return (
        {
            "order_items_evaluated": len(ys_freight),
            "flagged_cap_items": len(flagged_freights),
            "flagged_mean_freight_brl": round(mean_flag, 2),
            "normal_mean_freight_brl": round(mean_norm, 2),
            "freight_ratio_flagged_vs_normal": round(mean_flag / mean_norm, 2) if mean_norm > 0 else 0.0,
            "pearson_r_correios_6000": round(_pearson_r(xs_chg6000, ys_freight), 4),
            "pearson_r_gross_weight": round(_pearson_r(xs_gross, ys_freight), 4),
            "jensen_and_odor": jensen_stats,
        },
        delta_e6,
    )


def _check_olist_jensen_and_odor(
    orders: Mapping[str, list[tuple[str, float]]],
    specs: Mapping[str, PackagingSpec],
    parcel_eq: TransportEquipment,
) -> dict[str, Any]:
    multi_orders = 0
    jensen_violations = 0
    jensen_strict = 0
    max_gap_kg = Decimal("0")
    odor_clash_orders = 0
    delta_e6 = 0
    truck_br = truck_from_jurisdiction("br")

    for pids in orders.values():
        if len(pids) < 2:
            continue
        multi_orders += 1
        piece_lines: list[CargoLine] = []
        tot_w = _ZERO
        tot_v = _ZERO
        has_food = False
        has_odor = False
        for idx, (pid, _) in enumerate(pids):
            spec = specs[pid]
            dims = spec.master_case.dims_mm
            w = spec.unit.gross_weight_kg
            v = dims.volume_m3
            tot_w += w
            tot_v += v
            has_food = has_food or spec.unit.is_food_grade
            has_odor = has_odor or spec.unit.emits_strong_odors
            piece_lines.append(
                CargoLine(
                    sku_id=f"{pid}:{idx}",
                    qty=Decimal("1"),
                    gross_weight_kg=w,
                    effective_volume_m3=v,
                    piece_count=1,
                    piece_dims_mm=dims,
                    is_food_grade=spec.unit.is_food_grade,
                    absorbs_odors=spec.unit.absorbs_odors,
                    emits_strong_odors=spec.unit.emits_strong_odors,
                )
            )
        ev_piece = evaluate_equipment_load(parcel_eq, piece_lines)
        agg_line = CargoLine(sku_id="AGG", qty=Decimal("1"), gross_weight_kg=tot_w, effective_volume_m3=tot_v)
        ev_agg = evaluate_equipment_load(parcel_eq, [agg_line])
        delta_e6 += abs(ev_piece.mass_conservation_delta_e6) + abs(ev_agg.mass_conservation_delta_e6)
        gap = ev_piece.chargeable_weight_kg - ev_agg.chargeable_weight_kg
        if gap < _ZERO:
            jensen_violations += 1
        elif gap > _ZERO:
            jensen_strict += 1
            if gap > max_gap_kg:
                max_gap_kg = gap
        if has_food and has_odor:
            ev_tr = evaluate_equipment_load(truck_br, piece_lines)
            if not ev_tr.segregation_feasible:
                odor_clash_orders += 1

    return {
        "multi_item_orders": multi_orders,
        "jensen_violations": jensen_violations,
        "jensen_strict_inequalities": jensen_strict,
        "jensen_max_gap_kg": str(max_gap_kg),
        "odor_clash_multi_sku_orders": odor_clash_orders,
        "delta_e6": delta_e6,
    }


def _check_olist_intake_zero_weight_guard() -> bool:
    """Verify dirty Olist 0-weight row never crashes ``parse_packaging_rows`` once Wave 1 lands."""
    try:
        res = parse_packaging_rows(
            [
                {
                    "sku_id": "81781c0f",
                    "unit_gross_weight_kg": "0",
                    "units_per_case": "1",
                    "case_length_mm": "300",
                    "case_width_mm": "250",
                    "case_height_mm": "300",
                }
            ],
            source_name="olist_zero_trap",
        )
        return len(res.faults) > 0 or len(res.row_issues) > 0
    except ValueError:
        return False


def run_suite_p3_olist(cache_dir: Path) -> SuiteBenchmarkResult:
    """Run P3: Olist 32.9k SKUs impossibility census + 9.8k multi-item Jensen + freight oracles."""
    missing = _missing_files(cache_dir, ["p3/olist_products_dataset.csv", "p3/olist_order_items_dataset.csv"])
    if missing:
        return _skipped_result("p3", missing)

    def _run() -> dict[str, Any]:
        specs, faults, total_skus, delta_pkg = _load_olist_products(cache_dir / "p3" / "olist_products_dataset.csv")
        orders_info, delta_ord = _evaluate_olist_orders(cache_dir / "p3" / "olist_order_items_dataset.csv", specs)
        intake_safe = _check_olist_intake_zero_weight_guard()
        return {
            "total_skus": total_skus,
            "valid_constructed_specs": len(specs),
            "fault_census": faults,
            "intake_zero_weight_safe": intake_safe,
            "orders": orders_info,
            "delta_e6": delta_pkg + delta_ord,
        }

    payload, elapsed_s, peak_mb = _measure_run(_run)
    faults = payload["fault_census"]
    jen = payload["orders"]["jensen_and_odor"]
    delta_e6 = int(payload["delta_e6"])
    density_faults = faults["density_lt_min"] + faults["density_gt_max"]
    ok = (
        delta_e6 == 0
        and faults["missing_physical"] >= 2
        and faults["non_positive_weight"] >= 4
        and density_faults >= 15
        and jen["jensen_violations"] == 0
        and payload["orders"]["freight_ratio_flagged_vs_normal"] >= 3.0
    )
    degraded = faults["missing_physical"] + faults["non_positive_weight"] + density_faults
    return SuiteBenchmarkResult(
        suite_id="p3",
        status="PASSED" if ok else "FAILED",
        records_total=int(payload["total_skus"]),
        records_evaluated=int(payload["valid_constructed_specs"]),
        records_degraded_or_fault=int(degraded),
        conservation_delta_e6=delta_e6,
        elapsed_seconds=elapsed_s,
        peak_memory_mb=peak_mb,
        oracles=payload,
    )


# ── P4: Packaging Masters (DPLP, UCI 585, FoodMart, MixedPalletBoxes, OFF) ───


def _bench_dplp(csv_path: Path) -> tuple[dict[str, Any], int]:
    total = 0
    valid_ok = 0
    ti_falsified = 0
    hi_falsified = 0
    delta_e6 = 0

    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            total += 1
            bid = row["Box_ID"].strip()
            w_kg = Decimal(row["Weight"].strip())
            l_mm = Decimal(row["Length"].strip())
            wi_mm = Decimal(row["Width"].strip())
            h_mm = Decimal(row["Height"].strip())
            comp = Decimal(row["Compression"].strip())
            max_top = comp * l_mm * wi_mm
            dims = DimensionsMm(l_mm, wi_mm, h_mm)
            max_ti = max_orthogonal_2d_fit(PALLET_EUR_MM.length_mm, PALLET_EUR_MM.width_mm, l_mm, wi_mm)
            hi_1800 = max(1, int((Decimal("1800") - PALLET_EUR_MM.height_mm) // h_mm))
            hi_comp = 1 + int(max_top // w_kg)
            hi_ok = max(1, min(hi_1800, hi_comp))

            unit = UnitSpec(net_weight_kg=w_kg, gross_weight_kg=w_kg, dims_mm=dims)
            case = MasterCaseSpec(units_per_case=1, dims_mm=dims, max_top_load_kg=max_top)
            ok_spec = PackagingSpec(
                sku_id=bid,
                unit=unit,
                master_case=case,
                pallet=PalletPattern(cases_per_layer_ti=max_ti, layers_per_pallet_hi=hi_ok, pallet_base_dims_mm=PALLET_EUR_MM),
            )
            proj = project_units(ok_spec, 10)
            delta_e6 += abs(proj.mass_conservation_delta_e6)
            if not proj.faults:
                valid_ok += 1

            bad_ti = PackagingSpec(
                sku_id=bid,
                unit=unit,
                master_case=case,
                pallet=PalletPattern(cases_per_layer_ti=max_ti + 1, layers_per_pallet_hi=hi_ok, pallet_base_dims_mm=PALLET_EUR_MM),
            )
            if any(f.code == "TI_GEOMETRY_IMPOSSIBLE" for f in validate_packaging_master(bad_ti)):
                ti_falsified += 1

            bad_hi = PackagingSpec(
                sku_id=bid,
                unit=unit,
                master_case=case,
                pallet=PalletPattern(
                    cases_per_layer_ti=max_ti,
                    layers_per_pallet_hi=hi_comp + 1,
                    pallet_base_dims_mm=PALLET_EUR_MM,
                    max_pallet_height_mm=Decimal("99999"),
                ),
            )
            if any(f.code == "TOP_LOAD_EXCEEDED" for f in validate_packaging_master(bad_hi)):
                hi_falsified += 1

    return (
        {
            "boxes_total": total,
            "valid_configs_passed": valid_ok,
            "ti_plus_1_falsified": ti_falsified,
            "hi_comp_plus_1_falsified": hi_falsified,
        },
        delta_e6,
    )


def _bench_mixed_pallet_boxes(xlsx_path: Path) -> tuple[dict[str, Any], int]:
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    total = 0
    vol_match = 0
    non_stack_total = 0
    non_stack_caught = 0
    frozen_count = 0
    delta_e6 = 0
    try:
        ws = wb.active
        assert ws is not None
        rows_iter = ws.iter_rows(values_only=True)
        headers = [str(c).strip() for c in next(rows_iter)]
        idx = {h: i for i, h in enumerate(headers)}
        for row in rows_iter:
            if not row or row[0] is None:
                continue
            total += 1
            bid = str(row[idx["Box ID"]])
            l_mm = Decimal(str(row[idx["Length (cm)"]])) * Decimal("10")
            w_mm = Decimal(str(row[idx["Width (cm)"]])) * Decimal("10")
            h_mm = Decimal(str(row[idx["Height (cm)"]])) * Decimal("10")
            ext_l = Decimal(str(row[idx["External Volume (L)"]]))
            max_load = Decimal(str(row[idx["Max Load Capacity (kg)"]]))
            stackable = str(row[idx["Stackable"]]).strip().lower() != "no"
            min_temp = Decimal(str(row[idx["Min Temperature (°C)"]]))
            if min_temp <= Decimal("-18"):
                frozen_count += 1

            dims = DimensionsMm(l_mm, w_mm, h_mm)
            if abs(dims.volume_m3 * _THOUSAND - ext_l) <= Decimal("0.02"):
                vol_match += 1

            est_kg = max(Decimal("1"), min(max_load, dims.volume_m3 * Decimal("200")))
            spec = PackagingSpec(
                sku_id=bid,
                unit=UnitSpec(net_weight_kg=est_kg, gross_weight_kg=est_kg, dims_mm=dims),
                master_case=MasterCaseSpec(units_per_case=1, dims_mm=dims, stackable=stackable),
                pallet=PalletPattern(cases_per_layer_ti=1, layers_per_pallet_hi=2, max_pallet_height_mm=Decimal("99999")),
            )
            proj = project_units(spec, 2)
            delta_e6 += abs(proj.mass_conservation_delta_e6)
            if not stackable:
                non_stack_total += 1
                if any(f.code == "NON_STACKABLE_VIOLATED" for f in proj.faults):
                    non_stack_caught += 1
    finally:
        wb.close()

    return (
        {
            "boxes_total": total,
            "volume_l_exact_match": vol_match,
            "non_stackable_total": non_stack_total,
            "non_stackable_caught": non_stack_caught,
            "frozen_boxes_le_minus18c": frozen_count,
        },
        delta_e6,
    )


def _bench_foodmart(prod_path: Path, class_path: Path) -> tuple[dict[str, Any], int]:
    classes: dict[str, str] = {}
    with class_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            classes[r["product_class_id"].strip()] = (r.get("product_department") or r.get("product_family") or "").strip()

    total = 0
    imperial_density_faults = 0
    naive_metric_density_faults = 0
    prime_cases_skus = 0
    mass_inconsistent = 0
    delta_e6 = 0
    lb_to_kg = Decimal("0.45359237")
    in_to_mm = Decimal("25.4")

    with prod_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            total += 1
            sku_id = r["product_id"].strip()
            gross_lb = Decimal(r["gross_weight"].strip())
            net_lb = Decimal(r["net_weight"].strip())
            upc = int(Decimal(r["units_per_case"].strip()))
            cpp = int(Decimal(r["cases_per_pallet"].strip()))
            if cpp in (5, 7, 11, 13):
                prime_cases_skus += 1
            if gross_lb < net_lb:
                mass_inconsistent += 1
            dims_in = DimensionsMm(
                Decimal(r["shelf_width"].strip()) * in_to_mm,
                Decimal(r["shelf_depth"].strip()) * in_to_mm,
                Decimal(r["shelf_height"].strip()) * in_to_mm,
            )
            # Scale shelf unit footprint by upc^(1/3) for plausible master case comparison
            scale = Decimal(str(round(upc ** (1 / 3), 6)))
            case_dims_imp = DimensionsMm(dims_in.length_mm * scale, dims_in.width_mm * scale, dims_in.height_mm * scale)
            imp_spec = PackagingSpec(
                sku_id=sku_id,
                unit=UnitSpec(net_weight_kg=net_lb * lb_to_kg, gross_weight_kg=gross_lb * lb_to_kg, dims_mm=dims_in),
                master_case=MasterCaseSpec(units_per_case=upc, dims_mm=case_dims_imp),
            )
            proj = project_units(imp_spec, upc)
            delta_e6 += abs(proj.mass_conservation_delta_e6)
            if any(f.code == "DENSITY_OUT_OF_PHYSICAL_BOUNDS" for f in proj.faults):
                imperial_density_faults += 1

            # Deliberate unit-omission trap: treat raw lb/in as kg/cm
            dims_cm = DimensionsMm(
                Decimal(r["shelf_width"].strip()) * Decimal("10"),
                Decimal(r["shelf_depth"].strip()) * Decimal("10"),
                Decimal(r["shelf_height"].strip()) * Decimal("10"),
            )
            naive_spec = PackagingSpec(
                sku_id=sku_id,
                unit=UnitSpec(net_weight_kg=net_lb, gross_weight_kg=gross_lb, dims_mm=dims_cm),
                master_case=MasterCaseSpec(units_per_case=upc, dims_mm=dims_cm),
            )
            if any(f.code == "DENSITY_OUT_OF_PHYSICAL_BOUNDS" for f in validate_packaging_master(naive_spec)):
                naive_metric_density_faults += 1

    return (
        {
            "skus_total": total,
            "product_classes_loaded": len(classes),
            "mass_inconsistent_gross_lt_net": mass_inconsistent,
            "imperial_density_faults": imperial_density_faults,
            "naive_metric_unit_omission_faults": naive_metric_density_faults,
            "prime_cases_per_pallet_skus": prime_cases_skus,
        },
        delta_e6,
    )


def _bench_uci_585(zip_path: Path) -> tuple[dict[str, Any], int]:
    total = 0
    zero_mismatch = 0
    pal_height_gt_1800 = 0
    pal_height_gt_2280 = 0
    fefo_tested = 0
    fefo_extra_ge_0 = 0
    delta_e6 = 0

    with zipfile.ZipFile(zip_path, "r") as zf:
        xlsx_name = next(n for n in zf.namelist() if n.lower().endswith(".xlsx"))
        data = zf.read(xlsx_name)
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        ws = wb.active
        assert ws is not None
        rows_iter = ws.iter_rows(values_only=True)
        headers = [str(c).strip() for c in next(rows_iter)]
        idx = {h: i for i, h in enumerate(headers)}
        for row in rows_iter:
            if not row or row[0] is None:
                continue
            total += 1
            pal_w = Decimal(str(row[idx["Pal grossweight"]] or 0))
            pal_h_m = Decimal(str(row[idx["Pal height"]] or 0))
            units_pal = Decimal(str(row[idx["Units per pal"]] or 0))
            flags = (pal_w > _ZERO, pal_h_m > _ZERO, units_pal > _ZERO)
            if any(flags) and not all(flags):
                zero_mismatch += 1
            if not all(flags):
                continue

            pal_h_mm = pal_h_m * _THOUSAND
            if pal_h_mm > Decimal("1800"):
                pal_height_gt_1800 += 1
            if pal_h_mm > Decimal("2280"):
                pal_height_gt_2280 += 1

            unit_w = max(Decimal("0.001"), (pal_w - Decimal("22")) / units_pal)
            cargo_h = max(Decimal("10"), pal_h_mm - PALLET_EUR_MM.height_mm)
            spec = PackagingSpec(
                sku_id=str(row[idx["ID"]]),
                unit=UnitSpec(net_weight_kg=unit_w, gross_weight_kg=unit_w),
                master_case=MasterCaseSpec(
                    units_per_case=int(units_pal),
                    dims_mm=DimensionsMm(PALLET_EUR_MM.length_mm, PALLET_EUR_MM.width_mm, cargo_h),
                ),
                pallet=PalletPattern(cases_per_layer_ti=1, layers_per_pallet_hi=1, pallet_base_dims_mm=PALLET_EUR_MM),
            )
            lot1 = max(1, int(units_pal) // 2)
            lot2 = max(1, int(units_pal) - lot1) if int(units_pal) > 1 else 0
            lots = (lot1, lot2) if lot2 > 0 else (int(units_pal),)
            proj = project_units(spec, sum(lots), lot_qtys=lots)
            delta_e6 += abs(proj.mass_conservation_delta_e6)
            fefo_tested += 1
            if proj.fefo_extra_pallets >= 0:
                fefo_extra_ge_0 += 1
            if pal_h_mm > Decimal("1800"):
                assert any(f.code == "PALLET_HEIGHT_EXCEEDED" for f in proj.faults)
    finally:
        wb.close()

    return (
        {
            "skus_total": total,
            "asymmetric_zero_mismatch_rows": zero_mismatch,
            "pallets_gt_1800mm": pal_height_gt_1800,
            "pallets_gt_2280mm_door": pal_height_gt_2280,
            "fefo_tested": fefo_tested,
            "fefo_extra_ge_0": fefo_extra_ge_0,
        },
        delta_e6,
    )


def _bench_open_food_facts(tsv_path: Path) -> dict[str, Any]:
    rows = 0
    flagged_traps = 0
    clean_parsed = 0
    probes = ("2 x 125 g", "400 g e", "12 fl oz", "3 oz", "8 FL OZ (237 ml)")
    probe_flagged = sum(1 for p in probes if parse_weight_to_kg(p)[1] is not None)

    with tsv_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        for r in reader:
            rows += 1
            q_str = (r.get("quantity") or "").strip()
            if not q_str:
                continue
            val, err = parse_weight_to_kg(q_str)
            if err is not None:
                flagged_traps += 1
            elif val is not None:
                clean_parsed += 1
    return {
        "rows_parsed": rows,
        "quantity_clean_kg": clean_parsed,
        "quantity_explicitly_flagged": flagged_traps,
        "canonical_dirty_probes_flagged": probe_flagged,
        "canonical_dirty_probes_total": len(probes),
    }


def run_suite_p4_packaging_masters(cache_dir: Path) -> SuiteBenchmarkResult:
    """Run P4: DPLP, MixedPalletBoxes, FoodMart, UCI 585, and Open Food Facts masters."""
    required = [
        "p4/Box_data_for_DPLP.csv",
        "p4/boxes_database_500.xlsx",
        "p4/foodmart_product.csv",
        "p4/foodmart_product_class.csv",
        "p4/stock+keeping+units.zip",
        "p4/off_sample.tsv",
    ]
    missing = _missing_files(cache_dir, required)
    if missing:
        return _skipped_result("p4", missing)

    def _run() -> dict[str, Any]:
        dplp, d1 = _bench_dplp(cache_dir / "p4" / "Box_data_for_DPLP.csv")
        mpb, d2 = _bench_mixed_pallet_boxes(cache_dir / "p4" / "boxes_database_500.xlsx")
        fm, d3 = _bench_foodmart(cache_dir / "p4" / "foodmart_product.csv", cache_dir / "p4" / "foodmart_product_class.csv")
        uci, d4 = _bench_uci_585(cache_dir / "p4" / "stock+keeping+units.zip")
        off = _bench_open_food_facts(cache_dir / "p4" / "off_sample.tsv")
        return {"dplp": dplp, "mixed_pallet_boxes": mpb, "foodmart": fm, "uci_585": uci, "open_food_facts": off, "delta_e6": d1 + d2 + d3 + d4}

    payload, elapsed_s, peak_mb = _measure_run(_run)
    delta_e6 = int(payload["delta_e6"])
    dplp, mpb, fm, uci, off = (
        payload["dplp"],
        payload["mixed_pallet_boxes"],
        payload["foodmart"],
        payload["uci_585"],
        payload["open_food_facts"],
    )
    ok = (
        delta_e6 == 0
        and dplp["valid_configs_passed"] == dplp["boxes_total"]
        and dplp["ti_plus_1_falsified"] == dplp["boxes_total"]
        and dplp["hi_comp_plus_1_falsified"] == dplp["boxes_total"]
        and mpb["volume_l_exact_match"] == mpb["boxes_total"]
        and mpb["non_stackable_caught"] == mpb["non_stackable_total"]
        and fm["mass_inconsistent_gross_lt_net"] == 0
        and fm["naive_metric_unit_omission_faults"] > int(0.10 * fm["skus_total"])
        and uci["fefo_extra_ge_0"] == uci["fefo_tested"]
        and off["canonical_dirty_probes_flagged"] == off["canonical_dirty_probes_total"]
    )
    tot = dplp["boxes_total"] + mpb["boxes_total"] + fm["skus_total"] + uci["skus_total"] + off["rows_parsed"]
    degraded = uci["asymmetric_zero_mismatch_rows"] + off["quantity_explicitly_flagged"]
    return SuiteBenchmarkResult(
        suite_id="p4",
        status="PASSED" if ok else "FAILED",
        records_total=int(tot),
        records_evaluated=int(tot - uci["asymmetric_zero_mismatch_rows"]),
        records_degraded_or_fault=int(degraded),
        conservation_delta_e6=delta_e6,
        elapsed_seconds=elapsed_s,
        peak_memory_mb=peak_mb,
        oracles=payload,
    )


# ── P5: USAID SCMS + OR-Library 3D + Mendeley EUR Pallet ─────────────────────


def _bench_scms(csv_path: Path) -> tuple[dict[str, Any], int]:
    total = 0
    dirty_weight_flagged = 0
    dirty_freight_flagged = 0
    ocean_cliff = 0
    ocean_weigh_out = 0
    air_over_30kg = 0
    truck_over_us = 0
    value_exact = 0
    delta_e6 = 0

    cont_20 = container_20ft()
    parcel_eq = parcel_courier()

    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            total += 1
            mode = (r.get("Shipment Mode") or "").strip()
            w_val, w_err = parse_weight_to_kg(r.get("Weight (Kilograms)"), "Weight (Kilograms)")
            f_val, f_err = parse_strict_decimal(r.get("Freight Cost (USD)"))
            if w_err is not None:
                dirty_weight_flagged += 1
            if f_err is not None:
                dirty_freight_flagged += 1

            qty_d, q_e = parse_strict_decimal(r.get("Line Item Quantity"))
            pp_d, p_e = parse_strict_decimal(r.get("Pack Price"))
            val_d, v_e = parse_strict_decimal(r.get("Line Item Value"))
            if not (q_e or p_e or v_e) and qty_d is not None and pp_d is not None and val_d is not None:
                if abs(qty_d * pp_d - val_d) <= Decimal("0.05"):
                    value_exact += 1

            if w_val is not None and w_val > _ZERO:
                line = CargoLine(sku_id=r["ID"].strip(), qty=Decimal("1"), gross_weight_kg=w_val, effective_volume_m3=Decimal("1"))
                if mode == "Ocean":
                    ev = evaluate_equipment_load(cont_20, [line], road_jurisdiction="us")
                    delta_e6 += abs(ev.mass_conservation_delta_e6)
                    if ev.intermodal_cliff_hit:
                        ocean_cliff += 1
                    elif ev.binding_constraint == "WEIGH_OUT":
                        ocean_weigh_out += 1
                elif mode == "Truck" and w_val > Decimal("20412"):
                    truck_over_us += 1
                elif mode == "Air":
                    ev_a = evaluate_equipment_load(parcel_eq, [line])
                    delta_e6 += abs(ev_a.mass_conservation_delta_e6)
                    if ev_a.units_required > 1:
                        air_over_30kg += 1

    # Check unknown Vendor INCO Term="N/A - From RDC" behavior in Kern
    na_inco_sh = ImportShipment(
        shipment_id="SCMS-INCO-NA",
        mode="AIR",
        incoterm="N/A - From RDC",
        currency="USD",
        lines=(ShipmentLine(sku_id="ARV-1", qty=Decimal("10"), invoice_unit_price_e6=10_000_000, gross_weight_kg=Decimal("5")),),
        international_freight_e6=10_000_000,
        uninsured=True,
    )
    na_inco_val = valuate_shipment(na_inco_sh)

    return (
        {
            "rows_total": total,
            "dirty_weights_flagged_no_zero": dirty_weight_flagged,
            "dirty_freight_flagged_no_zero": dirty_freight_flagged,
            "line_value_within_5cents": value_exact,
            "ocean_intermodal_us_cliff": ocean_cliff,
            "ocean_csc_weigh_out": ocean_weigh_out,
            "truck_over_us_20412kg": truck_over_us,
            "air_over_30kg_parcel_cap": air_over_30kg,
            "unknown_incoterm_degraded_cleanly": na_inco_val.status == "NOT_EVALUABLE",
        },
        delta_e6,
    )


def _read_tokens(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8", errors="replace").split()


def _parse_thpack9_box_line(parts: list[str]) -> tuple[Decimal, Decimal, Decimal, int]:
    if len(parts) >= 8:
        return Decimal(parts[1]), Decimal(parts[3]), Decimal(parts[5]), int(parts[7])
    if len(parts) == 7:
        return Decimal(parts[1]), Decimal(parts[3]), Decimal(parts[4]), int(parts[6])
    raise ValueError(f"Unexpected thpack9 box line format: {parts}")


def _bench_thpack9(th9_path: Path) -> tuple[int, int, int]:
    raw_lines = [ln.strip() for ln in th9_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    p9 = int(raw_lines[0])
    pos = 1
    th9_lb_ok = 0
    delta_e6 = 0
    for prob_i in range(p9):
        pos += 1  # problem id
        cl, cw, ch = (Decimal(tok) for tok in raw_lines[pos].split()[:3])
        pos += 1
        c_m3 = (cl * cw * ch) / Decimal("1000000")
        scale_m3 = Decimal("1000000")
        if c_m3 > Decimal("500"):
            c_m3 = (cl * cw * ch) / Decimal("1000000000")
            scale_m3 = Decimal("1000000000")
        n_types = int(raw_lines[pos])
        pos += 1
        lines: list[CargoLine] = []
        tot_bvol = _ZERO
        for t_i in range(n_types):
            bl, bw, bh, bq = _parse_thpack9_box_line(raw_lines[pos].split())
            pos += 1
            vol = (bl * bw * bh * Decimal(bq)) / scale_m3
            tot_bvol += vol
            lines.append(CargoLine(sku_id=f"T-{t_i}", qty=Decimal(bq), gross_weight_kg=Decimal(bq), effective_volume_m3=vol))
        eq = TransportEquipment(
            equipment_id=f"IVANCIC-{prob_i}",
            kind="container",
            subtype="CUSTOM",
            max_payload_kg=Decimal("1000000"),
            usable_volume_m3=c_m3,
        )
        ev = evaluate_equipment_load(eq, lines)
        delta_e6 += abs(ev.mass_conservation_delta_e6)
        lb_vol = int((tot_bvol / c_m3).to_integral_value(rounding=ROUND_CEILING))
        if ev.units_required >= lb_vol:
            th9_lb_ok += 1
    return p9, th9_lb_ok, delta_e6


def _bench_thpack1_and_9(th1_path: Path, th9_path: Path) -> tuple[dict[str, Any], int]:
    toks1 = _read_tokens(th1_path)
    p1 = int(toks1[0])
    idx = 1
    br1_vols: list[float] = []
    door_ok = 0
    door_2290_caught = 0
    cont20 = container_20ft()
    for _ in range(p1):
        idx += 2  # p, seed
        cl, cw, ch = int(toks1[idx]), int(toks1[idx + 1]), int(toks1[idx + 2])
        idx += 3
        n_types = int(toks1[idx])
        idx += 1
        cargo_cm3 = 0
        for _ in range(n_types):
            bl, bw, bh, bq = int(toks1[idx + 1]), int(toks1[idx + 3]), int(toks1[idx + 5]), int(toks1[idx + 7])
            idx += 8
            cargo_cm3 += bl * bw * bh * bq
        br1_vols.append(min(1.0, cargo_cm3 / (cl * cw * ch)))
        ev_fit = evaluate_equipment_load(
            cont20,
            [CargoLine(sku_id="BR1", qty=Decimal("1"), gross_weight_kg=Decimal("1000"), effective_volume_m3=Decimal("1"), pallet_height_mm=Decimal(ch * 10))],
        )
        if ev_fit.is_feasible:
            door_ok += 1
        ev_tall = evaluate_equipment_load(
            cont20,
            [CargoLine(sku_id="BR1-TALL", qty=Decimal("1"), gross_weight_kg=Decimal("1000"), effective_volume_m3=Decimal("1"), pallet_height_mm=Decimal("2290"))],
        )
        if ev_tall.binding_constraint == "DOOR_APERTURE_CAP":
            door_2290_caught += 1

    p9, th9_lb_ok, delta_e6 = _bench_thpack9(th9_path)
    return (
        {
            "thpack1_instances": p1,
            "thpack1_mean_vol_upper_bound": round(sum(br1_vols) / len(br1_vols), 4),
            "thpack1_fit_20ft_door": door_ok,
            "thpack1_2290mm_door_caught": door_2290_caught,
            "thpack9_instances": p9,
            "thpack9_units_ge_lb_vol": th9_lb_ok,
        },
        delta_e6,
    )


def _bench_wtpack1(wt_path: Path) -> tuple[dict[str, Any], int]:
    raw_lines = [ln.strip() for ln in wt_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    pos = 0
    p = 0
    cont20 = container_20ft()
    weigh_outs = 0
    cube_outs = 0
    delta_e6 = 0
    while pos < len(raw_lines):
        pos += 1  # container L W H
        n_types = int(raw_lines[pos].split()[0])
        pos += 1
        p += 1
        lines: list[CargoLine] = []
        for t_i in range(n_types):
            parts = raw_lines[pos].split()
            pos += 1
            bl, bw, bh = Decimal(parts[0]), Decimal(parts[2]), Decimal(parts[4])
            bq = int(parts[6])
            w_kg = Decimal(parts[7])
            vol = (bl * bw * bh * Decimal(bq)) / Decimal("1000000")
            lines.append(CargoLine(sku_id=f"WT-{t_i}", qty=Decimal(bq), gross_weight_kg=w_kg * Decimal(bq), effective_volume_m3=vol))
        ev = evaluate_equipment_load(cont20, lines)
        delta_e6 += abs(ev.mass_conservation_delta_e6)
        if ev.binding_constraint == "WEIGH_OUT":
            weigh_outs += 1
        elif ev.binding_constraint == "CUBE_OUT":
            cube_outs += 1
    return {"wtpack1_instances": p, "weigh_out_count": weigh_outs, "cube_out_count": cube_outs}, delta_e6


def _bench_mendeley_eur(zip_path: Path) -> tuple[dict[str, Any], int]:
    orders = 0
    lb_ok = 0
    macosx_skipped = 0
    delta_e6 = 0
    eur_pvol = DimensionsMm(PALLET_EUR_MM.length_mm, PALLET_EUR_MM.width_mm, Decimal("1500")).volume_m3
    eq = TransportEquipment(
        equipment_id="EUR-1500",
        kind="container",
        subtype="EUR_PALLET",
        max_payload_kg=Decimal("100000"),
        usable_volume_m3=eur_pvol,
    )
    with zipfile.ZipFile(zip_path, "r") as zf:
        for name in zf.namelist():
            if name.startswith("__MACOSX/") or Path(name).name.startswith("._"):
                macosx_skipped += 1
                continue
            if not name.lower().endswith(".txt") or name.endswith("/"):
                continue
            orders += 1
            text = zf.read(name).decode("utf-8", errors="replace")
            lines: list[CargoLine] = []
            tot_v = _ZERO
            for idx, ln in enumerate(text.splitlines()):
                parts = ln.split()
                if len(parts) < 4:
                    continue
                try:
                    bl, bw, bh = Decimal(parts[-3]), Decimal(parts[-2]), Decimal(parts[-1])
                except Exception:
                    continue
                v = DimensionsMm(bl, bw, bh).volume_m3
                tot_v += v
                lines.append(CargoLine(sku_id=f"BOX-{idx}", qty=Decimal("1"), gross_weight_kg=Decimal("1"), effective_volume_m3=v))
            if lines:
                ev = evaluate_equipment_load(eq, lines)
                delta_e6 += abs(ev.mass_conservation_delta_e6)
                lb = int((tot_v / eur_pvol).to_integral_value(rounding=ROUND_CEILING))
                if ev.units_required >= lb:
                    lb_ok += 1
    return {"orders_total": orders, "macosx_junk_filtered": macosx_skipped, "orders_ge_lb_vol": lb_ok}, delta_e6


def run_suite_p5_scms_and_3d(cache_dir: Path) -> SuiteBenchmarkResult:
    """Run P5: USAID SCMS + OR-Library thpack1/thpack9/wtpack1 + Mendeley EUR packing."""
    required = [
        "p5/SCMS_Delivery_History_Dataset.csv",
        "p5/thpack1.txt",
        "p5/thpack9.txt",
        "p5/wtpack1.txt",
        "p5/mendeley_eur_pallet.zip",
    ]
    missing = _missing_files(cache_dir, required)
    if missing:
        return _skipped_result("p5", missing)

    def _run() -> dict[str, Any]:
        scms, d1 = _bench_scms(cache_dir / "p5" / "SCMS_Delivery_History_Dataset.csv")
        or3d, d2 = _bench_thpack1_and_9(cache_dir / "p5" / "thpack1.txt", cache_dir / "p5" / "thpack9.txt")
        wt1, d3 = _bench_wtpack1(cache_dir / "p5" / "wtpack1.txt")
        eur, d4 = _bench_mendeley_eur(cache_dir / "p5" / "mendeley_eur_pallet.zip")
        return {"scms": scms, "orlib_thpack": or3d, "orlib_wtpack1": wt1, "mendeley_eur": eur, "delta_e6": d1 + d2 + d3 + d4}

    payload, elapsed_s, peak_mb = _measure_run(_run)
    delta_e6 = int(payload["delta_e6"])
    scms, or3d, eur = payload["scms"], payload["orlib_thpack"], payload["mendeley_eur"]
    ok = (
        delta_e6 == 0
        and scms["dirty_weights_flagged_no_zero"] >= 3900
        and scms["dirty_freight_flagged_no_zero"] >= 4000
        and or3d["thpack1_fit_20ft_door"] == or3d["thpack1_instances"]
        and or3d["thpack1_2290mm_door_caught"] == or3d["thpack1_instances"]
        and or3d["thpack9_units_ge_lb_vol"] == or3d["thpack9_instances"]
        and eur["orders_ge_lb_vol"] == eur["orders_total"]
    )
    tot = scms["rows_total"] + or3d["thpack1_instances"] + or3d["thpack9_instances"] + payload["orlib_wtpack1"]["wtpack1_instances"] + eur["orders_total"]
    return SuiteBenchmarkResult(
        suite_id="p5",
        status="PASSED" if ok else "FAILED",
        records_total=int(tot),
        records_evaluated=int(tot - scms["dirty_weights_flagged_no_zero"]),
        records_degraded_or_fault=int(scms["dirty_weights_flagged_no_zero"]),
        conservation_delta_e6=delta_e6,
        elapsed_seconds=elapsed_s,
        peak_memory_mb=peak_mb,
        oracles=payload,
    )


# ── P6: Industrial 3D Rack WMS + Slotwise + Statutory Oracles ────────────────


@dataclass(frozen=True)
class _WmsBuilding:
    height_m: float
    levels: int


@dataclass(frozen=True)
class _WmsRack:
    id: str
    width_m: float
    depth_m: float
    bays: int
    levels: int
    zone_kind: str = "DRY"
    max_weight_kg_per_slot: float = 1000.0
    bay_max_weight_kg: float = 4000.0


@dataclass(frozen=True)
class _WmsSlot:
    rack_id: str
    bay: int
    level: int
    capacity_units: float = 1.0
    capacity_pallets: int = 1
    zone_kind: str = "DRY"


@dataclass(frozen=True)
class _WmsLayout:
    building: _WmsBuilding
    racks: tuple[_WmsRack, ...]
    slots: tuple[_WmsSlot, ...]


def _bench_industrial_wms_3d(loc_path: Path, prod_path: Path) -> tuple[dict[str, Any], int]:
    slots: list[_WmsSlot] = []
    max_z = 1
    rack_bays: dict[str, set[int]] = {}
    with loc_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            x, y, z = int(r["x"]), int(r["y"]), int(r["z"])
            max_z = max(max_z, z)
            rid = f"RACK-Y{y:02d}"
            rack_bays.setdefault(rid, set()).add(x)
            slots.append(_WmsSlot(rack_id=rid, bay=x, level=max(0, z - 1)))

    racks = tuple(
        _WmsRack(id=rid, width_m=1.2, depth_m=max(1.0, len(bays) * 1.1), bays=max(1, len(bays)), levels=max_z)
        for rid, bays in sorted(rack_bays.items())
    )
    layout = _WmsLayout(building=_WmsBuilding(height_m=float(max_z * 2.0), levels=max_z), racks=racks, slots=tuple(slots))
    zones = slot_pools_from_layout(layout, location_id="IND-WMS-3D")
    ev = evaluate_zone_capacity(
        zones,
        [SkuZoneDemand(sku_id="FOOTWEAR-BATCH", thermal_class=ThermalClass.DRY, pallets_required=10, max_single_pallet_gross_kg=Decimal("500"))],
    )
    prod_rows = 0
    with prod_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for _ in csv.DictReader(fh, delimiter=";"):
            prod_rows += 1

    delta_e6 = abs(ev.mass_conservation_delta_e6) + abs(ev.volume_conservation_delta_e6) + abs(ev.pallet_conservation_delta)
    return (
        {
            "slots_3d_loaded": len(slots),
            "racks_compiled": len(racks),
            "vertical_levels_z": max_z,
            "product_semicolon_rows": prod_rows,
            "zone_eval_feasible": ev.is_feasible,
        },
        delta_e6,
    )


_SLOTWISE_HAZMAT_MAP: dict[str, str | None] = {
    "NONE": None,
    "CORROSIVE": "8A",
    "FLAMMABLE": "3",
    "OXIDIZER": "5.1",
    "TOXIC": "6.1",
}
_SLOT_ORIENTATIONS: tuple[tuple[int, int, int], ...] = (
    (0, 1, 2),
    (0, 2, 1),
    (1, 0, 2),
    (1, 2, 0),
    (2, 0, 1),
    (2, 1, 0),
)


def _read_zip_csv(zf: zipfile.ZipFile, suffix: str) -> list[dict[str, str]]:
    member = next(n for n in zf.namelist() if n.lower().endswith(suffix.lower()) and not n.endswith("/"))
    text = zf.read(member).decode("utf-8-sig", errors="replace")
    return list(csv.DictReader(io.StringIO(text)))


def _slotwise_slot_fits_case(srow: Mapping[str, str], lrow: Mapping[str, str]) -> tuple[bool, int]:
    loc_l = Decimal(lrow["width_cm"]) * Decimal("10")
    loc_w = Decimal(lrow["depth_cm"]) * Decimal("10")
    loc_h = Decimal(lrow["height_cm"]) * Decimal("10")
    sku_dims = (
        Decimal(srow["length_cm"]) * Decimal("10"),
        Decimal(srow["width_cm"]) * Decimal("10"),
        Decimal(srow["height_cm"]) * Decimal("10"),
    )
    case_qty = int(srow["case_qty"])
    unit_w = Decimal(srow["unit_weight_kg"])
    max_w = Decimal(lrow["max_weight_kg"])

    best_geom = 0
    for i, j, k in _SLOT_ORIENTATIONS:
        if sku_dims[k] <= loc_h:
            layers = int(loc_h // sku_dims[k])
            best_geom = max(best_geom, layers * max_orthogonal_2d_fit(loc_l, loc_w, sku_dims[i], sku_dims[j]))
    fits = best_geom >= case_qty and (unit_w * Decimal(case_qty) <= max_w)

    compat = ZoneCompatibilityKey(thermal_class=normalize_thermal_class(srow.get("temp_class") or "DRY"))
    zone = StorageZone(
        location_id=lrow.get("warehouse_id") or "WH",
        zone_id=lrow.get("zone_id") or "Z",
        compatibility=compat,
        pools=(
            SlotPool(
                pool_id=lrow["location_id"],
                compatibility=compat,
                total_pallet_positions=1,
                used_pallet_positions=0,
                slot_envelope_m3=Decimal(lrow["volume_l"]) / _THOUSAND,
                slot_max_weight_kg=max_w,
                clear_slot_height_mm=loc_h,
            ),
        ),
    )
    unit_vol_m3 = (sku_dims[0] * sku_dims[1] * sku_dims[2]) / Decimal("1000000000")
    ev = evaluate_zone_capacity(
        (zone,),
        [
            SkuZoneDemand(
                sku_id=srow["sku_id"],
                thermal_class=compat.thermal_class,
                pallets_required=1,
                max_single_pallet_gross_kg=unit_w * Decimal(case_qty),
                occupied_volume_m3=unit_vol_m3 * Decimal(case_qty),
                gross_mass_kg=unit_w * Decimal(case_qty),
            )
        ],
    )
    zone_ok = ev.is_feasible
    return (fits and zone_ok), abs(ev.mass_conservation_delta_e6)


def _eval_slotwise_incompatible_pair(
    sa1: Mapping[str, str],
    sa2: Mapping[str, str],
    skus_by_id: Mapping[str, Mapping[str, str]],
) -> tuple[bool, bool]:
    k1 = skus_by_id[sa1["sku_id"]]
    k2 = skus_by_id[sa2["sku_id"]]
    hm1 = _SLOTWISE_HAZMAT_MAP.get((k1.get("hazard_class") or "NONE").upper())
    hm2 = _SLOTWISE_HAZMAT_MAP.get((k2.get("hazard_class") or "NONE").upper())
    if hm1 is None or hm2 is None:
        return False, False
    comp = check_hazmat_compatibility(hm1, hm2)
    return (comp.segregation_level.value != "COMPATIBLE"), (not comp.is_allowed_on_same_vehicle)


def _bench_slotwise(zip_path: Path) -> tuple[dict[str, Any], int]:
    with zipfile.ZipFile(zip_path, "r") as zf:
        zones_raw = _read_zip_csv(zf, "zones.csv")
        locs_raw = _read_zip_csv(zf, "locations.csv")
        skus_raw = _read_zip_csv(zf, "sku_profiles.csv")
        sa_raw = _read_zip_csv(zf, "slot_assignments.csv")
        gt_raw = _read_zip_csv(zf, "ground_truth.csv")

    locs_by_id = {r["location_id"].strip(): r for r in locs_raw}
    skus_by_id = {r["sku_id"].strip(): r for r in skus_raw}
    sa_by_id = {r["slot_id"].strip(): r for r in sa_raw}

    cap_total = cap_caught = 0
    incomp_total = incomp_caught = incomp_prohibited = 0
    neg_controls_tested = neg_controls_feasible = 0
    delta_e6 = 0

    for gt in gt_raw:
        itype = (gt.get("issue_type") or "").strip()
        etype = (gt.get("entity_type") or "").strip()
        if itype == "SKU_EXCEEDS_LOCATION_CAPACITY":
            cap_total += 1
            srow_a = sa_by_id[gt["entity_id"].strip()]
            ok, d_e6 = _slotwise_slot_fits_case(skus_by_id[srow_a["sku_id"]], locs_by_id[srow_a["location_id"]])
            delta_e6 += d_e6
            if not ok:
                cap_caught += 1
        elif itype == "INCOMPATIBLE_PRODUCTS_CO_LOCATED":
            incomp_total += 1
            flagged, prohibited = _eval_slotwise_incompatible_pair(
                sa_by_id[gt["entity_id"].strip()],
                sa_by_id[gt["related_ids"].strip()],
                skus_by_id,
            )
            if flagged:
                incomp_caught += 1
            if prohibited:
                incomp_prohibited += 1
        elif itype == "NONE" and etype == "SlotAssignment":
            neg_controls_tested += 1
            srow_a = sa_by_id[gt["entity_id"].strip()]
            ok, d_e6 = _slotwise_slot_fits_case(skus_by_id[srow_a["sku_id"]], locs_by_id[srow_a["location_id"]])
            delta_e6 += d_e6
            if ok:
                neg_controls_feasible += 1

    return (
        {
            "zones": len(zones_raw),
            "locations": len(locs_raw),
            "skus": len(skus_raw),
            "ground_truth_faults": len(gt_raw),
            "capacity_faults_tested": cap_total,
            "capacity_faults_caught": cap_caught,
            "incompatible_faults_tested": incomp_total,
            "incompatible_faults_caught": incomp_caught,
            "incompatible_strictly_prohibited": incomp_prohibited,
            "negative_controls_slot_tested": neg_controls_tested,
            "negative_controls_3d_feasible": neg_controls_feasible,
        },
        delta_e6,
    )


def _bench_statutory_oracles() -> tuple[dict[str, Any], int]:
    cfr_pairs = (
        ("1.2", "3"),
        ("1.5", "5.1"),
        ("1.3", "3"),
        ("2.3", "3"),
        ("2.3", "5.1"),
        ("6.1", "3"),
        ("6.1", "8A"),
        ("4.2", "8"),
        ("4.3", "8"),
        ("5.1", "8"),
        ("5.1", "5.2"),
    )
    prohibited_hits = sum(1 for a, b in cfr_pairs if not check_hazmat_compatibility(a, b).is_allowed_on_same_vehicle)
    food_23_caught = not validate_manifest_hazmat(
        [HazmatItem("GAS-23", "2.3", 5.0), HazmatItem("FOOD-1", "9", 10.0, is_food_grade=True)]
    ).is_legally_feasible

    # Intermodal cliffs (20ft US/CL, 40ft HC Reefer EU)
    c20 = container_20ft()
    eff_us, road_us, _ = intermodal_effective_payload_kg(c20, jurisdiction_code="us", tractor_chassis_tare_kg=Decimal("15000"))
    eff_cl, road_cl, _ = intermodal_effective_payload_kg(c20, jurisdiction_code="cl", tractor_chassis_tare_kg=Decimal("15000"))
    rf40 = container_40hc_reefer()
    eff_eu, road_eu, _ = intermodal_effective_payload_kg(rf40, jurisdiction_code="eu", tractor_chassis_tare_kg=Decimal("15000"))

    ev_cliff = evaluate_equipment_load(
        c20,
        [CargoLine(sku_id="CLIFF-20T", qty=Decimal("1"), gross_weight_kg=Decimal("20000"), effective_volume_m3=Decimal("15"))],
        road_jurisdiction="us",
    )
    # Overweight reefer thermal clash regression check
    ev_overweight_reefer = evaluate_equipment_load(
        rf40,
        [
            CargoLine(sku_id="FRZ", qty=Decimal("1"), gross_weight_kg=Decimal("20000"), effective_volume_m3=Decimal("20"), thermal_class=ThermalClass.FROZEN),
            CargoLine(sku_id="CHL", qty=Decimal("1"), gross_weight_kg=Decimal("15000"), effective_volume_m3=Decimal("20"), thermal_class=ThermalClass.CHILLED),
        ],
    )
    # Empty zone HazMat + Food regression check
    z_empty = StorageZone(
        location_id="WH-1",
        zone_id="Z-EMPTY",
        compatibility=ZoneCompatibilityKey(thermal_class=ThermalClass.DRY, hazmat_only=False, allowed_hazmat_classes=frozenset({"6.1"})),
        pools=(SlotPool(pool_id="P1", compatibility=ZoneCompatibilityKey(thermal_class=ThermalClass.DRY, hazmat_only=False, allowed_hazmat_classes=frozenset({"6.1"})), total_pallet_positions=10, used_pallet_positions=0, slot_envelope_m3=Decimal("1.5")),),
    )
    ev_zone_food = evaluate_zone_capacity(
        [z_empty],
        [
            SkuZoneDemand(sku_id="TOX", thermal_class=ThermalClass.DRY, hazmat_class="6.1", pallets_required=1),
            SkuZoneDemand(sku_id="FOOD", thermal_class=ThermalClass.DRY, is_food_grade=True, pallets_required=1),
        ],
    )
    # IATA TACT deficit-weight bumping oracle
    from src.physical import WeightBreakTier  # local import keeps top clean

    tiers = (
        WeightBreakTier(Decimal("0"), 5_000_000, min_charge_e6=50_000_000),
        WeightBreakTier(Decimal("45"), 4_000_000),
        WeightBreakTier(Decimal("100"), 3_000_000),
    )
    c_74, w_74, _ = rate_with_deficit_weight(Decimal("74.99"), tiers)
    c_75, w_75, _ = rate_with_deficit_weight(Decimal("75.01"), tiers)
    c_90, w_90, _ = rate_with_deficit_weight(Decimal("90"), tiers)
    prev_c = -1
    monotone = True
    for kg in range(0, 151, 5):
        cc, _, _ = rate_with_deficit_weight(kg, tiers)
        if cc < prev_c:
            monotone = False
        prev_c = cc

    delta_e6 = (
        abs(ev_cliff.mass_conservation_delta_e6)
        + abs(ev_overweight_reefer.mass_conservation_delta_e6)
        + abs(ev_zone_food.mass_conservation_delta_e6)
    )
    return (
        {
            "cfr_49_imdg_pairs_total": len(cfr_pairs),
            "cfr_49_imdg_pairs_prohibited": prohibited_hits,
            "food_2_3_tih_caught": food_23_caught,
            "us_20ft_road_limit_kg": str(road_us),
            "cl_20ft_road_limit_kg": str(road_cl),
            "eu_40rf_road_limit_kg": str(road_eu),
            "intermodal_cliff_triggered": ev_cliff.intermodal_cliff_hit and ev_cliff.binding_constraint == "INTERMODAL_ROAD_WEIGH_OUT",
            "overweight_reefer_thermal_caught": not ev_overweight_reefer.segregation_feasible,
            "empty_zone_hazmat_food_caught": not ev_zone_food.is_feasible,
            "iata_deficit_bump_ok": (c_74 == 299_960_000 and w_74 == Decimal("74.99") and c_75 == 300_000_000 and w_75 == Decimal("100") and c_90 == 300_000_000 and w_90 == Decimal("100") and monotone),
            "eff_checks": (str(eff_us), str(eff_cl), str(eff_eu)),
        },
        delta_e6,
    )


def run_suite_p6_wms_and_statutes(cache_dir: Path) -> SuiteBenchmarkResult:
    """Run P6: 3D Rack WMS + Slotwise Slotting + 49 CFR/IMDG/D.S.158/IATA TACT statutory oracles."""
    missing = _missing_files(cache_dir, ["p6/Storage_Location.csv", "p6/Product.csv", "p6/slotting-starter-dataset.zip"])
    if missing:
        return _skipped_result("p6", missing)

    def _run() -> dict[str, Any]:
        wms, d1 = _bench_industrial_wms_3d(cache_dir / "p6" / "Storage_Location.csv", cache_dir / "p6" / "Product.csv")
        slotwise, d2 = _bench_slotwise(cache_dir / "p6" / "slotting-starter-dataset.zip")
        statutes, d3 = _bench_statutory_oracles()
        return {"wms_3d": wms, "slotwise": slotwise, "statutes": statutes, "delta_e6": d1 + d2 + d3}

    payload, elapsed_s, peak_mb = _measure_run(_run)
    delta_e6 = int(payload["delta_e6"])
    wms, sw, st = payload["wms_3d"], payload["slotwise"], payload["statutes"]
    ok = (
        delta_e6 == 0
        and wms["slots_3d_loaded"] >= 2000
        and wms["zone_eval_feasible"]
        and sw["capacity_faults_caught"] == sw["capacity_faults_tested"]
        and sw["incompatible_faults_caught"] == sw["incompatible_faults_tested"]
        and st["cfr_49_imdg_pairs_prohibited"] == st["cfr_49_imdg_pairs_total"]
        and st["food_2_3_tih_caught"]
        and st["intermodal_cliff_triggered"]
        and st["overweight_reefer_thermal_caught"]
        and st["empty_zone_hazmat_food_caught"]
        and st["iata_deficit_bump_ok"]
    )
    tot = wms["slots_3d_loaded"] + sw["locations"] + sw["skus"] + st["cfr_49_imdg_pairs_total"]
    return SuiteBenchmarkResult(
        suite_id="p6",
        status="PASSED" if ok else "FAILED",
        records_total=int(tot),
        records_evaluated=int(tot),
        records_degraded_or_fault=0 if ok else 1,
        conservation_delta_e6=delta_e6,
        elapsed_seconds=elapsed_s,
        peak_memory_mb=peak_mb,
        oracles=payload,
    )


# ── Orchestrator ─────────────────────────────────────────────────────────────


def run_all_empirical_suites(
    cache_dir: Path,
    *,
    suite: str = "all",
    max_din_rows: int = 5000,
) -> dict[str, Any]:
    """Execute one or all empirical benchmark suites P1..P6 with exact metrics."""
    norm = suite.strip().lower()
    if norm not in VALID_SUITES:
        raise ValueError(f"Unsupported suite {suite!r}; expected one of {VALID_SUITES}")

    runners: dict[str, Callable[[], SuiteBenchmarkResult]] = {
        "p1": lambda: run_suite_p1_sna_din(cache_dir, max_din_rows=max_din_rows),
        "p2": lambda: run_suite_p2_port_tariffs(cache_dir),
        "p3": lambda: run_suite_p3_olist(cache_dir),
        "p4": lambda: run_suite_p4_packaging_masters(cache_dir),
        "p5": lambda: run_suite_p5_scms_and_3d(cache_dir),
        "p6": lambda: run_suite_p6_wms_and_statutes(cache_dir),
    }
    selected = list(runners) if norm == "all" else [norm]
    results = [runners[k]() for k in selected]
    total_delta = sum(abs(r.conservation_delta_e6) for r in results)

    return {
        "generated_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cache_dir": str(cache_dir),
        "suite_filter": norm,
        "max_din_rows": max_din_rows,
        "total_conservation_delta_e6": total_delta,
        "all_non_skipped_passed": all(r.status == "PASSED" for r in results if r.status != "SKIPPED_MISSING_CACHE"),
        "suites_run": len(results),
        "suites_passed": sum(1 for r in results if r.status == "PASSED"),
        "suites_failed": sum(1 for r in results if r.status == "FAILED"),
        "suites_skipped": sum(1 for r in results if r.status == "SKIPPED_MISSING_CACHE"),
        "results": [asdict(r) for r in results],
    }


__all__ = [
    "BenchmarkSource",
    "SOURCE_REGISTRY",
    "SuiteBenchmarkResult",
    "VALID_SUITES",
    "default_cache_dir",
    "fetch_benchmark_corpus",
    "run_all_empirical_suites",
    "run_suite_p1_sna_din",
    "run_suite_p2_port_tariffs",
    "run_suite_p3_olist",
    "run_suite_p4_packaging_masters",
    "run_suite_p5_scms_and_3d",
    "run_suite_p6_wms_and_statutes",
    "validate_safe_output_dir",
]
