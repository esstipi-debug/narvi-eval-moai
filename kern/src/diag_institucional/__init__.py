"""Diagnostico institucional desde registros Nivel 0 (concepto ``DIAG_INSTITUTIONAL``).

Dos capas del problema que el pre-registro del 2026-10-30 pregunta si se detectan SOLO con
registros historicos, sin entrar a planta:

- capa 1, presion de bypass ``B = lambda*pe/(h*n)``: ``presion_bypass.estimar_b``;
- capa 3, firma de Campbell (ajustes amontonados en el cierre): ``firma_campbell``, y su
  variante para ajustes agrupados por dia (enmienda del 2026-10-30):
  ``firma_campbell_dispersion``.

Y la senal S4 del pre-registro de la prueba del flanco (2026-11-14), cuanto le habria costado
a un agente comprar sobre un registro que no coincide con el piso:
``monto_en_juego.medir_monto_en_juego``.

No es una capacidad del agente: nada de aca se registra en ``scm_agent/tools.py``. La vara
contra la que se mide vive en ``src/simworld/institucional.py``.
"""

from src.diag_institucional.firma_campbell import (
    FirmaCampbell,
    contrastar_campbell,
    p_valor_permutacion,
)
from src.diag_institucional.firma_campbell_dispersion import (
    FirmaCampbellDispersion,
    contrastar_campbell_dispersion,
)
from src.diag_institucional.monto_en_juego import MontoEnJuego, medir_monto_en_juego
from src.diag_institucional.presion_bypass import (
    EstimacionB,
    clasificar_regimen,
    estimar_b,
    regimen_de_b,
)
from src.diag_institucional.registros import Calendario, calendario_habil
from src.diag_institucional.sting_vigilancia import (
    FORBIDDEN_PERSON_KEYS,
    IRB12_DIMENSIONS,
    MAX_CANARY_RATE_BPS,
    CanaryBucket,
    CanaryObservation,
    CanaryReport,
    CanaryTransaction,
    IRB12Result,
    TransitionCaptureBucket,
    TransitionCaptureReport,
    TransitionCaptureRow,
    evaluate_canaries,
    evaluate_irb12,
    evaluate_transition_capture,
    generate_canaries,
    sting_to_event_envelopes,
)

__all__ = [
    "Calendario",
    "CanaryBucket",
    "CanaryObservation",
    "CanaryReport",
    "CanaryTransaction",
    "EstimacionB",
    "FORBIDDEN_PERSON_KEYS",
    "FirmaCampbell",
    "FirmaCampbellDispersion",
    "IRB12_DIMENSIONS",
    "IRB12Result",
    "MAX_CANARY_RATE_BPS",
    "MontoEnJuego",
    "TransitionCaptureBucket",
    "TransitionCaptureReport",
    "TransitionCaptureRow",
    "calendario_habil",
    "clasificar_regimen",
    "contrastar_campbell",
    "contrastar_campbell_dispersion",
    "estimar_b",
    "evaluate_canaries",
    "evaluate_irb12",
    "evaluate_transition_capture",
    "generate_canaries",
    "medir_monto_en_juego",
    "p_valor_permutacion",
    "regimen_de_b",
    "sting_to_event_envelopes",
]
