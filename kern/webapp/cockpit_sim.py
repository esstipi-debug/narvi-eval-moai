"""Simulación en rama aislada y esquemas de entrada para el Decision Cockpit.

Permite evaluar parámetros y ajustes contrafactuales sobre ``original/`` sin
mutar ``session.json``, la copia de trabajo ni habilitar la firma T2.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from jobs import excel_replenishment_job as job
from webapp.cockpit_plan import (
    STATE_PROPOSED,
    build_cockpit_lifecycle,
    plan_to_dict,
)

MAX_OVERRIDES = 5_000
Sku = Annotated[str, StringConstraints(min_length=1, max_length=200)]


class OverrideIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    qty: float = Field(..., ge=0, le=1e9)
    reason: str = Field("", max_length=300)


class PlanIn(BaseModel):
    # Un campo de mas se rechaza: el umbral financiero NO es de quien llama.
    model_config = ConfigDict(extra="forbid")

    session: str = Field(..., max_length=64)
    cover_periods: float = Field(8.0, gt=0, le=520)
    order_up_to_factor: float = Field(2.0, gt=0, le=50)
    overrides: dict[Sku, OverrideIn] = Field(default_factory=dict, max_length=MAX_OVERRIDES)


class ApproveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session: str = Field(..., max_length=64)
    changeset_key: str = Field(..., max_length=200)
    content_hash: str = Field(..., max_length=128)
    approved_by: str = Field("operador", max_length=80)


class SessionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session: str = Field(..., max_length=64)


router = APIRouter()


@router.post("/simulate")
def simulate_branch(body: PlanIn) -> dict:
    """Calcula una rama contrafactual de solo lectura sobre la planilla original.

    No escribe ``session.json``, no toca ``work/`` y nunca devuelve un changeset firmable.
    """
    from webapp import cockpit

    threshold = cockpit._financial_threshold()
    with cockpit._locked(body.session) as session_dir:
        state = cockpit._read_state(session_dir)
        sim_plan = {
            "cover_periods": body.cover_periods,
            "order_up_to_factor": body.order_up_to_factor,
            "overrides": {
                sku: {"qty": item.qty, "reason": item.reason.strip()}
                for sku, item in body.overrides.items()
            },
        }
        sim_state = {**state, "plan": sim_plan}
        payload, report = cockpit._compute(session_dir, sim_state, threshold, source="original")
    reasons = {sku: item["reason"] for sku, item in sim_plan["overrides"].items() if item.get("reason")}
    issues = job.verify(report)
    out = plan_to_dict(
        body.session,
        payload,
        report,
        labels=state["labels"],
        reasons=reasons,
        financial_threshold=threshold,
        issues=issues,
    )
    blocked = "Rama aislada de simulación: no se puede firmar; volvé a la sesión base para aprobar."
    out["changeset"] = None
    out["approvable"] = False
    out["simulated"] = True
    out["blocked_reason"] = blocked
    out["lifecycle"] = build_cockpit_lifecycle(
        STATE_PROPOSED,
        payload=None,
        report=None,
        issues=issues,
        threshold=threshold,
        signing_configured=False,
        unsigned_allowed=False,
    ).to_dict()
    return out
