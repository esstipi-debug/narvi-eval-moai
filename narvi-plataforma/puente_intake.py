"""Puente stdlib entre Narvi Plataforma y el nucleo Rust ``intake-rs`` (ctypes + CLI)."""

from __future__ import annotations

import csv
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import leer_eventos

CONTRATO_POR_DEFECTO = leer_eventos.CONTRATO_POR_DEFECTO
RUTA_RELEASE_POR_DEFECTO = Path(
    os.environ.get("NARVI_INTAKE_RELEASE_DIR")
    or str(Path(__file__).resolve().parent.parent / "intake-rs" / "target" / "release")
)

_BLOQUEO_FFI = threading.Lock()
_CACHE_DLL: dict[str, ctypes.CDLL] = {}
_RE_VERSION_CLI = re.compile(r"v(\d+\.\d+\.\d+)")
_RE_NUM_ESTRICTO = re.compile(
    r"^[+-]?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$|^[+-]?\.\d+(?:[eE][+-]?\d+)?$"
)
_RE_INYECCION_PROMPT = re.compile(
    r"(ignore\s+(?:all\s+)?previous\s+instructions|disregard\s+(?:all\s+)?prior|system\s+prompt)",
    re.IGNORECASE,
)


def _tiene_override_binario() -> bool:
    for var in (
        "INTAKE_RS_DLL",
        "NARVI_INTAKE_DLL",
        "NARVI_INTAKE_FFI_PATH",
        "INTAKE_RS_CLI",
        "NARVI_INTAKE_CLI",
        "NARVI_INTAKE_CLI_PATH",
    ):
        if var in os.environ:
            return True
    return False


class ErrorPuenteIntake(ValueError):
    """Error fail-closed del puente nativo ``intake-rs``."""


def _rechazar_flotante(texto: str) -> float:
    raise ErrorPuenteIntake(
        f"numero de punto flotante no permitido ({texto}); usar entero o cadena decimal"
    )


def _es_windows() -> bool:
    return os.name == "nt"


def _nombre_dll() -> str:
    if _es_windows():
        return "intake_rs_ffi.dll"
    if sys.platform == "darwin":
        return "libintake_rs_ffi.dylib"
    return "libintake_rs_ffi.so"


def descubrir_dll() -> Path | None:
    """Descubre ``intake_rs_ffi`` por env var, PATH o ruta release por defecto."""
    for var in ("INTAKE_RS_DLL", "NARVI_INTAKE_DLL", "NARVI_INTAKE_FFI_PATH"):
        crudo = (os.environ.get(var) or "").strip()
        if crudo:
            candidato = Path(crudo)
            return candidato if candidato.is_file() else None
    nombre = _nombre_dll()
    en_path = shutil.which(nombre)
    if en_path:
        p = Path(en_path)
        if p.is_file():
            return p
    release_env = (os.environ.get("NARVI_INTAKE_RELEASE_DIR") or "").strip()
    base_release = Path(release_env) if release_env else RUTA_RELEASE_POR_DEFECTO
    por_defecto = base_release / nombre
    return por_defecto if por_defecto.is_file() else None


def descubrir_cli() -> Path | None:
    """Descubre ``intake-rs`` CLI por env var, PATH o ruta release por defecto."""
    for var in ("INTAKE_RS_CLI", "NARVI_INTAKE_CLI", "NARVI_INTAKE_CLI_PATH"):
        crudo = (os.environ.get(var) or "").strip()
        if crudo:
            candidato = Path(crudo)
            return candidato if candidato.is_file() else None
    nombre = "intake-rs.exe" if _es_windows() else "intake-rs"
    en_path = shutil.which(nombre) or (shutil.which("intake-rs") if _es_windows() else None)
    if en_path:
        p = Path(en_path)
        if p.is_file():
            return p
    release_env = (os.environ.get("NARVI_INTAKE_RELEASE_DIR") or "").strip()
    base_release = Path(release_env) if release_env else RUTA_RELEASE_POR_DEFECTO
    por_defecto = base_release / nombre
    return por_defecto if por_defecto.is_file() else None


def _cargar_dll() -> ctypes.CDLL | None:
    if (
        os.environ.get("INTAKE_RS_FORCE_CLI") == "1"
        or os.environ.get("NARVI_INTAKE_FORCE_CLI") == "1"
    ):
        return None
    ruta = descubrir_dll()
    if ruta is None:
        return None
    clave = str(ruta.resolve())
    with _BLOQUEO_FFI:
        existente = _CACHE_DLL.get(clave)
        if existente is not None:
            return existente
        try:
            lib = ctypes.CDLL(clave)
        except OSError:
            return None

        lib.ni_free_string.argtypes = [ctypes.c_void_p]
        lib.ni_free_string.restype = None

        lib.ni_version.argtypes = []
        lib.ni_version.restype = ctypes.c_void_p

        lib.ni_profile_sheet_json.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        lib.ni_profile_sheet_json.restype = ctypes.c_void_p

        lib.ni_run_intake_json.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]
        lib.ni_run_intake_json.restype = ctypes.c_void_p

        lib.ni_verify_pack_json.argtypes = [ctypes.c_char_p]
        lib.ni_verify_pack_json.restype = ctypes.c_void_p

        _CACHE_DLL[clave] = lib
        return lib


def _consumir_json_ffi(lib: ctypes.CDLL, ptr: int | None) -> dict[str, Any]:
    if not ptr:
        raise ErrorPuenteIntake("intake-ffi devolvio puntero nulo")
    try:
        crudo = ctypes.string_at(ptr).decode("utf-8")
    finally:
        lib.ni_free_string(ptr)
    return json.loads(crudo, parse_float=_rechazar_flotante)


def _verificar_ok_ffi(payload: dict[str, Any]) -> dict[str, Any]:
    if not payload.get("ok", True):
        codigo = payload.get("code", "NATIVE_ERROR")
        detalle = payload.get("detail", "error desconocido en intake-core")
        raise ErrorPuenteIntake(f"{codigo}: {detalle}")
    return payload


def _ejecutar_cli(args: list[str]) -> dict[str, Any]:
    cli = descubrir_cli()
    if cli is None:
        raise FileNotFoundError(
            "No se encontro ni la DLL intake_rs_ffi ni el binario CLI intake-rs."
        )
    proc = subprocess.run(
        [str(cli), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode not in (0, 2):
        detalle = proc.stderr.strip() or proc.stdout.strip() or f"codigo {proc.returncode}"
        raise ErrorPuenteIntake(f"fallo intake-rs CLI: {detalle}")
    try:
        return json.loads(proc.stdout, parse_float=_rechazar_flotante)
    except ValueError as exc:
        raise ErrorPuenteIntake(f"salida JSON invalida de intake-rs CLI: {exc}") from exc


def version_nucleo() -> str | None:
    """Devuelve la version del nucleo Rust o ``None`` si no hay binario disponible."""
    lib = _cargar_dll()
    if lib is not None:
        try:
            datos = _verificar_ok_ffi(_consumir_json_ffi(lib, lib.ni_version()))
            ver = datos.get("version")
            return str(ver) if ver else None
        except (ErrorPuenteIntake, OSError, ValueError):
            return None

    cli = descubrir_cli()
    if cli is None:
        return None
    try:
        proc = subprocess.run(
            [str(cli), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    texto = f"{proc.stdout}\n{proc.stderr}"
    coincidencia = _RE_VERSION_CLI.search(texto)
    return coincidencia.group(1) if coincidencia else "0.1.0"


def disponible() -> bool:
    """True si la DLL o el CLI de ``intake-rs`` estan disponibles y responden."""
    return version_nucleo() is not None


def estado() -> dict[str, Any]:
    """Estado de solo lectura para ``GET /api/intake/estado``."""
    ver = version_nucleo()
    return {"disponible": ver is not None, "version": ver}


def _normalizar_token_py(valor: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", valor.strip().lower())


def _es_formula_py(valor: str) -> bool:
    s = valor.lstrip()
    if not s:
        return False
    if s[0] in ("=", "@", "\t", "\r"):
        return True
    if s[0] in ("+", "-") and not _RE_NUM_ESTRICTO.match(s):
        return True
    return False


def _es_inyeccion_py(valor: str) -> bool:
    return _es_formula_py(valor) or bool(_RE_INYECCION_PROMPT.search(valor))


def _neutralizar_muestra_py(valor: str) -> str:
    return f"'{valor}" if _es_formula_py(valor) else valor


def _detectar_delimitador_py(texto: str, explicito: str | None) -> str:
    if explicito is not None:
        return explicito
    lineas = [ln for ln in texto.splitlines()[:10] if ln.strip()]
    if not lineas:
        return ","
    mejor = ","
    mejor_puntaje = (-1, -1)
    for delim in (",", ";", "\t", "|"):
        cuentas = [len(next(csv.reader([ln], delimiter=delim))) for ln in lineas]
        if max(cuentas) <= 1:
            continue
        consistentes = sum(1 for c in cuentas if c == cuentas[0])
        puntaje = (consistentes, cuentas[0])
        if puntaje > mejor_puntaje:
            mejor_puntaje = puntaje
            mejor = delim
    return mejor


def _leer_tabla_py(ruta_p: Path, *, delimitador: str | None = None) -> dict[str, Any]:
    if not ruta_p.is_file():
        raise FileNotFoundError(f"No existe el archivo de entrada: {ruta_p}")
    crudo = ruta_p.read_bytes()
    input_sha256 = hashlib.sha256(crudo).hexdigest()
    tuvo_bom = crudo.startswith(b"\xef\xbb\xbf")
    try:
        texto = crudo.decode("utf-8-sig")
        encoding = "utf-8"
    except UnicodeDecodeError:
        texto = crudo.decode("cp1252")
        encoding = "windows-1252"
    delim = _detectar_delimitador_py(texto, delimitador)
    filas_todas = list(csv.reader(texto.splitlines(), delimiter=delim))
    if not filas_todas:
        headers: list[str] = []
        filas: list[list[str]] = []
    else:
        headers = list(filas_todas[0])
        while headers and not headers[-1].strip():
            headers.pop()
        ancho = len(headers)
        filas = [
            [f[i] if i < len(f) else "" for i in range(ancho)]
            for f in filas_todas[1:]
            if any(c.strip() for c in f)
        ]

    muestras: list[dict[str, str]] = []
    inyeccion = False
    for fila in filas:
        if any(_es_inyeccion_py(c) for c in fila):
            inyeccion = True
        if len(muestras) < 3:
            muestras.append(
                {h: _neutralizar_muestra_py(fila[i] if i < len(fila) else "") for i, h in enumerate(headers)}
            )
    huella = hashlib.sha256(
        json.dumps({"headers": headers}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "schema_fingerprint": huella,
        "encoding": encoding,
        "delimiter": delim,
        "had_utf8_bom": tuvo_bom,
        "row_count": len(filas),
        "headers": headers,
        "rows": filas,
        "sample_rows": muestras,
        "column_summaries": [],
        "inferred_date_order": None,
        "injection_detected": inyeccion,
        "input_sha256": input_sha256,
    }


def _parsear_decimal_py(texto: str, formato: str) -> Decimal | None:
    s = texto.strip()
    if not s:
        return Decimal("0")
    if formato == "strict":
        if not _RE_NUM_ESTRICTO.match(s):
            return None
        try:
            return Decimal(s)
        except InvalidOperation:
            return None
    norm = s.replace(",", ".") if ("," in s and "." not in s) else s.replace(",", "")
    try:
        return Decimal(norm)
    except InvalidOperation:
        return None


def _ejecutar_intake_py(ruta_entrada: Path, carpeta_salida: Path, cfg: Mapping[str, Any]) -> dict[str, Any]:
    tabla = _leer_tabla_py(ruta_entrada, delimitador=cfg.get("delimiter"))
    headers: list[str] = tabla["headers"]
    filas: list[list[str]] = tabla["rows"]
    idx = {h: i for i, h in enumerate(headers)}

    value_col = cfg.get("value_col")
    currency_col = cfg.get("currency_col")
    status_col = cfg.get("status_col")
    case_col = cfg.get("case_col")
    date_col = cfg.get("date_col")
    dedup_cols = [str(c) for c in (cfg.get("dedup_cols") or ())]
    excluir = {str(s).strip().casefold() for s in (cfg.get("exclude_statuses") or ())}
    formato_num = str(cfg.get("number_format") or "strict")

    esperadas = [c for c in (value_col, currency_col, case_col, status_col, date_col, *dedup_cols) if c]
    faltantes = [c for c in esperadas if c not in idx]

    carpeta_salida.mkdir(parents=True, exist_ok=True)
    limpias: list[list[str]] = []
    cuarentena: list[list[str]] = []
    resumen_cuar: dict[str, int] = {}
    inyecciones: list[int] = []
    duplicados: list[int] = []

    tot_raw: dict[str, Decimal] = {}
    tot_clean: dict[str, Decimal] = {}
    tot_quar: dict[str, Decimal] = {}
    vistos: set[tuple[str, ...]] = set()

    if not faltantes:
        for num_fila, fila in enumerate(filas, start=1):
            curr = fila[idx[currency_col]].strip() if currency_col else ""
            curr_k = curr or "__MISSING__"
            amt_s = fila[idx[value_col]].strip() if value_col else "0"
            amt = _parsear_decimal_py(amt_s, formato_num) if value_col else Decimal("0")
            amt_sum = amt if amt is not None else Decimal("0")
            tot_raw[curr_k] = tot_raw.get(curr_k, Decimal("0")) + amt_sum

            razon: str | None = None
            estado_s = fila[idx[status_col]].strip().casefold() if status_col else ""
            if any(_es_inyeccion_py(c) for c in fila):
                razon = "INJECTION"
                inyecciones.append(num_fila)
            elif status_col and estado_s in excluir:
                razon = "EXCLUDED_STATUS"
            elif currency_col and not curr:
                razon = "MISSING_CURRENCY"
            elif value_col and amt is None:
                razon = "UNREADABLE_VALUE"
            elif dedup_cols:
                clave = tuple(_normalizar_token_py(fila[idx[c]]) for c in dedup_cols)
                if clave in vistos:
                    razon = "DUPLICATE_NORMALIZED_KEY"
                    duplicados.append(num_fila)
                else:
                    vistos.add(clave)

            if razon is None:
                limpias.append(fila)
                tot_clean[curr_k] = tot_clean.get(curr_k, Decimal("0")) + amt_sum
            else:
                resumen_cuar[razon] = resumen_cuar.get(razon, 0) + 1
                tot_quar[curr_k] = tot_quar.get(curr_k, Decimal("0")) + amt_sum
                cuarentena.append([str(num_fila), razon, json.dumps(fila, ensure_ascii=False)])

    def _f4(d: Decimal) -> str:
        return f"{d.quantize(Decimal('0.0001'))}"

    monedas_rep: dict[str, dict[str, str]] = {}
    todas_conservadas = True
    for curr_k in sorted(tot_raw):
        r = tot_raw[curr_k]
        c = tot_clean.get(curr_k, Decimal("0"))
        q = tot_quar.get(curr_k, Decimal("0"))
        delta = (c + q) - r
        if delta != Decimal("0"):
            todas_conservadas = False
        monedas_rep[curr_k] = {
            "raw_total": _f4(r),
            "clean_total": _f4(c),
            "quarantine_total": _f4(q),
            "delta": _f4(delta),
        }

    clean_path = carpeta_salida / "clean.csv"
    quar_path = carpeta_salida / "quarantine.csv"
    dossier_path = carpeta_salida / "DOSSIER.md"
    manifest_path = carpeta_salida / "manifest.json"

    with clean_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(headers)
        w.writerows(limpias)

    with quar_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["row_number", "reason", "raw_row_json"])
        w.writerows(cuarentena)

    verdict = "NOT_EVALUABLE" if faltantes else ("PASS_WITH_QUARANTINE" if cuarentena else "PASS")
    dossier_path.write_text(
        "\n".join(
            [
                "# Intake Dossier (Python Fallback)",
                "",
                f"- Verdict: `{verdict}`",
                f"- Raw rows: {len(filas)}",
                f"- Clean rows: {len(limpias)}",
                f"- Quarantine rows: {len(cuarentena)}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    artefactos: dict[str, dict[str, Any]] = {}
    for art in (clean_path, quar_path, dossier_path):
        b = art.read_bytes()
        artefactos[art.name] = {"sha256": hashlib.sha256(b).hexdigest(), "bytes": len(b)}

    cons = {
        "raw_rows": len(filas) if not faltantes else 0,
        "clean_rows": len(limpias),
        "quarantine_rows": len(cuarentena),
        "row_conservation_ok": (len(limpias) + len(cuarentena) == len(filas)) if not faltantes else True,
        "all_currencies_conserved": todas_conservadas,
        "currencies": monedas_rep,
    }
    manifest_sha = hashlib.sha256(
        json.dumps(
            {
                "verdict": verdict,
                "input_sha256": tabla["input_sha256"],
                "conservation": cons,
                "artifacts": artefactos,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    manifiesto: dict[str, Any] = {
        "verdict": verdict,
        "backend": "python-fallback",
        "schema_fingerprint": tabla["schema_fingerprint"],
        "input_sha256": tabla["input_sha256"],
        "manifest_sha256": manifest_sha,
        "created_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "missing_columns": faltantes,
        "quarantine_summary": dict(sorted(resumen_cuar.items())),
        "injection_findings": inyecciones,
        "duplicates": duplicados,
        "conservation": cons,
        "artifacts": artefactos,
    }
    manifest_path.write_text(json.dumps(manifiesto, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifiesto


def _verificar_paquete_py(ruta_dir: Path) -> dict[str, Any]:
    manifest_path = ruta_dir / "manifest.json"
    if not manifest_path.is_file():
        return {"ok": False, "checked_files": 0, "errors": ["ARTIFACT_TAMPERED: falta manifest.json"]}
    try:
        man = json.loads(manifest_path.read_text(encoding="utf-8"), parse_float=_rechazar_flotante)
    except (OSError, ValueError) as exc:
        return {"ok": False, "checked_files": 0, "errors": [f"ARTIFACT_TAMPERED: manifest invalido ({exc})"]}
    artefactos = man.get("artifacts")
    if not isinstance(artefactos, dict):
        return {"ok": False, "checked_files": 0, "errors": ["ARTIFACT_TAMPERED: faltan hashes de artefactos"]}
    errores: list[str] = []
    revisados = 0
    for nombre in ("clean.csv", "quarantine.csv", "DOSSIER.md"):
        obj = ruta_dir / nombre
        meta = artefactos.get(nombre)
        if not obj.is_file() or not isinstance(meta, dict):
            errores.append(f"ARTIFACT_TAMPERED: falta {nombre}")
            continue
        revisados += 1
        actual = hashlib.sha256(obj.read_bytes()).hexdigest()
        if actual != meta.get("sha256"):
            errores.append(f"ARTIFACT_TAMPERED: {nombre} modificado")
    return {"ok": not errores, "checked_files": revisados, "errors": errores}


def perfilar_planilla(ruta: str | Path, *, delimitador: str | None = None) -> dict[str, Any]:
    """Perfila una planilla CSV/XLSX con ``profile_sheet`` de Rust o fallback puro en Python."""
    ruta_p = Path(ruta)
    lib = _cargar_dll()
    if lib is not None:
        delim_b = delimitador.encode("utf-8") if delimitador is not None else None
        ptr = lib.ni_profile_sheet_json(str(ruta_p).encode("utf-8"), delim_b, 3)
        crudo = _verificar_ok_ffi(_consumir_json_ffi(lib, ptr))
    elif descubrir_cli() is not None or _tiene_override_binario():
        args = ["profile-sheet", str(ruta_p), "--max-samples", "3"]
        if delimitador is not None:
            args.extend(["--delimiter", delimitador])
        crudo = _ejecutar_cli(args)
    else:
        crudo = _leer_tabla_py(ruta_p, delimitador=delimitador)

    muestras = [dict(fila) for fila in (crudo.get("sample_rows") or [])[:3]]
    return {
        "schema_fingerprint": str(crudo["schema_fingerprint"]),
        "encoding": str(crudo["encoding"]),
        "delimiter": str(crudo["delimiter"]),
        "had_utf8_bom": bool(crudo.get("had_utf8_bom", False)),
        "row_count": int(crudo.get("row_count", 0)),
        "headers": [str(h) for h in (crudo.get("headers") or [])],
        "sample_rows": muestras,
        "column_summaries": list(crudo.get("column_summaries") or []),
        "inferred_date_order": crudo.get("inferred_date_order"),
        "injection_detected": bool(crudo.get("injection_detected", False)),
        "input_sha256": str(crudo.get("input_sha256") or ""),
    }


def ejecutar_intake(
    ruta_entrada: str | Path,
    carpeta_salida: str | Path,
    contrato: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Ejecuta ``run_intake`` en Rust (o fallback Python si no hay binario) y devuelve el manifiesto."""
    cfg = dict(contrato or {})
    lib = _cargar_dll()
    if lib is not None:
        ptr = lib.ni_run_intake_json(
            str(ruta_entrada).encode("utf-8"),
            str(carpeta_salida).encode("utf-8"),
            json.dumps(cfg, ensure_ascii=False).encode("utf-8"),
        )
        res = _verificar_ok_ffi(_consumir_json_ffi(lib, ptr))
        res.pop("ok", None)
        return res

    if descubrir_cli() is None and not _tiene_override_binario():
        return _ejecutar_intake_py(Path(ruta_entrada), Path(carpeta_salida), cfg)

    args = ["intake", str(ruta_entrada), "--out-dir", str(carpeta_salida)]
    mapa_flags = (
        ("--delimiter", "delimiter"),
        ("--number-format", "number_format"),
        ("--date-format", "date_format"),
        ("--case-col", "case_col"),
        ("--value-col", "value_col"),
        ("--ref-value-col", "ref_value_col"),
        ("--date-col", "date_col"),
        ("--entity-col", "entity_col"),
        ("--currency-col", "currency_col"),
        ("--status-col", "status_col"),
        ("--threshold", "threshold"),
        ("--sheet", "sheet_name"),
    )
    for flag, clave in mapa_flags:
        if cfg.get(clave) is not None:
            args.extend([flag, str(cfg[clave])])
    if cfg.get("header_row") is not None:
        args.extend(["--header-row", str(cfg["header_row"])])
    if cfg.get("window_days") is not None:
        args.extend(["--window-days", str(cfg["window_days"])])
    for st in cfg.get("exclude_statuses") or ():
        args.extend(["--exclude-status", str(st)])
    for col in cfg.get("dedup_cols") or ():
        args.extend(["--dedup-col", str(col)])
    for col in cfg.get("text_cols") or ():
        args.extend(["--text-col", str(col)])
    return _ejecutar_cli(args)


def _verificar_paquete_nativo(carpeta_paquete: str | Path) -> dict[str, Any]:
    ruta_dir = Path(carpeta_paquete)
    lib = _cargar_dll()
    if lib is not None:
        ptr = lib.ni_verify_pack_json(str(ruta_dir).encode("utf-8"))
        rep = _consumir_json_ffi(lib, ptr)
    elif descubrir_cli() is not None or _tiene_override_binario():
        rep = _ejecutar_cli(["verify-pack", str(ruta_dir)])
    else:
        return _verificar_paquete_py(ruta_dir)

    if "errors" not in rep and not rep.get("ok", False):
        codigo = rep.get("code", "VERIFY_PACK_FAILED")
        detalle = rep.get("detail", "error en verify_pack")
        return {"ok": False, "checked_files": 0, "errors": [f"{codigo}:{detalle}"]}
    return {
        "ok": bool(rep.get("ok", False)),
        "checked_files": int(rep.get("checked_files", 0)),
        "errors": [str(e) for e in (rep.get("errors") or [])],
    }


def _leer_manifiesto_verificado(carpeta_paquete: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    verificacion = _verificar_paquete_nativo(carpeta_paquete)
    if not verificacion["ok"]:
        return verificacion, {}
    ruta_manifiesto = carpeta_paquete / "manifest.json"
    try:
        crudo = ruta_manifiesto.read_text(encoding="utf-8")
        manifiesto = json.loads(crudo, parse_float=_rechazar_flotante)
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "checked_files": verificacion["checked_files"],
            "errors": [*verificacion["errors"], f"MANIFEST_READ_ERROR:{exc}"],
        }, {}
    if not isinstance(manifiesto, dict):
        return {
            "ok": False,
            "checked_files": verificacion["checked_files"],
            "errors": ["MANIFEST_READ_ERROR:manifest must be JSON object"],
        }, {}
    return verificacion, manifiesto


def _extraer_issues(manifiesto: Mapping[str, Any], resumen_cuarentena: Mapping[str, int]) -> list[str]:
    issues: list[str] = []
    verdict = str(manifiesto.get("verdict") or "NOT_EVALUABLE")
    reason = manifiesto.get("reason")
    if reason:
        issues.append(str(reason))
    cons = manifiesto.get("conservation") or {}
    if not bool(cons.get("row_conservation_ok", False)):
        issues.append("ROW_CONSERVATION_FAILED")
    if not bool(cons.get("all_currencies_conserved", False)):
        issues.append("CURRENCY_CONSERVATION_FAILED")
    sem = manifiesto.get("semantics")
    if isinstance(sem, Mapping) and not sem.get("safe_to_sum", True) and sem.get("status"):
        issues.append(f"SEMANTICS:{sem['status']}")
    splits = manifiesto.get("split_probe")
    if isinstance(splits, Mapping):
        alertas = splits.get("alerts") or []
        if alertas:
            issues.append(f"SPLIT_ALERTS:{len(alertas)}")
    injs = manifiesto.get("injection_findings") or []
    if injs:
        issues.append(f"INJECTION_FINDINGS:{len(injs)}")
    for codigo, cantidad in resumen_cuarentena.items():
        issues.append(f"QUARANTINE:{codigo}:{cantidad}")
    if verdict == "FAIL" and "VERDICT_FAIL" not in issues:
        issues.insert(0, "VERDICT_FAIL")
    return issues


def resumir_paquete_intake(carpeta_paquete: str | Path) -> dict[str, Any]:
    """Verifica fail-closed un paquete intake y extrae su tarjeta de gobernanza sin PII ni sellos."""
    carpeta = Path(carpeta_paquete)
    verificacion, manifiesto = _leer_manifiesto_verificado(carpeta)
    if not verificacion["ok"]:
        return {
            "ok": False,
            "verdict": "UNVERIFIED",
            "raw_rows": 0,
            "clean_rows": 0,
            "quarantine_rows": 0,
            "all_currencies_conserved": False,
            "quarantine_summary": {},
            "issues": list(verificacion["errors"]) or ["VERIFY_PACK_FAILED"],
        }

    cons = manifiesto.get("conservation") or {}
    quar = {
        str(k): int(v)
        for k, v in sorted((manifiesto.get("quarantine_summary") or {}).items())
    }
    return {
        "ok": True,
        "verdict": str(manifiesto.get("verdict") or "NOT_EVALUABLE"),
        "raw_rows": int(cons.get("raw_rows", 0)),
        "clean_rows": int(cons.get("clean_rows", 0)),
        "quarantine_rows": int(cons.get("quarantine_rows", 0)),
        "all_currencies_conserved": bool(cons.get("all_currencies_conserved", False)),
        "quarantine_summary": quar,
        "issues": _extraer_issues(manifiesto, quar),
    }


def _normalizar_utc_z(valor: str | None) -> str:
    if not valor:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    dt = datetime.fromisoformat(valor)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def emitir_sobre_intake(
    carpeta_paquete: str | Path,
    *,
    contrato: Path = CONTRATO_POR_DEFECTO,
    occurred_at: str | None = None,
    producer: str = "narvi-intake",
    stream: str = "cuarentena",
) -> list[dict[str, Any]]:
    """Verifica el paquete fail-closed con Rust y emite un flujo ``event-envelope/1`` sellado."""
    ruta_contrato = Path(contrato).resolve()
    verificador = leer_eventos.cargar_verificador(ruta_contrato)

    carpeta = Path(carpeta_paquete)
    verificacion, manifiesto = _leer_manifiesto_verificado(carpeta)
    if not verificacion["ok"]:
        detalle = "; ".join(verificacion["errors"]) or "fallo verify_pack"
        raise ErrorPuenteIntake(f"paquete intake no verificado ({detalle})")

    cons = manifiesto.get("conservation") or {}
    quar = {
        str(k): int(v)
        for k, v in sorted((manifiesto.get("quarantine_summary") or {}).items())
    }
    verdict = str(manifiesto.get("verdict") or "NOT_EVALUABLE")
    raw_rows = int(cons.get("raw_rows", 0))
    clean_rows = int(cons.get("clean_rows", 0))
    quarantine_rows = int(cons.get("quarantine_rows", 0))
    all_currencies = bool(cons.get("all_currencies_conserved", False))
    row_ok = bool(cons.get("row_conservation_ok", False))
    es_pass_limpio = verdict == "PASS" and quarantine_rows == 0 and all_currencies and row_ok

    manifest_sha = str(manifiesto.get("manifest_sha256") or "")
    input_sha = str(manifiesto.get("input_sha256") or "")
    pack_id = f"pack-{manifest_sha[:16]}" if manifest_sha else f"pack-{carpeta.name}"
    event_id = (
        f"intake:{manifest_sha[:32]}:verified"
        if manifest_sha
        else f"intake:{carpeta.name}:verified"
    )[:128]

    cuando = _normalizar_utc_z(occurred_at or manifiesto.get("created_at_utc"))
    registrado = _normalizar_utc_z(None)

    sem = manifiesto.get("semantics")
    splits = manifiesto.get("split_probe")
    injs = manifiesto.get("injection_findings") or []
    dups = manifiesto.get("duplicates") or []

    payload = {
        "verified": True,
        "verdict": verdict,
        "raw_rows": raw_rows,
        "clean_rows": clean_rows,
        "quarantine_rows": quarantine_rows,
        "all_currencies_conserved": all_currencies,
        "row_conservation_ok": row_ok,
        "quarantine_summary": quar,
        "currencies": dict(cons.get("currencies") or {}),
        "semantics_status": sem.get("status") if isinstance(sem, Mapping) else None,
        "safe_to_sum": (
            bool(sem.get("safe_to_sum"))
            if isinstance(sem, Mapping) and "safe_to_sum" in sem
            else None
        ),
        "split_alerts": len(splits.get("alerts") or []) if isinstance(splits, Mapping) else 0,
        "injection_hits": len(injs),
        "duplicate_groups": len(dups),
        "issues": _extraer_issues(manifiesto, quar),
        "input_sha256": input_sha,
        "manifest_sha256": manifest_sha,
    }

    resumen = (
        f"Intake {verdict}: {clean_rows} limpias, {quarantine_rows} en cuarentena "
        f"de {raw_rows} filas (conservacion={'OK' if all_currencies else 'FALLA'})"
    )[:280]

    objetos = [{"type": "intake-pack", "id": pack_id}]
    if input_sha:
        objetos.append({"type": "input-file", "id": f"sha256-{input_sha[:16]}"})

    evento = {
        "producer": producer,
        "stream": stream,
        "event_id": event_id,
        "event_type": "intake.pack.verified",
        "kind": "record" if es_pass_limpio else "alert",
        "actor": {"type": "system", "role": "intake-gate", "seal": None},
        "objects": objetos,
        "summary": resumen,
        "occurred_at": cuando,
        "recorded_at": registrado,
        "signature_ref": None,
        "payload": payload,
    }

    sobres = [verificador.seal(evento)]
    problemas = verificador.verify_stream(sobres)
    if problemas:
        raise ErrorPuenteIntake(
            f"el sobre emitido no paso verify_stream: {'; '.join(problemas)}"
        )
    return sobres
