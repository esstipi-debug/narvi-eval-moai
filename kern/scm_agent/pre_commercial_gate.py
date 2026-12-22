"""Opt-in activation seam and self-contained guardrail gate for Pre-Commercial Playbook.

Keeps ``pre_commercial_playbook`` OUT of ``build_default_registry()`` / ``SCM`` /
``INVENTORY`` so it never activates passively or routes via generic keyword intent.
Running it through ``Orchestrator`` requires BOTH an opted-in ``ClientProfile``
(``pre_commercial_enabled=True``) AND an explicit request + capability grant.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from jobs import pre_commercial_job
from nosilo_core.access import Capability
from nosilo_core.registry import (
    EXPOSURE_INTERNAL,
    EXPOSURE_LOCAL,
    EXPOSURE_PUBLIC,
    ParamSpec,
    Prepared,
    Produced,
    Tool,
    ToolRegistry,
)
from nosilo_core.tool_gate import ExecutionContext, GateDecision, GateVerdict, _is_capability_expired
from nosilo_core.types import STATUS_NEEDS_DATA, STATUS_OK
from scm_agent import tool_params
from scm_agent.orchestrator import Orchestrator
from scm_agent.tools import build_default_registry
from src.client_profile import ClientProfile
from src.connectors.meli_catalog import demo_meli_catalog

PRE_COMMERCIAL_TOOL_KEY = "pre_commercial_playbook"
PRE_COMMERCIAL_ACTION = "pre_commercial:run"
PRE_COMMERCIAL_POLICY_PATH = (
    Path(__file__).resolve().parents[1] / "config" / "policies" / "pre_commercial_playbook.json"
)
_ORCHESTRATOR_META_KEYS = frozenset({"brief", "data_path", "column_aliases"})


def _col(name: str, field: str) -> ParamSpec:
    return ParamSpec(name, "str", None, f"override column name for {field}", EXPOSURE_LOCAL)


_PARAM_SPECS: tuple[ParamSpec, ...] = (
    ParamSpec("stock_path", "str", None, "daily_stock_snapshots.csv path", EXPOSURE_LOCAL),
    ParamSpec("own_prices_path", "str", None, "optional prices_own_history.csv path", EXPOSURE_LOCAL),
    ParamSpec("competitor_offers_path", "str", None, "optional competitor_offers.csv path", EXPOSURE_LOCAL),
    ParamSpec("campaign_calendar_path", "str", None, "optional campaign_calendar.csv path", EXPOSURE_LOCAL),
    ParamSpec("presale_queries_path", "str", None, "optional presale_queries.csv path", EXPOSURE_LOCAL),
    ParamSpec("markets_dir", "str", None, "optional market pricing compliance config directory", EXPOSURE_LOCAL),
    tool_params.STATE_CLIENT_ID,
    tool_params.STATE_PATH,
    _col("order_id_col", "order id"),
    _col("order_date_col", "order date"),
    _col("product_col", "product id"),
    _col("qty_col", "order quantity"),
    _col("unit_cost_col", "unit cost"),
    _col("sale_price_col", "realized net unit price"),
    _col("segment_col", "customer segment"),
    _col("category_col", "product category"),
    _col("returns_col", "returns units"),
    _col("freight_col", "outbound freight"),
    _col("overhead_col", "overhead cost"),
    _col("stock_date_col", "stock snapshot date"),
    _col("stock_product_col", "stock snapshot product id"),
    _col("on_hand_col", "on-hand quantity"),
    _col("lead_time_col", "supplier lead time days"),
    ParamSpec("market", "str", "cl", "jurisdiction code (cl, eu, uk, us, ...)", EXPOSURE_PUBLIC),
    ParamSpec("as_of", "str", None, "ISO evaluation timestamp", EXPOSURE_PUBLIC),
    ParamSpec("lang", "str", "es", "deliverable language (es or en)", EXPOSURE_PUBLIC),
    ParamSpec("cycle_id", "str", None, "cycle identifier", EXPOSURE_PUBLIC),
    ParamSpec("meli_demo", "bool", False, "use bundled offline MELI demo catalog", EXPOSURE_PUBLIC),
    ParamSpec("min_margin_pct", "float", 0.10, "minimum markup floor fraction", EXPOSURE_PUBLIC),
    ParamSpec("push_window_days", "float", 14.0, "offensive/clearance lookahead window (days)", EXPOSURE_PUBLIC),
    ParamSpec("season_horizon_days", "float", 90.0, "SLV lifecycle cap (days)", EXPOSURE_PUBLIC),
    ParamSpec("site_id", "str", "MLA", "default MercadoLibre site id for presale scans", EXPOSURE_PUBLIC),
    ParamSpec("manufacturing_days", "int", 15, "default manufacturing lead days for presale scans", EXPOSURE_PUBLIC),
    ParamSpec("service_level", "float", 0.95, "client cycle service level", EXPOSURE_INTERNAL),
    ParamSpec("holding_rate", "float", 0.25, "annual holding cost rate", EXPOSURE_INTERNAL),
    ParamSpec("order_cost", "float", 75.0, "fixed order cost", EXPOSURE_INTERNAL),
    ParamSpec("lead_time_days", "float", 14.0, "default supplier lead time in days", EXPOSURE_INTERNAL),
    ParamSpec("objection_thresholds", "mapping", None, "client objection thresholds", EXPOSURE_INTERNAL),
    ParamSpec("delivery_promise_days", "mapping", None, "channel dispatch promise days", EXPOSURE_INTERNAL),
    ParamSpec("column_aliases", "mapping", None, "header vocabulary from vertical pack", EXPOSURE_INTERNAL),
)


def _forbidden(
    tool_key: str, reason_code: str, recovery_hint: str, granted: frozenset[str]
) -> GateDecision:
    return GateDecision(
        verdict=GateVerdict.FORBIDDEN,
        tool_key=tool_key,
        reason_code=reason_code,
        recovery_hint=recovery_hint,
        replan_remaining=0,
        granted_actions=granted,
    )


def _has_non_finite(value: Any) -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, Mapping):
        return any(_has_non_finite(v) for v in value.values())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return any(_has_non_finite(v) for v in value)
    return False


class PreCommercialGuardrailGate:
    """Self-contained fail-closed pre-tool gate lazily loading ``guardrail_gate`` on evaluate()."""

    def __init__(self, policy_path: Path | str = PRE_COMMERCIAL_POLICY_PATH) -> None:
        self._policy_path = Path(policy_path)
        self._bundle: Any = None

    def _check_capability(
        self, tool_key: str, ctx: ExecutionContext, effective_now: str | None
    ) -> GateDecision | None:
        granted = ctx.capability.actions if ctx.capability is not None else frozenset()
        if ctx.capability is None:
            return _forbidden(tool_key, "capability_missing", "Supply a valid Capability in ExecutionContext.", granted)
        if ctx.capability.tenant != ctx.tenant:
            return _forbidden(tool_key, "tenant_mismatch", "Execution capability tenant does not match context.", granted)
        if _is_capability_expired(ctx.capability, effective_now):
            return _forbidden(tool_key, "capability_expired", f"Capability expired at {ctx.capability.expires_at}.", granted)
        if not ctx.capability.permits_action(PRE_COMMERCIAL_ACTION):
            hint = f"Capability lacks required action: {PRE_COMMERCIAL_ACTION}."
            return _forbidden(tool_key, "capability_forbids_action", hint, granted)
        return None

    def _load_guardrail_runtime(
        self, tool_key: str, granted: frozenset[str]
    ) -> tuple[tuple[Any, ...] | None, GateDecision | None]:
        try:
            from guardrail_gate import PolicyBundle, TaintContext, TaintLevel, VerdictStatus, check_tool_call
        except ImportError:
            return None, _forbidden(
                tool_key,
                "guardrail_gate_unavailable",
                "Install guardrail-stack to authorize pre_commercial_playbook execution.",
                granted,
            )
        if self._bundle is None:
            try:
                self._bundle = PolicyBundle.load_json(self._policy_path)
            except (OSError, ValueError) as exc:
                return None, _forbidden(tool_key, "policy_load_failed", f"Invalid guardrail policy: {exc}", granted)
        return (TaintContext, TaintLevel, VerdictStatus, check_tool_call, self._bundle), None

    @staticmethod
    def _build_call_args(ctx: ExecutionContext, args: Mapping[str, Any] | None, contract: Any) -> dict[str, Any]:
        raw = dict(ctx.available_inputs)
        if args:
            raw.update(args)
        declared = set(contract.param_map().keys()) if contract is not None else set()
        return {k: v for k, v in raw.items() if not (k in _ORCHESTRATOR_META_KEYS and k not in declared)}

    @staticmethod
    def _build_episode_state(ctx: ExecutionContext, contract: Any) -> dict[str, Any]:
        ep_state: dict[str, Any] = {s: True for s in ctx.states}
        if contract is not None:
            forbidden_hit = sorted(set(contract.forbidden_episode_states) & set(ctx.states))
            if forbidden_hit:
                ep_state["state"] = forbidden_hit[0]
        return ep_state

    def evaluate(
        self,
        tool_key: str,
        ctx: ExecutionContext,
        *,
        args: Mapping[str, Any] | None = None,
        has_untrusted_ai_taint: bool = False,
        approval: Any = None,
        now: str | None = None,
    ) -> GateDecision:
        """Verify capability, load guardrail policy lazily, sanitize args, and evaluate."""
        granted = ctx.capability.actions if ctx.capability is not None else frozenset()
        effective_now = now if now is not None else ctx.now
        if cap_err := self._check_capability(tool_key, ctx, effective_now):
            return cap_err
        runtime, load_err = self._load_guardrail_runtime(tool_key, granted)
        if load_err is not None or runtime is None:
            return load_err  # type: ignore[return-value]
        TaintContext, TaintLevel, VerdictStatus, check_tool_call, bundle = runtime

        contract = bundle.contracts.get(tool_key)
        call_args = self._build_call_args(ctx, args, contract)
        if _has_non_finite(call_args):
            return _forbidden(tool_key, "non_finite_numeric_param", "Numeric params must be finite (no NaN/Inf).", granted)
        ep_state = self._build_episode_state(ctx, contract)
        taint_ctx = TaintContext(
            source_taint=TaintLevel.UNTRUSTED_AI if has_untrusted_ai_taint else TaintLevel.VERIFIED_STRUCTURED,
            source_ref=f"kern:{ctx.tenant}",
            proposer_id="kern_orchestrator",
        )
        verdict = check_tool_call(
            tool_key, call_args, ep_state, taint_ctx, policy_bundle=bundle,
            approval=approval, tenant_id=ctx.tenant, now=None,
        )
        verdict_map = {VerdictStatus.READY: GateVerdict.READY, VerdictStatus.WAITING: GateVerdict.WAITING, VerdictStatus.FORBIDDEN: GateVerdict.FORBIDDEN}
        return GateDecision(
            verdict=verdict_map[verdict.status],
            tool_key=tool_key,
            reason_code=verdict.reason_code,
            missing_inputs=tuple(o.field_or_key for o in verdict.missing_obligations if o.kind == "param"),
            missing_states=tuple(o.field_or_key for o in verdict.missing_obligations if o.kind != "param"),
            recovery_hint=verdict.safe_disclosure,
            replan_remaining=0,
            granted_actions=granted,
        )


def check_client_opt_in(profile: ClientProfile | None) -> tuple[bool, str]:
    """Return ``(True, 'ok')`` only when ``profile.pre_commercial_enabled`` is True."""
    if profile is not None and profile.pre_commercial_enabled:
        return True, "ok"
    cid = profile.client_id if profile is not None else "this client"
    return (
        False,
        f"pre_commercial_playbook is OFF by default for '{cid}'. Enable it explicitly with "
        "client_profile.upsert_profile(..., pre_commercial_enabled=True) or CLI --enable-for-client.",
    )


def _prepare_tool(request, _provider) -> Prepared:
    stock_path = request.params.get("stock_path")
    if not stock_path:
        return Prepared(
            status=STATUS_NEEDS_DATA,
            messages=["provide params['stock_path'] (daily_stock_snapshots.csv) alongside data_path"],
        )
    params = dict(request.params)
    if params.get("meli_demo") is True and "meli_rpc" not in params:
        params["meli_rpc"] = demo_meli_catalog()
    try:
        payload = pre_commercial_job.prepare(request.data_path, str(stock_path), params)
    except (ValueError, FileNotFoundError) as exc:
        return Prepared(status=STATUS_NEEDS_DATA, messages=[str(exc)])
    return Prepared(status=STATUS_OK, payload=payload)


def _run_tool(payload: object, _params: dict) -> Produced:
    report = pre_commercial_job.run(payload)  # type: ignore[arg-type]
    return Produced(report=report, summary=report.summary)


def _deliver_tool(report: object, out_dir: Path, client: str) -> dict[str, Path]:
    return pre_commercial_job.write_deliverable(report, out_dir, client=client)  # type: ignore[arg-type]


def build_pre_commercial_tool() -> Tool:
    """Build the opt-in ``Tool`` wrapper around ``jobs.pre_commercial_job``."""
    return Tool(
        key=PRE_COMMERCIAL_TOOL_KEY,
        title="Pre-Commercial Playbook",
        description="Opt-in offline supply-chain to Sales & Marketing action package (never auto-routed).",
        intent_keywords=("pre_commercial_playbook", "pre-commercial playbook"),
        requires_data=True,
        prepare=_prepare_tool,
        run=_run_tool,
        qa=pre_commercial_job.verify,
        deliver=_deliver_tool,
        param_specs=_PARAM_SPECS,
    )


def build_pre_commercial_gate(
    policy_path: Path | str = PRE_COMMERCIAL_POLICY_PATH,
) -> PreCommercialGuardrailGate:
    """Build the self-contained pre-tool gate for ``pre_commercial_playbook``."""
    return PreCommercialGuardrailGate(policy_path)


def build_opt_in_registry(
    *,
    profile: ClientProfile | None,
    base: ToolRegistry | None = None,
    include_pre_commercial: bool = False,
) -> ToolRegistry:
    """Return a copy of ``base`` adding ``pre_commercial_playbook`` ONLY on double opt-in."""
    source = base if base is not None else build_default_registry()
    scoped = ToolRegistry()
    for tool in source.list():
        scoped.register(tool)
    if include_pre_commercial and profile is not None and profile.pre_commercial_enabled:
        scoped.register(build_pre_commercial_tool())
    return scoped


def build_pre_commercial_execution_context(
    *,
    profile: ClientProfile | None,
    explicit_request: bool,
    surface: str = "local",
    capability: Capability | None = None,
    available_inputs: Mapping[str, Any] | None = None,
    now: str | None = None,
) -> ExecutionContext:
    """Construct a fail-closed ``ExecutionContext`` carrying opt-in and request states."""
    tenant = profile.client_id if profile is not None else "default"
    states: set[str] = set()
    if profile is not None and profile.pre_commercial_enabled:
        states.add("client_opt_in")
    else:
        states.add("PRE_COMMERCIAL_DISABLED")
    if explicit_request:
        states.add("explicit_user_request")
    if surface != "local":
        states.add("ANONYMOUS_PUBLIC")
    eff_cap = capability if capability is not None else Capability(tenant=tenant, actions=frozenset())
    return ExecutionContext(
        tenant=tenant,
        capability=eff_cap,
        available_inputs=dict(available_inputs or {}),
        states=frozenset(states),
        now=now,
    )


def orchestrator_for_pre_commercial(
    *,
    profile: ClientProfile | None,
    explicit_request: bool = True,
    surface: str = "local",
    capability: Capability | None = None,
    clients_root: Path | str | None = None,
    now: str | None = None,
    **kwargs: Any,
) -> tuple[Orchestrator, ExecutionContext]:
    """Return an ``(Orchestrator, ExecutionContext)`` pair scoped for opt-in execution."""
    registry = build_opt_in_registry(profile=profile, include_pre_commercial=explicit_request)
    orch = Orchestrator(
        registry=registry,
        pre_tool_gate=build_pre_commercial_gate(),
        clients_root=clients_root,
        **kwargs,
    )
    ctx = build_pre_commercial_execution_context(
        profile=profile,
        explicit_request=explicit_request,
        surface=surface,
        capability=capability,
        now=now,
    )
    return orch, ctx


__all__ = [
    "PRE_COMMERCIAL_ACTION",
    "PRE_COMMERCIAL_POLICY_PATH",
    "PRE_COMMERCIAL_TOOL_KEY",
    "PreCommercialGuardrailGate",
    "_PARAM_SPECS",
    "build_opt_in_registry",
    "build_pre_commercial_execution_context",
    "build_pre_commercial_gate",
    "build_pre_commercial_tool",
    "check_client_opt_in",
    "orchestrator_for_pre_commercial",
]
