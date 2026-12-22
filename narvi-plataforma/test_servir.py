"""El servidor de la plataforma, con un congelador de mentira (sin Kern): atiende solo a este
equipo, corre de a una, deja la corrida aparte, dice cuando falla y no sirve archivos del repo."""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

import servir

FALSO = r'''
import json, pathlib, sys, time
args = sys.argv[1:]
salida = pathlib.Path(args[args.index("--salida") + 1])
if "{modo}" == "falla":
    print("No encuentro Kern en /no/existe/kern", file=sys.stderr)
    sys.exit(2)
time.sleep({espera})
c = json.loads(pathlib.Path(r"{repo}").read_text(encoding="utf-8"))
c["procedencia"]["congelada_utc"] = "2030-01-01T00:00:00+00:00"
salida.write_text(json.dumps(c), encoding="utf-8")
'''


FALSO_EVENTOS = r'''
import json, pathlib, sys, time
args = sys.argv[1:]
salida = pathlib.Path(args[args.index("--salida") + 1])
modo = (pathlib.Path(__file__).with_name("modo_eventos.txt")).read_text(encoding="utf-8").strip()
if modo == "falla":
    print("Un flujo no verifica: cadena rota en mesa", file=sys.stderr)
    sys.exit(1)
if modo == "roto_json":
    salida.write_text("no-es-json", encoding="utf-8")
    sys.exit(0)
time.sleep({espera})
e = json.loads(pathlib.Path(r"{repo_eventos}").read_text(encoding="utf-8"))
e["sobres"][0]["resumen"] = "Evento recolectado en vivo para prueba."
salida.write_text(json.dumps(e, ensure_ascii=False), encoding="utf-8")
'''


class CerebroFalso:
    """Lo que el servidor le pide al cerebro, sin Claude: para probar la ruta y los candados."""

    def __init__(self, disponible: bool = True):
        self.disponible, self.preguntas = disponible, []

    def estado(self) -> dict:
        return {"disponible": self.disponible, "motivo": None if self.disponible else "falta la llave",
                "modelo": "Claude Opus 5.5", "tope_alcanzado": False}

    def preguntar(self, pregunta, previo, corrida):
        self.preguntas.append((pregunta, previo, corrida))
        return {"fuente": "claude", "dentro_de_limites": True, "respuesta": "Respuesta de prueba.", "accion": None}


def _crear_levantador(tmp_path, abiertos):
    def _arrancar(*, modo: str = "bien", espera: float = 0.0, cerebro=None,
                  modo_eventos: str = "bien", espera_eventos: float = 0.0, refrescar_eventos: bool = False):
        guion = tmp_path / "congelador_falso.py"
        guion.write_text(FALSO.format(modo=modo, espera=espera, repo=servir.armar.CORRIDA), encoding="utf-8")
        guion_ev = tmp_path / "recolector_falso.py"
        guion_ev.write_text(
            FALSO_EVENTOS.format(espera=espera_eventos, repo_eventos=servir.armar.EVENTOS),
            encoding="utf-8",
        )
        modo_ev_file = tmp_path / "modo_eventos.txt"
        modo_ev_file.write_text(modo_eventos, encoding="utf-8")
        carpeta = tmp_path / ".vivo"
        corredor = servir.Corredor(comando=[sys.executable, str(guion)], carpeta=carpeta)
        recolector = servir.RecolectorEventos(comando=[sys.executable, str(guion_ev)], carpeta=carpeta)
        s = servir.crear(corredor, 0, cerebro, recolector=recolector, refrescar_eventos=refrescar_eventos)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        abiertos.append(s)
        return s, corredor, recolector, modo_ev_file

    return _arrancar


@pytest.fixture
def levantar(tmp_path):
    abiertos = []
    arrancar = _crear_levantador(tmp_path, abiertos)

    def _levantar(modo: str = "bien", espera: float = 0.0, cerebro=None):
        s, corredor, _, _ = arrancar(modo=modo, espera=espera, cerebro=cerebro)
        return s, corredor

    yield _levantar
    for s in abiertos:
        s.shutdown()
        s.server_close()


@pytest.fixture
def levantar_eventos(tmp_path):
    abiertos = []
    arrancar = _crear_levantador(tmp_path, abiertos)
    yield arrancar
    for s in abiertos:
        s.shutdown()
        s.server_close()


def pedir(s, metodo: str, ruta: str, host: str | None = None, cabeceras: dict | None = None,
          cuerpo: bytes | None = None) -> tuple[int, str]:
    puerto = s.server_address[1]
    datos = cuerpo if cuerpo is not None else (b"" if metodo == "POST" else None)
    req = urllib.request.Request(f"http://127.0.0.1:{puerto}{ruta}", method=metodo, data=datos)
    req.add_header("Host", host or f"127.0.0.1:{puerto}")
    for k, v in (cabeceras or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")


def esperar_fin(corredor, tope: float = 15.0) -> None:
    t0 = time.time()
    while corredor.estado()["corriendo"]:
        assert time.time() - t0 < tope, "la corrida de mentira no terminó"
        time.sleep(0.05)


CORRER = {"X-Narvi": "correr"}


def test_la_pagina_servida_sabe_que_esta_en_vivo(levantar):
    s, _ = levantar()

    codigo, html = pedir(s, "GET", "/")

    assert codigo == 200
    assert '"vivo":{' in html and '"servidor":true' in html


def test_solo_atiende_a_este_equipo(levantar):
    s, _ = levantar()

    assert pedir(s, "GET", "/", host="otro.sitio:8775")[0] == 400
    assert pedir(s, "POST", "/api/correr", host="otro.sitio:8775", cabeceras=CORRER)[0] == 400


def test_correr_pide_la_cabecera_de_la_plataforma(levantar):
    s, corredor = levantar()

    assert pedir(s, "POST", "/api/correr")[0] == 403
    assert corredor.estado()["corriendo"] is False


def test_corre_y_deja_la_corrida_aparte_sin_tocar_la_del_repo(levantar):
    s, corredor = levantar()
    repo_antes = servir.armar.CORRIDA.read_bytes()

    assert pedir(s, "POST", "/api/correr", cabeceras=CORRER)[0] == 202
    esperar_fin(corredor)
    estado = corredor.estado()

    assert estado["error"] is None and estado["fuente"] == "vivo"
    assert estado["ultima"] == "2030-01-01T00:00:00+00:00"
    assert corredor.salida.exists() and not list(corredor.carpeta.glob("corrida.nueva*.json"))
    assert servir.armar.CORRIDA.read_bytes() == repo_antes
    assert "2030-01-01T00:00:00+00:00" in pedir(s, "GET", "/")[1]


def test_una_corrida_a_la_vez(levantar):
    s, corredor = levantar(espera=1.0)

    assert pedir(s, "POST", "/api/correr", cabeceras=CORRER)[0] == 202
    assert pedir(s, "POST", "/api/correr", cabeceras=CORRER)[0] == 409
    esperar_fin(corredor)


def test_si_falla_lo_dice_y_sigue_la_corrida_anterior(levantar):
    s, corredor = levantar(modo="falla")

    pedir(s, "POST", "/api/correr", cabeceras=CORRER)
    esperar_fin(corredor)
    estado = corredor.estado()

    assert "No encuentro Kern" in estado["error"]
    assert estado["fuente"] == "congelada" and not corredor.salida.exists()


def test_al_cerrar_corta_la_corrida_en_curso_y_limpia_restos(levantar):
    s, corredor = levantar(espera=30.0)

    pedir(s, "POST", "/api/correr", cabeceras=CORRER)
    time.sleep(0.5)
    corredor.detener()
    esperar_fin(corredor, tope=15.0)

    assert corredor.estado()["error"] and not corredor.salida.exists()
    resto = corredor.carpeta / "corrida.nueva-1-1.json"
    resto.write_text("{}", encoding="utf-8")
    corredor.limpiar()
    assert not resto.exists()


def test_si_la_pagina_no_se_arma_lo_dice(levantar, monkeypatch):
    s, _ = levantar()

    class SinFuentes:  # no es un módulo: releerlo falla, como cuando falta una fuente
        CORRIDA = servir.armar.CORRIDA

    monkeypatch.setattr(servir, "armar", SinFuentes)
    codigo, texto = pedir(s, "GET", "/")

    assert codigo == 500 and texto.startswith("No se pudo armar la página")


PREGUNTAR = {"X-Narvi": "preguntar", "Content-Type": "application/json"}


def test_preguntar_pide_su_cabecera_y_que_sea_de_este_equipo(levantar):
    s, _ = levantar(cerebro=CerebroFalso())
    cuerpo = json.dumps({"pregunta": "hola"}).encode()

    assert pedir(s, "POST", "/api/preguntar", cuerpo=cuerpo)[0] == 403
    assert pedir(s, "POST", "/api/preguntar", cabeceras={"X-Narvi": "correr"}, cuerpo=cuerpo)[0] == 403
    assert pedir(s, "POST", "/api/preguntar", host="otro.sitio:8775", cabeceras=PREGUNTAR, cuerpo=cuerpo)[0] == 400


def test_preguntar_rechaza_lo_roto_y_lo_demasiado_largo(levantar):
    s, cerebro = levantar(cerebro=CerebroFalso())

    assert pedir(s, "POST", "/api/preguntar", cabeceras=PREGUNTAR, cuerpo=b"no es json")[0] == 400
    assert pedir(s, "POST", "/api/preguntar", cabeceras=PREGUNTAR, cuerpo=json.dumps({"pregunta": " "}).encode())[0] == 400
    grande = json.dumps({"pregunta": "x" * (servir.TOPE_CUERPO + 10)}).encode()
    assert pedir(s, "POST", "/api/preguntar", cabeceras=PREGUNTAR, cuerpo=grande)[0] == 413


def test_sin_cerebro_dice_por_que_y_no_llama_a_nadie(levantar):
    falso = CerebroFalso(disponible=False)
    s, _ = levantar(cerebro=falso)

    codigo, texto = pedir(s, "POST", "/api/preguntar", cabeceras=PREGUNTAR, cuerpo=json.dumps({"pregunta": "hola"}).encode())

    assert codigo == 503 and "falta la llave" in texto and falso.preguntas == []


def test_con_cerebro_devuelve_su_respuesta_con_la_corrida_que_se_ve(levantar):
    falso = CerebroFalso()
    s, corredor = levantar(cerebro=falso)
    cuerpo = json.dumps({"pregunta": "¿qué pasa con SKU-1003?", "previo": [{"quien": "persona", "texto": "hola"}, "basura"]})

    codigo, texto = pedir(s, "POST", "/api/preguntar", cabeceras=PREGUNTAR, cuerpo=cuerpo.encode())

    assert codigo == 200 and json.loads(texto)["respuesta"] == "Respuesta de prueba."
    pregunta, previo, corrida = falso.preguntas[0]
    assert pregunta == "¿qué pasa con SKU-1003?" and previo == [{"quien": "persona", "texto": "hola"}]
    assert corrida == corredor.actual()


def test_la_llave_no_llega_ni_a_la_pagina_ni_al_estado(levantar, tmp_path):
    llave = "sk-ant-de-mentira-del-servidor"
    real = servir.cerebro_mod.Cerebro(llave=llave, carpeta=tmp_path / "gasto", entorno={}, registro=False, archivo=None)
    s, _ = levantar(cerebro=real)

    for ruta in ("/", "/api/estado"):
        codigo, texto = pedir(s, "GET", ruta)
        assert codigo == 200 and llave not in texto, ruta
    assert '"cerebro":' in pedir(s, "GET", "/api/estado")[1]


def test_kern_corre_con_el_python_activo_y_acepta_override_env(monkeypatch):
    monkeypatch.delenv("NARVI_PYTHON_KERN", raising=False)
    assert servir.python_kern() == sys.executable
    assert servir.Corredor().comando[0] == sys.executable

    fake_py = "/opt/eval/bin/python"
    monkeypatch.setenv("NARVI_PYTHON_KERN", fake_py)
    assert servir.python_kern() == fake_py
    assert servir.Corredor().comando[0] == fake_py


def test_no_sirve_archivos_del_repo(levantar):
    s, _ = levantar()

    for ruta in ("/corrida.json", "/servir.py", "/fuentes/datos.js", "/../README.md", "/.env"):
        assert pedir(s, "GET", ruta)[0] == 404, ruta

    cod, cuerpo = pedir(s, "GET", "/api/estado")
    assert cod == 200
    assert json.loads(cuerpo)["procedencia"]["m5"] is None


EVENTOS_HDR = {"X-Narvi": "eventos"}


def test_eventos_pide_su_cabecera_y_host_de_este_equipo(levantar_eventos):
    s, _, recolector, _ = levantar_eventos()

    assert pedir(s, "POST", "/api/eventos")[0] == 403
    assert pedir(s, "POST", "/api/eventos", cabeceras={"X-Narvi": "correr"})[0] == 403
    assert pedir(s, "POST", "/api/eventos", host="otro.sitio:8775", cabeceras=EVENTOS_HDR)[0] == 400
    assert not recolector.salida.exists()


def test_eventos_guarda_en_vivo_y_sirve_con_fallback_al_congelado(levantar_eventos):
    s, _, recolector, _ = levantar_eventos()
    repo_antes = servir.armar.EVENTOS.read_bytes()

    codigo_est, texto_est = pedir(s, "GET", "/api/estado")
    assert codigo_est == 200
    assert json.loads(texto_est)["eventos"]["fuente"] == "congelada"
    assert "Evento recolectado en vivo para prueba." not in pedir(s, "GET", "/")[1]

    codigo, cuerpo = pedir(s, "POST", "/api/eventos", cabeceras=EVENTOS_HDR)
    datos = json.loads(cuerpo)

    assert codigo == 200
    assert datos["eventos"]["fuente"] == "vivo" and datos["eventos"]["error"] is None
    assert recolector.salida.exists() and not list(recolector.carpeta.glob("eventos.nueva*.json"))
    assert servir.armar.EVENTOS.read_bytes() == repo_antes
    assert "Evento recolectado en vivo para prueba." in pedir(s, "GET", "/")[1]


def test_eventos_falla_cerrado_sin_pisar_la_salida_buena(levantar_eventos):
    s, _, recolector, modo_ev = levantar_eventos()
    assert pedir(s, "POST", "/api/eventos", cabeceras=EVENTOS_HDR)[0] == 200
    buena_antes = recolector.salida.read_bytes()

    for modo in ("falla", "roto_json"):
        modo_ev.write_text(modo, encoding="utf-8")
        codigo, cuerpo = pedir(s, "POST", "/api/eventos", cabeceras=EVENTOS_HDR)
        datos = json.loads(cuerpo)
        assert codigo == 500
        assert datos["error"] and datos["eventos"]["error"]
        assert recolector.salida.read_bytes() == buena_antes
        assert "Evento recolectado en vivo para prueba." in pedir(s, "GET", "/")[1]


def test_eventos_una_recoleccion_a_la_vez(levantar_eventos):
    s, _, _, _ = levantar_eventos(espera_eventos=0.8)
    resultados: list[tuple[int, str]] = []
    hilo = threading.Thread(target=lambda: resultados.append(pedir(s, "POST", "/api/eventos", cabeceras=EVENTOS_HDR)))
    hilo.start()
    time.sleep(0.15)
    assert pedir(s, "POST", "/api/eventos", cabeceras=EVENTOS_HDR)[0] == 409
    hilo.join(timeout=10)
    assert resultados and resultados[0][0] == 200


def test_correr_con_refresco_opcional_de_eventos(levantar_eventos):
    s, corredor, recolector, modo_ev = levantar_eventos()
    cuerpo = json.dumps({"refrescar_eventos": True}).encode()

    assert pedir(s, "POST", "/api/correr", cabeceras=CORRER, cuerpo=cuerpo)[0] == 202
    esperar_fin(corredor)
    estado = json.loads(pedir(s, "GET", "/api/estado")[1])
    assert estado["error"] is None and estado["fuente"] == "vivo"
    assert estado["eventos"]["fuente"] == "vivo" and estado["eventos"]["error"] is None
    buena_antes = recolector.salida.read_bytes()

    modo_ev.write_text("falla", encoding="utf-8")
    assert pedir(s, "POST", "/api/correr?eventos=1", cabeceras=CORRER)[0] == 202
    esperar_fin(corredor)
    estado_2 = json.loads(pedir(s, "GET", "/api/estado")[1])
    assert estado_2["error"] is None
    assert "cadena rota" in estado_2["eventos"]["error"]
    assert recolector.salida.read_bytes() == buena_antes


def test_recolector_limpia_restos_de_eventos(levantar_eventos):
    _, _, recolector, _ = levantar_eventos()
    recolector.carpeta.mkdir(parents=True, exist_ok=True)
    resto = recolector.carpeta / "eventos.nueva-1-1.json"
    resto.write_text("{}", encoding="utf-8")
    recolector.limpiar()
    assert not resto.exists()
