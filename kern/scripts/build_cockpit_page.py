"""Arma la pagina del Decision Cockpit en un solo archivo y le congela una corrida real.

    python scripts/build_cockpit_page.py              # rearma con la corrida que ya trae el archivo
    python scripts/build_cockpit_page.py --refresh    # vuelve a correr las muestras y congela el resultado
    python scripts/build_cockpit_page.py --copy-to <otra ruta>/cockpit.html   # copia identica

Las fuentes viven en ``webapp/cockpit_page/`` (plantilla, estilos y tres archivos
de logica). La salida es ``webapp/static/cockpit/index.html``: un archivo
autocontenido, sin llamadas a otros servidores, que tambien se puede abrir sin
servidor.

Para ese modo la pagina lleva adentro una corrida REAL: lo que respondieron las
direcciones ``/api/cockpit/*`` al pasar cada planilla de muestra por el motor
(ingesta con su Pre-Flight, plan, vista de cada decision del catalogo, aprobacion y deshacer). ``--refresh`` la genera en memoria con el
mismo servidor, en una carpeta temporal. ``tests/test_cockpit_page.py`` falla si
esos numeros dejan de coincidir con los que el motor devuelve hoy, o si el
archivo publicado ya no es el que sale de las fuentes.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

SOURCES = REPO / "webapp" / "cockpit_page"
OUTPUT = REPO / "webapp" / "static" / "cockpit" / "index.html"
_SNAPSHOT_TAG = '<script id="narvi-snapshot" type="application/json">'
_SNAPSHOT_RE = re.compile(re.escape(_SNAPSHOT_TAG) + r"(.*?)</script>", re.DOTALL)
#: Campos que cambian en cada corrida sin que cambie el plan: no se comparan.
_VOLATILE = frozenset({"session", "sha256", "approved_at", "expires_at", "signature", "signed"})


def build_page(snapshot: dict) -> str:
    """La pagina completa: plantilla + estilos + logica + la corrida congelada."""
    css = (SOURCES / "cockpit.css").read_text(encoding="utf-8").strip()
    js = "\n".join(
        (SOURCES / name).read_text(encoding="utf-8").strip()
        for name in ("cockpit.core.js", "cockpit.views.js", "cockpit.decision.js")
    )
    # ``<`` escapado: ningun dato puede cerrar la etiqueta que lo contiene.
    data = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).replace("<", "\\u003c")
    page = (SOURCES / "template.html").read_text(encoding="utf-8")
    return page.replace("/*__CSS__*/", css).replace("/*__JS__*/", js).replace("__SNAPSHOT__", data)


def read_snapshot(page: str) -> dict:
    """La corrida congelada que trae una pagina ya armada."""
    match = _SNAPSHOT_RE.search(page)
    if match is None:
        raise ValueError("la pagina no trae una corrida congelada")
    return json.loads(match.group(1))


def stable(value: object) -> object:
    """Lo que tiene que repetirse de una corrida a otra: todo menos sesion, fechas, huellas y firma."""
    if isinstance(value, dict):
        return {key: stable(item) for key, item in value.items() if key not in _VOLATILE}
    if isinstance(value, list):
        return [stable(item) for item in value]
    return value


def _ok(response) -> dict:
    if response.status_code != 200:
        raise RuntimeError(f"{response.request.method} {response.request.url.path}: {response.status_code} {response.text}")
    return response.json()


def run_sample(client, sample_id: str) -> dict:
    """Pasa una muestra por las direcciones del cockpit y devuelve cada respuesta.

    Incluye la vista del paso 3 para cada intencion del catalogo, sin cifras tipeadas: sin
    servidor la pagina no calcula la tarjeta de compra, y lo dice.
    """
    intake = _ok(client.post("/api/cockpit/intake", data={"sample": sample_id}))
    session = intake["session"]
    solve = _ok(client.post("/api/cockpit/solve", json={"session": session}))
    catalogo = _ok(client.get("/api/cockpit/vista", params={"session": session}))["intenciones"]
    vistas = {item["id"]: _ok(client.get("/api/cockpit/vista", params={"session": session, "intencion": item["id"]}))
              for item in catalogo}
    run = {"intake": intake, "solve": solve, "vistas": vistas}
    if solve["changeset"] is None:
        return run
    approval = client.post(
        "/api/cockpit/approve-t2",
        json={"session": session, "changeset_key": solve["changeset"]["key"],
              "content_hash": solve["changeset"]["content_hash"]},
    )
    if approval.status_code != 200:
        # Un rechazo tambien es un resultado real (p. ej. el plan supera el umbral financiero).
        run["approve_error"] = {"status": approval.status_code, "detail": approval.json()["detail"]}
        return run
    run["approve"] = approval.json()
    run["rollback"] = _ok(client.post("/api/cockpit/rollback", json={"session": session}))
    return run


def _commit() -> str:
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=REPO, capture_output=True,
                              text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=REPO, capture_output=True,
                               text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "desconocido"
    return head + (" con cambios sin commit" if dirty else "")


def freeze() -> dict:
    """Corre las muestras por el servidor, en memoria y en una carpeta temporal, y devuelve la corrida."""
    # Clave de firma de un solo uso: sella la aprobacion que se congela y muere con este proceso.
    os.environ.setdefault("LINCHPIN_APPROVAL_SECRET", secrets.token_hex(32))
    # Sin API key la app nace cerrada (2026-11-14) y /api/cockpit/* contesta 401. Las muestras
    # corren en memoria, sin red: se abre con el interruptor de desarrollo, como un test.
    os.environ.setdefault("LINCHPIN_ALLOW_OPEN_API", "1")
    from fastapi.testclient import TestClient

    import webapp.app as host
    from webapp import cockpit

    previous = (host.JOBS_OUTPUT_DIR, cockpit.SESSIONS_DIR)
    # Las aprobaciones que se congelan no van a la bitacora durable de quien arma la pagina.
    bitacora = "LINCHPIN_COCKPIT_BITACORA_PATH"
    previa_bitacora = os.environ.get(bitacora)
    with tempfile.TemporaryDirectory() as tmp:
        host.JOBS_OUTPUT_DIR = Path(tmp) / "subidas"
        host.JOBS_OUTPUT_DIR.mkdir()
        cockpit.SESSIONS_DIR = Path(tmp) / "sesiones"
        os.environ[bitacora] = str(Path(tmp) / "cockpit_bitacora.sqlite3")
        try:
            client = TestClient(host.app)
            samples = _ok(client.get("/api/cockpit/samples"))
            runs = {sample["id"]: run_sample(client, sample["id"]) for sample in samples["samples"]}
        finally:
            host.JOBS_OUTPUT_DIR, cockpit.SESSIONS_DIR = previous
            if previa_bitacora is None:
                os.environ.pop(bitacora, None)
            else:
                os.environ[bitacora] = previa_bitacora
    meta = {"kern_commit": _commit(), "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    return {"meta": meta, "samples": samples, "runs": runs}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Arma la pagina del Decision Cockpit en un solo archivo.")
    parser.add_argument("--refresh", action="store_true", help="volver a correr las muestras y congelar el resultado")
    parser.add_argument("--copy-to", type=Path, help="dejar ademas una copia identica en esta ruta")
    args = parser.parse_args(argv)

    if args.refresh or not OUTPUT.exists():
        snapshot = freeze()
    else:
        snapshot = read_snapshot(OUTPUT.read_text(encoding="utf-8"))
    page = build_page(snapshot)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    for target in filter(None, (OUTPUT, args.copy_to)):
        target.write_text(page, encoding="utf-8", newline="\n")
        print(f"escrito {target} ({len(page.encode('utf-8')):,} bytes)")
    print(f"corrida congelada: Kern {snapshot['meta']['kern_commit']}, {snapshot['meta']['generated_at']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
