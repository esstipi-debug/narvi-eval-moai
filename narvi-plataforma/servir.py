#!/usr/bin/env python
"""Sirve la plataforma en este equipo y le pide corridas a Kern: la conexión del prototipo.

    python servir.py                    # http://127.0.0.1:8775
    python servir.py --puerto 8780 --no-abrir

Qué hace:
  - ``GET /`` arma la página con la última corrida: la que corrió acá (``.vivo/corrida.json``) o,
    si todavía no hay, la congelada del repo (``corrida.json``, que este servidor no toca), y los
    últimos eventos recolectados (``.vivo/eventos.json`` o el ``eventos.json`` congelado);
  - ``POST /api/correr`` corre ``congelar_corrida.py`` en un proceso aparte, una corrida a la vez,
    y deja su salida en ``.vivo/``, fuera del control de versiones (con refresco opcional de eventos);
  - ``POST /api/eventos`` recolecta y verifica los flujos ``event-envelope/1`` en un proceso aparte
    y deja su salida en ``.vivo/eventos.json`` sin pisar la previa si algún productor falla;
  - ``GET /api/estado`` dice si está corriendo, desde cuándo, cuánto tardó la última y si falló, y si
    Gobernanza puede consultar a Claude (nunca la llave);
  - ``POST /api/preguntar`` le pasa a Claude una pregunta que el guion no entendió (``cerebro.py``).

Con Claude, el servidor se abre con el Python del entorno aparte, que es el único que tiene el SDK:
``.venv\\Scripts\\python servir.py``. Kern sigue corriendo con el Python común del equipo.

Lo que cuida:
  - escucha solo en 127.0.0.1 y rechaza (400) todo pedido cuyo ``Host`` no sea este equipo: una
    página ajena puede hacer que su propio nombre apunte a 127.0.0.1;
  - cada ``POST`` exige su cabecera (``X-Narvi: correr``, ``X-Narvi: eventos`` o
    ``X-Narvi: preguntar``). Un formulario de otro sitio no puede mandarla, y un pedido de otro
    sitio necesitaría un permiso (CORS) que este servidor no da. Así una página ajena tampoco
    puede gastar el crédito de Claude;
  - no sirve archivos del repo: solo la página y las rutas de ``/api/``;
  - la corrida es la del congelador, con sus mismas reglas: Kern como biblioteca, su estado en una
    carpeta temporal, ``git status`` de Kern comparado antes y después, sin montos ni llegadas reales.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import armar
import cerebro as cerebro_mod
import puente_intake

AQUI = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PUERTO = 8775
TOPE_SEGUNDOS = 600  # una corrida que tarda más se corta y queda dicho
CABECERA, VALOR, VALOR_PREGUNTA, VALOR_EVENTOS = "X-Narvi", "correr", "preguntar", "eventos"
TOPE_CUERPO = 16 * 1024  # una pregunta y unas pocas líneas de conversación entran de sobra


def python_kern() -> str:
    """El Python con el que corre Kern (por defecto el intérprete activo o ``NARVI_PYTHON_KERN``)."""
    return os.environ.get("NARVI_PYTHON_KERN") or sys.executable


def ahora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def motivo(r: subprocess.CompletedProcess) -> str:
    """Por qué falló el congelador, en una línea: la última que escribió, sin la traza entera."""
    salida = (r.stdout or "").splitlines()
    if r.returncode == 1 and any("Kern intacto: False" in x for x in salida):
        return "el repo de Kern cambió durante la corrida, así que no se usa"
    lineas = [x.strip() for x in (r.stderr or "").splitlines() + salida if x.strip()]
    return (lineas[-1] if lineas else f"salió con código {r.returncode}")[:300]


def _terminar_proceso(proc: subprocess.Popen | None) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _ejecutar_salida_json(
    comando: list[str],
    nueva: Path,
    salida: Path,
    *,
    registrar_proc,
    validar=None,
    etiqueta: str = "la corrida",
) -> str | None:
    """Corre un subproceso con ``--salida <nueva>``, valida JSON y reemplaza ``salida`` de forma atómica."""
    try:
        proc = subprocess.Popen(
            [*comando, "--salida", str(nueva)],
            cwd=AQUI,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        registrar_proc(proc)
        try:
            stdout, stderr = proc.communicate(timeout=TOPE_SEGUNDOS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        r = subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
        if r.returncode != 0:
            return motivo(r)
        datos = json.loads(nueva.read_text(encoding="utf-8"))
        if validar is not None:
            validar(datos)
        os.replace(nueva, salida)
        return None
    except subprocess.TimeoutExpired:
        return f"tardó más de {TOPE_SEGUNDOS} s y se cortó"
    except (OSError, ValueError) as exc:
        return f"{etiqueta} no dejó un archivo legible ({type(exc).__name__})"
    finally:
        nueva.unlink(missing_ok=True)


def _validar_eventos_json(datos: object) -> None:
    if not isinstance(datos, dict) or not isinstance(datos.get("flujos"), list) or not isinstance(datos.get("sobres"), list):
        raise ValueError("estructura inválida de eventos.json")


def _quiere_refrescar_eventos(ruta_completa: str, crudo: bytes | None) -> bool:
    """True si POST /api/correr pidió refrescar también los eventos."""
    if "?" in ruta_completa:
        qs = parse_qs(ruta_completa.split("?", 1)[1], keep_blank_values=True)
        for clave in ("eventos", "refrescar_eventos"):
            if any(v.lower() in ("1", "true", "si", "sí") for v in qs.get(clave, [])):
                return True
    if crudo:
        try:
            obj = json.loads(crudo.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return False
        if isinstance(obj, dict):
            return bool(obj.get("refrescar_eventos") or obj.get("eventos"))
    return False


class Corredor:
    """Una corrida de Kern a la vez, en un proceso aparte."""

    def __init__(self, comando: list[str] | None = None, carpeta: Path | None = None):
        self.carpeta = carpeta or AQUI / ".vivo"
        self.salida = self.carpeta / "corrida.json"
        self.comando = comando or [python_kern(), str(AQUI / "congelar_corrida.py")]
        self._candado = threading.Lock()
        self._proceso: subprocess.Popen | None = None
        self.corriendo = False
        self.desde: str | None = None
        self.error: str | None = None
        self.segundos: float | None = None

    def actual(self) -> Path:
        """La corrida que se muestra: la última que corrió acá o, si no hay, la congelada del repo."""
        return self.salida if self.salida.exists() else armar.CORRIDA

    def fuente(self) -> str:
        return "vivo" if self.salida.exists() else "congelada"

    def procedencia(self) -> dict | None:
        try:
            return json.loads(self.actual().read_text(encoding="utf-8")).get("procedencia")
        except (OSError, ValueError, KeyError):
            return None

    def ultima(self) -> str | None:
        try:
            return json.loads(self.actual().read_text(encoding="utf-8"))["procedencia"]["congelada_utc"]
        except (OSError, ValueError, KeyError):
            return None

    def estado(self) -> dict:
        with self._candado:
            corriendo, desde, error, segundos = self.corriendo, self.desde, self.error, self.segundos
        return {"servidor": True, "corriendo": corriendo, "desde": desde, "error": error, "segundos": segundos,
                "ultima": self.ultima(), "fuente": self.fuente(), "procedencia": self.procedencia()}

    def correr(self, al_terminar=None) -> bool:
        """Arranca una corrida en segundo plano. Devuelve False si ya había una andando."""
        with self._candado:
            if self.corriendo:
                return False
            self.corriendo, self.desde, self.error = True, ahora(), None
        threading.Thread(target=self._correr, args=(al_terminar,), daemon=True).start()
        return True

    def _correr(self, al_terminar=None) -> None:
        self.carpeta.mkdir(parents=True, exist_ok=True)
        # Un archivo por corrida: si una quedó suelta tras un cierre abrupto, nunca pisa a la siguiente.
        nueva = self.carpeta / f"corrida.nueva-{os.getpid()}-{time.time_ns()}.json"
        t0 = time.time()

        def registrar(proc: subprocess.Popen) -> None:
            with self._candado:
                self._proceso = proc

        error = _ejecutar_salida_json(self.comando, nueva, self.salida, registrar_proc=registrar, etiqueta="la corrida")
        if error is None and al_terminar is not None:
            try:
                al_terminar()
            except Exception:
                pass
        with self._candado:
            self._proceso = None
            self.corriendo, self.error, self.segundos = False, error, round(time.time() - t0, 1)

    def detener(self) -> None:
        """Corta la corrida en curso al cerrar el servidor, para no dejar un proceso suelto."""
        with self._candado:
            proc = self._proceso
        _terminar_proceso(proc)

    def limpiar(self) -> None:
        """Borra lo que dejó a medias una corrida cortada por un cierre abrupto del servidor."""
        for resto in self.carpeta.glob("corrida.nueva*.json"):
            resto.unlink(missing_ok=True)


class RecolectorEventos:
    """Recolecta y valida los flujos ``event-envelope/1`` en ``.vivo/eventos.json`` sin pisar la salida buena."""

    def __init__(self, comando: list[str] | None = None, carpeta: Path | None = None):
        self.carpeta = carpeta or AQUI / ".vivo"
        self.salida = self.carpeta / "eventos.json"
        self.comando = comando or [python_kern(), str(AQUI / "recolectar_eventos.py")]
        self._candado = threading.Lock()
        self._ejecucion = threading.Lock()
        self._proceso: subprocess.Popen | None = None
        self.recolectando = False
        self.error: str | None = None
        self.segundos: float | None = None
        self.ultima: str | None = None

    def actual(self) -> Path:
        """Los eventos que se muestran: los recolectados acá o, si no hay, los congelados del repo."""
        return self.salida if self.salida.exists() else getattr(armar, "EVENTOS", AQUI / "eventos.json")

    def fuente(self) -> str:
        return "vivo" if self.salida.exists() else "congelada"

    def resumen(self) -> dict | None:
        try:
            datos = json.loads(self.actual().read_text(encoding="utf-8"))
            flujos = datos.get("flujos", [])
            return {
                "contrato": datos.get("contrato"),
                "flujos": len(flujos),
                "sobres": len(datos.get("sobres", [])),
                "productores": [f.get("productor") for f in flujos],
            }
        except (OSError, ValueError, TypeError):
            return None

    def estado(self) -> dict:
        with self._candado:
            recolectando, error, segundos, ultima = (
                self.recolectando,
                self.error,
                self.segundos,
                self.ultima,
            )
        return {
            "fuente": self.fuente(),
            "recolectando": recolectando,
            "error": error,
            "segundos": segundos,
            "ultima": ultima,
            "resumen": self.resumen(),
        }

    def recolectar(self) -> tuple[bool, bool]:
        """Ejecuta una recolección a la vez; si falla, deja intacto ``.vivo/eventos.json``."""
        if not self._ejecucion.acquire(blocking=False):
            return False, False
        with self._candado:
            self.recolectando, self.error = True, None
        self.carpeta.mkdir(parents=True, exist_ok=True)
        nueva = self.carpeta / f"eventos.nueva-{os.getpid()}-{time.time_ns()}.json"
        t0 = time.time()

        def registrar(proc: subprocess.Popen) -> None:
            with self._candado:
                self._proceso = proc

        try:
            error = _ejecutar_salida_json(
                self.comando,
                nueva,
                self.salida,
                registrar_proc=registrar,
                validar=_validar_eventos_json,
                etiqueta="la recolección",
            )
        finally:
            with self._candado:
                self._proceso = None
                self.recolectando = False
                self.error = error
                self.segundos = round(time.time() - t0, 1)
                if error is None:
                    self.ultima = ahora()
            self._ejecucion.release()
        return True, error is None

    def detener(self) -> None:
        """Corta una recolección en curso al cerrar el servidor."""
        with self._candado:
            proc = self._proceso
        _terminar_proceso(proc)

    def limpiar(self) -> None:
        """Borra archivos parciales de recolecciones cortadas abruptamente."""
        for resto in self.carpeta.glob("eventos.nueva*.json"):
            resto.unlink(missing_ok=True)


def manejador_para(
    corredor: Corredor,
    cerebro=None,
    recolector: RecolectorEventos | None = None,
    refrescar_eventos: bool = False,
) -> type[BaseHTTPRequestHandler]:
    recolector_actual = recolector or RecolectorEventos(carpeta=corredor.carpeta)

    def estado() -> dict:
        sin = {"disponible": False, "motivo": "el servidor arrancó sin cerebro", "modelo": None, "tope_alcanzado": False}
        return {
            **corredor.estado(),
            "cerebro": cerebro.estado() if cerebro else sin,
            "eventos": recolector_actual.estado(),
        }

    class Manejador(BaseHTTPRequestHandler):
        server_version = "narvi-plataforma"
        sys_version = ""

        def log_message(self, formato, *args):  # sin ruido en la consola
            return

        def _de_este_equipo(self) -> bool:
            puerto = self.server.server_address[1]
            permitidos = {f"{HOST}:{puerto}", f"localhost:{puerto}"}
            bind_host = self.server.server_address[0]
            if bind_host not in ("", "127.0.0.1"):
                permitidos.add(f"{bind_host}:{puerto}")
            return self.headers.get("Host", "") in permitidos

        def _enviar(self, codigo: int, cuerpo: bytes, tipo: str) -> None:
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(cuerpo)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(cuerpo)

        def _json(self, codigo: int, datos: dict) -> None:
            self._enviar(codigo, json.dumps(datos, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802 (nombre que pide http.server)
            if not self._de_este_equipo():
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "este servidor solo atiende a este equipo"})
            ruta = self.path.split("?", 1)[0]
            if ruta in ("/", "/index.html"):
                try:
                    # Se relee armar.py en cada carga: si cambia su lista de fuentes con el servidor andando
                    # (pasó el 2026-11-22 al cambiar el orbe por la esfera), la página no se cae.
                    html = importlib.reload(armar).armar(
                        corrida=corredor.actual(),
                        eventos=recolector_actual.actual(),
                        vivo=estado(),
                    )
                except Exception as exc:  # la página no se pudo armar: se dice por qué en vez de cortar
                    texto = f"No se pudo armar la página: {type(exc).__name__}: {exc}"
                    return self._enviar(HTTPStatus.INTERNAL_SERVER_ERROR, texto.encode("utf-8"), "text/plain; charset=utf-8")
                return self._enviar(HTTPStatus.OK, html.encode("utf-8"), "text/html; charset=utf-8")
            if ruta == "/api/estado":
                return self._json(HTTPStatus.OK, estado())
            if ruta == "/api/intake/estado":
                return self._json(HTTPStatus.OK, puente_intake.estado())
            return self._json(HTTPStatus.NOT_FOUND, {"error": "no existe"})

        def _cuerpo(self) -> bytes | None:
            """El cuerpo del pedido, leído antes de contestar (si no, el cliente ve la conexión cortada en vez
            de la respuesta). ``None`` si es demasiado largo: ese no se lee."""
            try:
                largo = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            if largo < 0 or largo > TOPE_CUERPO * 4:
                return None
            return self.rfile.read(largo) if largo else b""

        def do_POST(self) -> None:  # noqa: N802
            cuerpo = self._cuerpo()
            if not self._de_este_equipo():
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "este servidor solo atiende a este equipo"})
            ruta = self.path.split("?", 1)[0]
            if ruta == "/api/correr":
                if self.headers.get(CABECERA) != VALOR:
                    return self._json(HTTPStatus.FORBIDDEN, {"error": "falta la cabecera de la plataforma"})
                pedir_eventos = refrescar_eventos or _quiere_refrescar_eventos(self.path, cuerpo)
                arranco = corredor.correr(al_terminar=recolector_actual.recolectar if pedir_eventos else None)
                return self._json(HTTPStatus.ACCEPTED if arranco else HTTPStatus.CONFLICT, estado())
            if ruta == "/api/eventos":
                if self.headers.get(CABECERA) != VALOR_EVENTOS:
                    return self._json(HTTPStatus.FORBIDDEN, {"error": "falta la cabecera de la plataforma"})
                inicio, ok = recolector_actual.recolectar()
                if not inicio:
                    return self._json(HTTPStatus.CONFLICT, estado())
                if ok:
                    return self._json(HTTPStatus.OK, estado())
                return self._json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {**estado(), "error": recolector_actual.error},
                )
            if ruta == "/api/preguntar":
                return self._preguntar(cuerpo)
            return self._json(HTTPStatus.NOT_FOUND, {"error": "no existe"})

        def _preguntar(self, crudo: bytes | None) -> None:
            if self.headers.get(CABECERA) != VALOR_PREGUNTA:
                return self._json(HTTPStatus.FORBIDDEN, {"error": "falta la cabecera de la plataforma"})
            if crudo is None or len(crudo) > TOPE_CUERPO:
                return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "la pregunta es demasiado larga"})
            if not crudo:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "la pregunta no vino"})
            try:
                cuerpo = json.loads(crudo.decode("utf-8"))
                pregunta = str(cuerpo["pregunta"]).strip()
                previo = [x for x in (cuerpo.get("previo") or []) if isinstance(x, dict)]
            except (ValueError, KeyError, TypeError, UnicodeDecodeError):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "la pregunta no se pudo leer"})
            if not pregunta:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "la pregunta vino vacía"})
            est = estado()["cerebro"]
            if not est["disponible"]:
                return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"fuente": "error", "error": est["motivo"]})
            return self._json(HTTPStatus.OK, cerebro.preguntar(pregunta, previo, corredor.actual()))

    return Manejador


def crear(
    corredor: Corredor,
    puerto: int = PUERTO,
    cerebro=None,
    recolector: RecolectorEventos | None = None,
    refrescar_eventos: bool = False,
    host: str = HOST,
) -> ThreadingHTTPServer:
    """El servidor, sin arrancar. Con ``puerto=0`` toma uno libre (lo usan las pruebas)."""
    return ThreadingHTTPServer(
        (host, puerto),
        manejador_para(corredor, cerebro, recolector=recolector, refrescar_eventos=refrescar_eventos),
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--host", default=HOST)
    ap.add_argument("--puerto", type=int, default=PUERTO)
    ap.add_argument("--no-abrir", "--sin-navegador", dest="no_abrir", action="store_true", help="no abrir el navegador")
    ap.add_argument("--refrescar-eventos", action="store_true", help="recolecta eventos al terminar cada corrida")
    a = ap.parse_args(argv)
    corredor = Corredor()
    corredor.limpiar()
    recolector = RecolectorEventos(carpeta=corredor.carpeta)
    recolector.limpiar()
    cerebro = cerebro_mod.Cerebro()
    servidor = crear(
        corredor,
        a.puerto,
        cerebro,
        recolector=recolector,
        refrescar_eventos=a.refrescar_eventos,
        host=a.host,
    )
    mostrar_host = "127.0.0.1" if a.host in ("0.0.0.0", "") else a.host
    url = f"http://{mostrar_host}:{servidor.server_address[1]}/"
    print(f"Narvi · Plataforma: {url}  (Ctrl+C para cerrar)")
    print(f"Se muestra la corrida {corredor.fuente()} ({corredor.actual().name}); la página pide una nueva sola si es vieja.")
    est = cerebro.estado()
    print(f"Gobernanza con Claude: {'sí, ' + est['modelo'] if est['disponible'] else 'no (' + est['motivo'] + ')'}.")
    if not a.no_abrir:
        threading.Timer(1.0, webbrowser.open, [url]).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        corredor.detener()
        recolector.detener()
        servidor.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
