"""Contratos canónicos del Tronco Operativo de Narvi (Fase 1, estrictamente aditivo).

Define las 7 Leyes de Conservación obligatorias, los veredictos tipados con
degradación honesta (`NOT_EVALUABLE` jamás colapsa a `0.0`), las intenciones de
perturbación y el dossier acoplado (`CoupledDecisionDossier`).

Puro, determinista, 0 LLM, aritmética exacta en micro-unidades enteras (`*_e6`)
y `Decimal(prec=100)`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation
from typing import Literal, Protocol, runtime_checkable

from nosilo_core.guided import ExecutionOption, GuidedOutcome, verify_guided
from nosilo_core.state_machine import StateMachineSpec, StateSnapshot
from nosilo_core.writeback import Approval, Changeset

#: Precisión fija para aritmética decimal exacta del Tronco Canónico.
DECIMAL_PREC: int = 100
#: Escala entera para micro-unidades monetarias/físicas (`$1.00 == 1_000_000`).
MICRO_SCALE: int = 1_000_000
_MICRO_DECIMAL = Decimal(MICRO_SCALE)

LawId = Literal[
    "L1_MASA_FISICA",
    "L2_TIEMPO_COBERTURA",
    "L3_ESPACIO_M3",
    "L4_ABSORCION_ENTROPIA",
    "L5_COLAS_BYPASS",
    "L6_CAJA_SEMANAL",
    "L7_INCENTIVOS_AUTORIDAD",
]

ALL_LAWS: tuple[LawId, ...] = (
    "L1_MASA_FISICA",
    "L2_TIEMPO_COBERTURA",
    "L3_ESPACIO_M3",
    "L4_ABSORCION_ENTROPIA",
    "L5_COLAS_BYPASS",
    "L6_CAJA_SEMANAL",
    "L7_INCENTIVOS_AUTORIDAD",
)

LawStatus = Literal["PASSED", "VIOLATIONS", "NOT_EVALUABLE"]
EvidenceChip = Literal["medido", "declarado", "no_medido"]
IntentKind = Literal[
    "negotiation",
    "replenishment",
    "promo_markdown",
    "lead_time_shock",
    "cash_cut",
    "freight_consolidation",
]

VALID_LAW_STATUSES: tuple[LawStatus, ...] = ("PASSED", "VIOLATIONS", "NOT_EVALUABLE")
VALID_EVIDENCE_CHIPS: tuple[EvidenceChip, ...] = ("medido", "declarado", "no_medido")
VALID_INTENT_KINDS: tuple[IntentKind, ...] = (
    "negotiation",
    "replenishment",
    "promo_markdown",
    "lead_time_shock",
    "cash_cut",
    "freight_consolidation",
)


def decimal_ctx() -> Context:
    """Devuelve un contexto Decimal aislado con `prec=100` y redondeo bancario."""
    return Context(prec=DECIMAL_PREC, rounding=ROUND_HALF_EVEN)


def to_decimal(value: Decimal | int | str | float) -> Decimal:
    """Convierte un escalar numérico finito a `Decimal` bajo `prec=100`.

    Rechaza `bool`, `None`, `NaN` e infinitos para evitar corrupción silenciosa.
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f"valor no numérico para Decimal: {value!r}")
    ctx = decimal_ctx()
    try:
        if isinstance(value, Decimal):
            out = ctx.create_decimal(value)
        elif isinstance(value, int):
            out = ctx.create_decimal(value)
        elif isinstance(value, str):
            out = ctx.create_decimal(value.strip())
        elif isinstance(value, float):
            out = ctx.create_decimal(str(value))
        else:
            raise ValueError(f"tipo no soportado para Decimal: {type(value).__name__}")
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"valor Decimal inválido: {value!r}") from exc
    if not out.is_finite():
        raise ValueError(f"valor Decimal no finito: {value!r}")
    return out


def decimal_to_e6(value: Decimal | int | str | float) -> int:
    """Convierte un valor monetario/físico a micro-unidades enteras exactas (`* 10^6`)."""
    ctx = decimal_ctx()
    dec = to_decimal(value)
    scaled = ctx.multiply(dec, _MICRO_DECIMAL)
    return int(scaled.to_integral_value(rounding=ROUND_HALF_EVEN))


def e6_to_decimal(value_e6: int) -> Decimal:
    """Convierte micro-unidades enteras exactas (`*_e6`) a `Decimal(prec=100)`."""
    if type(value_e6) is not int:
        raise TypeError(f"value_e6 debe ser int exacto, recibido {type(value_e6).__name__}")
    ctx = decimal_ctx()
    return ctx.divide(ctx.create_decimal(value_e6), _MICRO_DECIMAL)


def _is_hex_sha256(digest: str) -> bool:
    return (
        isinstance(digest, str)
        and len(digest) == 64
        and all(ch in "0123456789abcdef" for ch in digest)
    )


@dataclass(frozen=True)
class LawVerdict:
    """Veredicto tipado e inmutable de una Ley de Conservación.

    Invariantes duros:
    - Si `status == "NOT_EVALUABLE"`: `metric_value is None`, `evidence_chip == "no_medido"`,
      `missing_columns` no vacío y `risk_if_skipped` no vacío.
    - Si `status in ("PASSED", "VIOLATIONS")`: `metric_value` es un `Decimal` finito
      (nunca `None`).
    - Si `status == "VIOLATIONS"`: `risk_if_skipped` es obligatorio no vacío.
    """

    law_id: LawId
    status: LawStatus
    evidence_chip: EvidenceChip
    metric_value: Decimal | None
    limit_value: Decimal | None
    missing_columns: tuple[str, ...] = ()
    risk_if_skipped: str = ""
    detail: str = ""

    def __post_init__(self) -> None:
        if self.law_id not in ALL_LAWS:
            raise ValueError(f"law_id desconocido: {self.law_id!r} (esperado uno de {ALL_LAWS})")
        if self.status not in VALID_LAW_STATUSES:
            raise ValueError(
                f"{self.law_id}: status inválido {self.status!r} "
                f"(esperado uno de {VALID_LAW_STATUSES})"
            )
        if self.evidence_chip not in VALID_EVIDENCE_CHIPS:
            raise ValueError(
                f"{self.law_id}: evidence_chip inválido {self.evidence_chip!r} "
                f"(esperado uno de {VALID_EVIDENCE_CHIPS})"
            )
        if not isinstance(self.missing_columns, tuple):
            raise TypeError(
                f"{self.law_id}: missing_columns debe ser tuple[str, ...], "
                f"recibido {type(self.missing_columns).__name__}"
            )
        if any(not isinstance(c, str) or not c.strip() for c in self.missing_columns):
            raise ValueError(
                f"{self.law_id}: missing_columns no puede contener nombres vacíos: "
                f"{self.missing_columns!r}"
            )

        if self.status == "NOT_EVALUABLE":
            if self.metric_value is not None:
                raise ValueError(
                    f"{self.law_id}: NOT_EVALUABLE exige metric_value is None "
                    f"(recibido {self.metric_value!r})"
                )
            if self.evidence_chip != "no_medido":
                raise ValueError(
                    f"{self.law_id}: NOT_EVALUABLE exige evidence_chip == 'no_medido' "
                    f"(recibido {self.evidence_chip!r})"
                )
            if not self.missing_columns:
                raise ValueError(
                    f"{self.law_id}: NOT_EVALUABLE exige missing_columns no vacío"
                )
            if not self.risk_if_skipped.strip():
                raise ValueError(
                    f"{self.law_id}: NOT_EVALUABLE exige risk_if_skipped no vacío"
                )
        else:
            if not isinstance(self.metric_value, Decimal) or not self.metric_value.is_finite():
                raise ValueError(
                    f"{self.law_id}: {self.status} exige metric_value Decimal finito "
                    f"(recibido {self.metric_value!r})"
                )
            if self.limit_value is not None and (
                not isinstance(self.limit_value, Decimal) or not self.limit_value.is_finite()
            ):
                raise ValueError(
                    f"{self.law_id}: limit_value debe ser Decimal finito o None "
                    f"(recibido {self.limit_value!r})"
                )
            if self.status == "VIOLATIONS" and not self.risk_if_skipped.strip():
                raise ValueError(
                    f"{self.law_id}: VIOLATIONS exige risk_if_skipped no vacío"
                )


@dataclass(frozen=True)
class PerturbationIntent:
    """Perturbación o decisión operativa acoplada que ingresa al `OperationalConstraintDAG`."""

    kind: IntentKind
    sku_ids: tuple[str, ...]
    proposed_delta: dict[str, Decimal | int | str]
    operator_proposal_id: str | None = None
    requires_irreversible_commit: bool = False
    approval: Approval | None = None
    changeset: Changeset | None = None

    def __post_init__(self) -> None:
        if self.kind not in VALID_INTENT_KINDS:
            raise ValueError(
                f"PerturbationIntent.kind inválido: {self.kind!r} "
                f"(esperado uno de {VALID_INTENT_KINDS})"
            )
        if not isinstance(self.sku_ids, tuple):
            raise TypeError(
                f"sku_ids debe ser tuple[str, ...], recibido {type(self.sku_ids).__name__}"
            )
        for sku in self.sku_ids:
            if not isinstance(sku, str) or not sku.strip():
                raise ValueError(f"sku_id inválido en PerturbationIntent: {sku!r}")
        if not isinstance(self.proposed_delta, dict):
            raise TypeError(
                f"proposed_delta debe ser dict, recibido {type(self.proposed_delta).__name__}"
            )
        for key, val in self.proposed_delta.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(f"clave inválida en proposed_delta: {key!r}")
            if isinstance(val, Decimal) and not val.is_finite():
                raise ValueError(f"proposed_delta[{key!r}] contiene Decimal no finito: {val!r}")
            if not isinstance(val, (Decimal, int, str)):
                raise TypeError(
                    f"proposed_delta[{key!r}] debe ser Decimal | int | str, "
                    f"recibido {type(val).__name__}"
                )


DOSSIER_MACHINE = StateMachineSpec(
    name="coupled_decision_dossier",
    states=("PASSED", "NOT_EVALUABLE", "VIOLATIONS"),
    initial="NOT_EVALUABLE",
    transitions={
        "NOT_EVALUABLE": ("PASSED", "VIOLATIONS"),
        "VIOLATIONS": ("PASSED", "NOT_EVALUABLE"),
        "PASSED": (),
    },
    terminal=frozenset({"PASSED"}),
    actions={
        "supply_missing_evidence": (("NOT_EVALUABLE",), "PASSED"),
        "uncover_violation": (("NOT_EVALUABLE",), "VIOLATIONS"),
        "rebalance_intent": (("VIOLATIONS",), "PASSED"),
        "request_missing_data": (("VIOLATIONS",), "NOT_EVALUABLE"),
    },
)


@dataclass(frozen=True)
class CoupledDecisionDossier:
    """Salida obligatoria del `OperationalConstraintDAG`: siempre exactamente las 7 leyes."""

    intent: PerturbationIntent
    verdicts: tuple[LawVerdict, ...]
    conservation_delta_e6: int
    pr1_paths: tuple[ExecutionOption, ...]
    guided_outcome: GuidedOutcome
    sha256_inputs: str
    evaluation_order: tuple[LawId, ...] = ALL_LAWS
    law_context: dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.verdicts, tuple):
            raise TypeError(
                f"verdicts debe ser tuple[LawVerdict, ...], recibido {type(self.verdicts).__name__}"
            )
        if len(self.verdicts) != len(ALL_LAWS):
            raise ValueError(
                f"CoupledDecisionDossier exige exactamente {len(ALL_LAWS)} veredictos "
                f"(recibidos {len(self.verdicts)})"
            )
        actual_ids = tuple(v.law_id for v in self.verdicts)
        if actual_ids != ALL_LAWS:
            raise ValueError(
                f"verdicts debe seguir exactamente el orden canónico ALL_LAWS={ALL_LAWS}, "
                f"recibido {actual_ids}"
            )
        if type(self.conservation_delta_e6) is not int or self.conservation_delta_e6 != 0:
            raise ValueError(
                f"violación de conservación exacta: conservation_delta_e6={self.conservation_delta_e6!r} != 0"
            )
        if not _is_hex_sha256(self.sha256_inputs):
            raise ValueError(
                f"sha256_inputs debe ser un digest SHA-256 hexadecimal de 64 caracteres, "
                f"recibido {self.sha256_inputs!r}"
            )
        if len(self.evaluation_order) != len(ALL_LAWS) or set(self.evaluation_order) != set(ALL_LAWS):
            raise ValueError(
                f"evaluation_order debe ser una permutación exacta de ALL_LAWS, "
                f"recibido {self.evaluation_order!r}"
            )
        if not isinstance(self.guided_outcome, GuidedOutcome):
            raise TypeError(
                f"guided_outcome debe ser nosilo_core.guided.GuidedOutcome, "
                f"recibido {type(self.guided_outcome).__name__}"
            )
        issues = verify_guided(self.guided_outcome)
        if issues:
            raise ValueError(
                f"guided_outcome viola el contrato never-dead-end (verify_guided): {issues}"
            )

    def verdict_for(self, law_id: LawId) -> LawVerdict:
        """Devuelve el veredicto para una ley específica."""
        idx = ALL_LAWS.index(law_id)
        return self.verdicts[idx]

    @property
    def violated_laws(self) -> tuple[LawId, ...]:
        return tuple(v.law_id for v in self.verdicts if v.status == "VIOLATIONS")

    @property
    def unevaluable_laws(self) -> tuple[LawId, ...]:
        return tuple(v.law_id for v in self.verdicts if v.status == "NOT_EVALUABLE")

    @property
    def has_violations(self) -> bool:
        return bool(self.violated_laws)

    @property
    def has_unevaluable(self) -> bool:
        return bool(self.unevaluable_laws)

    @property
    def all_passed(self) -> bool:
        return all(v.status == "PASSED" for v in self.verdicts)

    @property
    def overall_status(self) -> LawStatus:
        """Canonical 3-valued dossier state eliminating ad-hoc caller ternaries."""
        if self.violated_laws:
            return "VIOLATIONS"
        if self.unevaluable_laws:
            return "NOT_EVALUABLE"
        return "PASSED"

    def lifecycle(self) -> StateSnapshot:
        """Return canonical machine-readable lifecycle snapshot for UX/DX/AX."""
        status = self.overall_status
        blockers = tuple(
            f"{v.law_id}: {v.detail}"
            for v in self.verdicts
            if v.status in ("VIOLATIONS", "NOT_EVALUABLE")
        )
        recovery = (
            "Adjust order_qty / delivery splits or switch PR-1 path"
            if status == "VIOLATIONS"
            else ("Provide missing columns to complete evaluation" if status == "NOT_EVALUABLE" else None)
        )
        return DOSSIER_MACHINE.snapshot(
            status,
            blocking_reasons=blockers,
            reason_code=status.lower(),
            recovery_action=recovery,
        )


@runtime_checkable
class LawGateProtocol(Protocol):
    """Protocolo mínimo que toda Ley de Conservación del Tronco debe implementar."""

    law_id: LawId

    def evaluate(self, state: object, intent: PerturbationIntent) -> LawVerdict: ...
