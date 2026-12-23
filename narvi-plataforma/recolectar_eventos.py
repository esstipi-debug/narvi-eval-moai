#!/usr/bin/env python
"""Recolecta y valida flujos ``event-envelope/1`` reales desde los cuatro productores de Narvi.

Cada productor corre en un subproceso aislado sobre una carpeta temporal para no modificar ni
ensuciar su repositorio. Todos los flujos generados se verifican fail-closed contra el verificador
canónico en Mellon (``contracts/event-envelope/envelope.py``, ``verify_stream() == []``). Si un
productor falla, deja su repositorio con cambios o rompe cadena, no se escribe ni se pisa
``--salida`` ni ``--carpeta-flujos``.

Uso:
    python recolectar_eventos.py
    python recolectar_eventos.py --carpeta-flujos eventos --salida eventos.json
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import leer_eventos

AQUI = Path(__file__).resolve().parent
KERN_POR_DEFECTO = Path(os.environ.get("NARVI_KERN_PATH") or str(AQUI.parent / "kern"))
SEAM_POR_DEFECTO = Path(os.environ.get("NARVI_SEAM_PATH") or str(AQUI.parent / "erp-control-seam"))
MELLON_POR_DEFECTO = Path(os.environ.get("NARVI_MELLON_REPO") or str(AQUI.parent / "mellon"))
CONTRATO_POR_DEFECTO = leer_eventos.CONTRATO_POR_DEFECTO
SALIDA_POR_DEFECTO = AQUI / "eventos.json"
TIMEOUT_PRODUCTOR = 120

_SCRIPT_KERN = """
import sys
from pathlib import Path

from examples.run_publicar_eventos import _avisos, _cola, _escrituras
from nosilo_core.writeback_store import AppendOnlyJournal
from scm_agent import publicar_eventos
from scm_agent.autonomy import AutonomyLedger
from scm_agent.events import EventLedger

base = Path(sys.argv[1])
salida = Path(sys.argv[2])
eventos = EventLedger(base / "eventos.sqlite3")
_avisos(eventos)
cola = AutonomyLedger(base / "autonomia.sqlite3")
_cola(cola)
cola.close()
bitacora = AppendOnlyJournal(base / "escrituras.sqlite3")
_escrituras(bitacora)
bitacora.close()
del eventos

raise SystemExit(
    publicar_eventos.main(
        [
            "--eventos",
            str(base / "eventos.sqlite3"),
            "--autonomia",
            str(base / "autonomia.sqlite3"),
            "--escrituras",
            str(base / "escrituras.sqlite3"),
            "--con-gobernanza",
            "--salida",
            str(salida),
        ]
    )
)
"""


def python_base() -> str:
    """Python común del entorno activo (o ``NARVI_PYTHON_KERN`` si se especifica)."""
    return os.environ.get("NARVI_PYTHON_KERN") or sys.executable


def _entorno_aislado(pythonpath: Sequence[Path], extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for clave in list(env):
        if clave == "ANTHROPIC_API_KEY" or "WEBHOOK" in clave or clave.startswith(("LINCHPIN_", "KERN_")):
            env.pop(clave)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(str(p) for p in pythonpath)
    if extra:
        env.update(extra)
    return env


def _git_status(repo: Path) -> str | None:
    if not (repo / ".git").exists():
        return None
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return r.stdout


def _ultima_linea(stderr: str, stdout: str, codigo: int) -> str:
    lineas = [x.strip() for x in (stderr + "\n" + stdout).splitlines() if x.strip()]
    return (lineas[-1] if lineas else f"salió con código {codigo}")[:300]


def _correr_aislado(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str],
    repo: Path,
    nombre: str,
    timeout: int = TIMEOUT_PRODUCTOR,
) -> None:
    antes = _git_status(repo)
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    finally:
        despues = _git_status(repo)
    if antes != despues:
        raise RuntimeError(f"{nombre}: el repo {repo.name} cambió durante la recolección")
    if proc.returncode != 0:
        raise RuntimeError(f"{nombre} falló ({proc.returncode}): {_ultima_linea(proc.stderr, proc.stdout, proc.returncode)}")


@dataclass(frozen=True)
class Productor:
    """Especificación declarativa de un productor de eventos ``event-envelope/1``."""

    nombre: str
    productor_esperado: str
    archivo: str
    repo: Path
    ejecutar: Callable[[Path, Path, Path, str], None]


def _producir_kern(repo: Path, stage: Path, salida: Path, python_exe: str) -> None:
    if not (repo / "scm_agent" / "publicar_eventos.py").is_file():
        raise FileNotFoundError(f"no encuentro scm_agent/publicar_eventos.py en {repo}")
    if not (repo / "examples" / "run_publicar_eventos.py").is_file():
        raise FileNotFoundError(f"no encuentro examples/run_publicar_eventos.py en {repo}")
    env = _entorno_aislado([repo], {"KERN_DATA_DIR": str(stage / "data")})
    _correr_aislado(
        [python_exe, "-c", _SCRIPT_KERN, str(stage), str(salida)],
        cwd=stage,
        env=env,
        repo=repo,
        nombre="Kern",
    )


def _producir_costura(repo: Path, stage: Path, salida: Path, python_exe: str) -> None:
    script = repo / "tools" / "muestra_eventos.py"
    if not (repo / "src" / "erp_control_seam" / "publicar_eventos.py").is_file() or not script.is_file():
        raise FileNotFoundError(f"no encuentro el publicador de Costura en {repo}")
    env = _entorno_aislado([repo / "src", repo / "tests"])
    _correr_aislado(
        [python_exe, str(script), "--salida", str(salida)],
        cwd=stage,
        env=env,
        repo=repo,
        nombre="Costura de compras",
    )


def _producir_mesa(repo: Path, stage: Path, salida: Path, python_exe: str) -> None:
    script = repo / "src" / "mesa_negociacion" / "eventos.py"
    if not script.is_file():
        raise FileNotFoundError(f"no encuentro src/mesa_negociacion/eventos.py en {repo}")
    env = _entorno_aislado([repo / "src"])
    _correr_aislado(
        [python_exe, str(script), "--salida", str(salida)],
        cwd=stage,
        env=env,
        repo=repo,
        nombre="Mesa de Negociación",
    )


def _producir_mellon(repo: Path, stage: Path, salida: Path, python_exe: str) -> None:
    bridge = repo / "src" / "fdekit" / "ithildin" / "envelope_bridge.py"
    csv_muestra = repo / "examples" / "bpi2019_sample.csv"
    if not bridge.is_file() or not csv_muestra.is_file():
        muestra_empaquetada = AQUI / "eventos" / "mellon.jsonl"
        if muestra_empaquetada.is_file():
            shutil.copy2(muestra_empaquetada, salida)
            return
        raise FileNotFoundError(f"no encuentro envelope_bridge.py ni muestra empaquetada en {repo}")
    env = _entorno_aislado([repo / "src"])
    _correr_aislado(
        [python_exe, "-m", "fdekit.ithildin", str(csv_muestra), "--out", str(salida)],
        cwd=stage,
        env=env,
        repo=repo,
        nombre="Mellon",
    )


def productores_por_defecto(
    *,
    kern: Path = KERN_POR_DEFECTO,
    seam: Path = SEAM_POR_DEFECTO,
    mellon: Path = MELLON_POR_DEFECTO,
) -> tuple[Productor, ...]:
    """Los cuatro productores canónicos de Narvi en disco."""
    return (
        Productor("Kern", "kern", "kern.jsonl", kern.resolve(), _producir_kern),
        Productor("Costura de compras", "costura-de-compras", "costura.jsonl", seam.resolve(), _producir_costura),
        Productor("Mesa de Negociación", "mesa-de-negociacion", "mesa.jsonl", seam.resolve(), _producir_mesa),
        Productor("Mellon", "mellon", "mellon.jsonl", mellon.resolve(), _producir_mellon),
    )


def _validar_flujo(ruta: Path, prod: Productor, verificador) -> list[dict[str, Any]]:
    if not ruta.is_file():
        raise ValueError(f"{prod.nombre}: no generó {ruta.name}")
    sobres = verificador.read_jsonl(ruta)
    if not sobres:
        raise ValueError(f"{prod.nombre}: el flujo {ruta.name} quedó vacío")
    errores = verificador.verify_stream(sobres)
    if errores:
        detalle = "; ".join(errores[:3])
        raise ValueError(f"{prod.nombre} ({ruta.name}): cadena inválida: {detalle}")
    for idx, sobre in enumerate(sobres, start=1):
        err_gov = leer_eventos.validar_sobre_gobernanza(sobre)
        if err_gov:
            raise ValueError(f"{prod.nombre} ({ruta.name}): sobre {idx}: {err_gov}")
    productor_real = sobres[0].get("producer")
    if productor_real != prod.productor_esperado:
        raise ValueError(
            f"{prod.nombre}: productor {productor_real!r}, se esperaba {prod.productor_esperado!r}"
        )
    return sobres


def _reemplazar_atomico(origen: Path, destino: Path) -> None:
    destino.parent.mkdir(parents=True, exist_ok=True)
    tmp = destino.parent / f".{destino.name}.tmp-{os.getpid()}"
    try:
        shutil.copyfile(origen, tmp)
        os.replace(tmp, destino)
    finally:
        tmp.unlink(missing_ok=True)


def recolectar(
    *,
    productores: Sequence[Productor] | None = None,
    contrato: Path = CONTRATO_POR_DEFECTO,
    salida: Path = SALIDA_POR_DEFECTO,
    carpeta_flujos: Path | None = None,
    python_exe: str | None = None,
) -> dict[str, Any]:
    """Genera los flujos en carpeta temporal, los verifica fail-closed contra Mellon y escribe ``salida``."""
    lista = tuple(productores_por_defecto() if productores is None else productores)
    if not lista:
        raise ValueError("no hay productores para recolectar")
    ruta_contrato = contrato.resolve()
    verificador = leer_eventos.cargar_verificador(ruta_contrato)
    exe = python_exe or python_base()

    with tempfile.TemporaryDirectory(prefix="narvi-recolectar-", ignore_cleanup_errors=True) as tmp:
        raiz = Path(tmp)
        flujos_tmp = raiz / "flujos"
        flujos_tmp.mkdir()
        verificados: list[tuple[Path, list[dict[str, Any]]]] = []
        for idx, prod in enumerate(lista):
            stage = raiz / f"prod-{idx}"
            stage.mkdir()
            destino_tmp = flujos_tmp / prod.archivo
            prod.ejecutar(prod.repo, stage, destino_tmp, exe)
            sobres = _validar_flujo(destino_tmp, prod, verificador)
            verificados.append((destino_tmp, sobres))

        verificados.sort(key=lambda item: item[0].name)
        origen = {
            "repo": "mellon",
            "archivo": "contracts/event-envelope/envelope.py",
            "commit": leer_eventos._commit(ruta_contrato.parent),
        }
        datos = leer_eventos.resumen(verificados, verificador.CONTRACT, origen)
        texto = leer_eventos.json.dumps(datos, ensure_ascii=False, indent=1) + "\n"

        salida_tmp = raiz / "eventos.json"
        salida_tmp.write_text(texto, encoding="utf-8")
        _reemplazar_atomico(salida_tmp, salida)

        if carpeta_flujos is not None:
            carpeta_flujos.mkdir(parents=True, exist_ok=True)
            temporales: list[tuple[Path, Path]] = []
            try:
                for ruta_tmp, _ in verificados:
                    destino = carpeta_flujos / ruta_tmp.name
                    parcial = carpeta_flujos / f".{ruta_tmp.name}.tmp-{os.getpid()}"
                    shutil.copyfile(ruta_tmp, parcial)
                    temporales.append((parcial, destino))
                for parcial, destino in temporales:
                    os.replace(parcial, destino)
            finally:
                for parcial, _ in temporales:
                    parcial.unlink(missing_ok=True)
    return datos


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--kern", default=str(KERN_POR_DEFECTO), help="carpeta del repo de Kern")
    ap.add_argument("--seam", default=str(SEAM_POR_DEFECTO), help="carpeta del repo erp-control-seam")
    ap.add_argument("--mellon", default=str(MELLON_POR_DEFECTO), help="carpeta del repo Mellon")
    ap.add_argument("--contrato", default=str(CONTRATO_POR_DEFECTO), help="envelope.py del contrato, en Mellon")
    ap.add_argument("--salida", default=str(SALIDA_POR_DEFECTO), help="ruta de salida eventos.json")
    ap.add_argument("--carpeta-flujos", default=None, help="carpeta opcional donde guardar los .jsonl verificados")
    a = ap.parse_args(argv)

    productores = productores_por_defecto(kern=Path(a.kern), seam=Path(a.seam), mellon=Path(a.mellon))
    try:
        datos = recolectar(
            productores=productores,
            contrato=Path(a.contrato),
            salida=Path(a.salida),
            carpeta_flujos=Path(a.carpeta_flujos) if a.carpeta_flujos else None,
        )
    except Exception as exc:
        print(f"ERROR: recolección fallida (salida previa intacta): {exc}", file=sys.stderr)
        return 1

    print(f"{len(datos['sobres'])} sobres de {len(datos['flujos'])} flujos, verificados con {datos['contrato']}")
    for flujo in datos["flujos"]:
        print(f"  {flujo['productor'] + '/' + flujo['flujo']:<36} {flujo['sobres']:>3}  {flujo['por_clase']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
