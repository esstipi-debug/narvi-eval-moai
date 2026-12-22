# Flujos de eventos de los módulos

Cada módulo publica sus eventos en el sobre común (contrato `event-envelope/1`, en Mellon: `contracts/event-envelope/`). La Plataforma los genera/recolecta en carpetas temporales aisladas con `recolectar_eventos.py` y los verifica fail-closed contra el verificador de referencia del contrato antes de dejar el resultado en `../eventos.json`. Si algún flujo no verifica, no se escribe nada.

| Archivo | Módulo y flujo | Cómo se genera |
|---|---|---|
| `kern.jsonl` | `kern/operacion`, 10 sobres | `scm_agent/publicar_eventos.py` en subproceso aislado sobre carpeta temporal |
| `costura.jsonl` | `costura-de-compras/muelle-dc-01`, 10 sobres | `erp_control_seam/publicar_eventos.py` vía `tools/muestra_eventos.py` en `erp-control-seam` |
| `mesa.jsonl` | `mesa-de-negociacion/negociacion`, 2 sobres | `mesa_negociacion/eventos.py` en `erp-control-seam` |
| `mellon.jsonl` | `mellon/ithildin-bpi2019-demo`, 3 sobres | `src/fdekit/ithildin/envelope_bridge.py` vía `python -m fdekit.ithildin` en `mellon` |

Ningún sobre lleva el nombre ni la credencial de una persona. `eventos.json` guarda de cada sobre el rol de quien actuó, nunca su sello.

Para rehacer el resultado desde los cuatro productores:

```
python recolectar_eventos.py --carpeta-flujos eventos --salida eventos.json
python -m pytest test_eventos.py -q
```
