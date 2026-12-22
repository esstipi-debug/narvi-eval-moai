"""Tests for opt-in Pre-Commercial Playbook activation and self-contained guardrail gate."""

from __future__ import annotations

import builtins
import inspect
import json
import subprocess
import sys
from pathlib import Path

import pytest

from examples.run_pre_commercial import _demo_files
from nosilo_core import llm
from nosilo_core.access import Capability
from nosilo_core.registry import EXPOSURE_INTERNAL, EXPOSURE_LOCAL, ToolRegistry
from nosilo_core.tool_gate import GateVerdict
from nosilo_core.types import STATUS_ERROR, STATUS_NEEDS_DATA, STATUS_OK
from scm_agent.modes import INVENTORY, SCM, build_registry
from scm_agent.orchestrator import Orchestrator
from scm_agent.pre_commercial_gate import (
    _PARAM_SPECS,
    PRE_COMMERCIAL_ACTION,
    PRE_COMMERCIAL_POLICY_PATH,
    PRE_COMMERCIAL_TOOL_KEY,
    PreCommercialGuardrailGate,
    build_opt_in_registry,
    build_pre_commercial_execution_context,
    build_pre_commercial_gate,
    build_pre_commercial_tool,
    check_client_opt_in,
    orchestrator_for_pre_commercial,
)
from scm_agent.tools import build_default_registry
from src import client_profile


class _NoKnowledge:
    def ground_citations(self, keywords, brief, limit=5):
        return []

    def ground_citations_detailed(self, keywords, brief, limit=5):
        return []

    def warnings(self):
        return []


def test_client_profile_pre_commercial_defaults_off_and_roundtrips(tmp_path):
    base = client_profile.ClientProfile(client_id="acme", display_name="Acme")
    assert base.pre_commercial_enabled is False
    assert base.pre_commercial_market is None
    assert "pre_commercial_enabled" not in base.as_params()
    assert "pre_commercial_market" not in base.as_params()

    saved = client_profile.upsert_profile(
        "Acme Retail",
        "Acme Retail",
        root=tmp_path,
        pre_commercial_enabled=True,
        pre_commercial_market="eu",
    )
    assert saved.pre_commercial_enabled is True
    loaded = client_profile.load_profile("acme-retail", root=tmp_path)
    assert loaded is not None
    assert loaded.pre_commercial_enabled is True
    assert loaded.pre_commercial_market == "eu"

    with pytest.raises(ValueError, match="pre_commercial_enabled"):
        client_profile.ClientProfile(client_id="acme", display_name="Acme", pre_commercial_enabled="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="pre_commercial_market"):
        client_profile.ClientProfile(client_id="acme", display_name="Acme", pre_commercial_market="chile")


def test_default_registry_and_modes_never_expose_pre_commercial():
    default_keys = {t.key for t in build_default_registry().list()}
    scm_keys = {t.key for t in build_registry(SCM).list()}
    inv_keys = {t.key for t in build_registry(INVENTORY).list()}
    assert PRE_COMMERCIAL_TOOL_KEY not in default_keys
    assert PRE_COMMERCIAL_TOOL_KEY not in scm_keys
    assert PRE_COMMERCIAL_TOOL_KEY not in inv_keys


def test_build_opt_in_registry_requires_both_client_opt_in_and_explicit_flag():
    disabled = client_profile.ClientProfile(client_id="off", display_name="Off", pre_commercial_enabled=False)
    enabled = client_profile.ClientProfile(client_id="on", display_name="On", pre_commercial_enabled=True)

    matrix = [
        (None, False, False),
        (None, True, False),
        (disabled, False, False),
        (disabled, True, False),
        (enabled, False, False),
        (enabled, True, True),
    ]
    for profile, include_flag, expected in matrix:
        reg = build_opt_in_registry(profile=profile, include_pre_commercial=include_flag)
        present = PRE_COMMERCIAL_TOOL_KEY in {t.key for t in reg.list()}
        assert present is expected


def test_param_specs_and_policy_json_set_parity():
    policy = json.loads(PRE_COMMERCIAL_POLICY_PATH.read_text(encoding="utf-8"))
    json_params = policy["contracts"][PRE_COMMERCIAL_TOOL_KEY]["params"]
    spec_by_name = {spec.name: spec for spec in _PARAM_SPECS}
    json_names = {entry["name"] for entry in json_params}

    assert len(_PARAM_SPECS) == 40
    assert len(json_params) == 40
    assert len(json_names) == 40
    assert "state_store_dir" not in spec_by_name
    assert "state_store_dir" not in json_names
    assert "column_aliases" not in json_names
    assert spec_by_name["column_aliases"].exposure == EXPOSURE_INTERNAL
    assert spec_by_name["state_client_id"].exposure == EXPOSURE_LOCAL
    assert spec_by_name["state_path"].exposure == EXPOSURE_LOCAL
    assert "data_path" in json_names
    assert (set(spec_by_name) - {"column_aliases"}) == (json_names - {"data_path"})


def test_guardrail_gate_lazy_fallback_and_capability_checks(monkeypatch, tmp_path):
    enabled = client_profile.ClientProfile(client_id="acme", display_name="Acme", pre_commercial_enabled=True)
    cap_run = Capability(tenant="acme", actions=frozenset({PRE_COMMERCIAL_ACTION}))
    valid_args = {"data_path": "orders.csv", "stock_path": "stock.csv", "market": "cl"}

    gate = PreCommercialGuardrailGate(tmp_path / "missing_policy.json")
    assert gate._bundle is None  # __init__ never eagerly touches disk or guardrail_gate

    dec_missing_cap = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(profile=enabled, explicit_request=True, available_inputs=valid_args)
        .__class__(tenant="acme", capability=None, available_inputs=valid_args, states=frozenset({"client_opt_in"})),
    )
    assert dec_missing_cap.verdict == GateVerdict.FORBIDDEN
    assert dec_missing_cap.reason_code == "capability_missing"

    dec_tenant = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(
            profile=enabled,
            explicit_request=True,
            capability=Capability(tenant="other", actions=frozenset({PRE_COMMERCIAL_ACTION})),
            available_inputs=valid_args,
        ),
    )
    assert dec_tenant.verdict == GateVerdict.FORBIDDEN
    assert dec_tenant.reason_code == "tenant_mismatch"

    exp_cap = Capability(tenant="acme", actions=frozenset({PRE_COMMERCIAL_ACTION}), expires_at="2026-01-01T00:00:00Z")
    dec_exp_ctx = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(
            profile=enabled, explicit_request=True, capability=exp_cap, available_inputs=valid_args, now="2026-02-01T00:00:00Z"
        ),
    )
    assert dec_exp_ctx.verdict == GateVerdict.FORBIDDEN
    assert dec_exp_ctx.reason_code == "capability_expired"

    dec_exp_arg = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(
            profile=enabled, explicit_request=True, capability=exp_cap, available_inputs=valid_args, now="2025-12-01T00:00:00Z"
        ),
        now="2026-02-01T00:00:00Z",
    )
    assert dec_exp_arg.verdict == GateVerdict.FORBIDDEN
    assert dec_exp_arg.reason_code == "capability_expired"

    dec_no_act = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(
            profile=enabled, explicit_request=True, capability=Capability(tenant="acme", actions=frozenset({"read"})), available_inputs=valid_args
        ),
    )
    assert dec_no_act.verdict == GateVerdict.FORBIDDEN
    assert dec_no_act.reason_code == "capability_forbids_action"

    real_import = builtins.__import__

    def _no_guardrail(name, *a, **kw):
        if name == "guardrail_gate" or name.startswith("guardrail_gate."):
            raise ImportError("blocked for test")
        return real_import(name, *a, **kw)

    monkeypatch.delitem(sys.modules, "guardrail_gate", raising=False)
    monkeypatch.setattr(builtins, "__import__", _no_guardrail)
    dec_unavail = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(
            profile=enabled, explicit_request=True, capability=cap_run, available_inputs=valid_args
        ),
    )
    assert dec_unavail.verdict == GateVerdict.FORBIDDEN
    assert dec_unavail.reason_code == "guardrail_gate_unavailable"


def test_guardrail_gate_enforces_double_key_capability_policy_and_finiteness(tmp_path):
    pytest.importorskip("guardrail_gate")
    gate = build_pre_commercial_gate()
    disabled = client_profile.ClientProfile(client_id="acme", display_name="Acme", pre_commercial_enabled=False)
    enabled = client_profile.ClientProfile(client_id="acme", display_name="Acme", pre_commercial_enabled=True)
    cap_run = Capability(tenant="acme", actions=frozenset({PRE_COMMERCIAL_ACTION}))
    cap_wild = Capability(tenant="acme")  # default actions={"*"}
    valid_args = {"data_path": "orders.csv", "stock_path": "stock.csv", "market": "cl"}

    bad_policy_gate = PreCommercialGuardrailGate(tmp_path / "does_not_exist.json")
    dec_bad_pol = bad_policy_gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(profile=enabled, explicit_request=True, capability=cap_run, available_inputs=valid_args),
    )
    assert dec_bad_pol.verdict == GateVerdict.FORBIDDEN
    assert dec_bad_pol.reason_code == "policy_load_failed"

    dec_nan = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(
            profile=enabled,
            explicit_request=True,
            capability=cap_run,
            available_inputs={**valid_args, "min_margin_pct": float("nan")},
        ),
    )
    assert dec_nan.verdict == GateVerdict.FORBIDDEN
    assert dec_nan.reason_code == "non_finite_numeric_param"

    dec_off = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(
            profile=disabled, explicit_request=True, capability=cap_run, available_inputs=valid_args
        ),
    )
    assert dec_off.verdict == GateVerdict.FORBIDDEN

    dec_pub = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(
            profile=enabled, explicit_request=True, surface="public", capability=cap_run, available_inputs=valid_args
        ),
    )
    assert dec_pub.verdict == GateVerdict.FORBIDDEN

    dec_not_requested = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(
            profile=enabled, explicit_request=False, capability=cap_run, available_inputs=valid_args
        ),
    )
    assert dec_not_requested.verdict == GateVerdict.WAITING
    assert "explicit_user_request" in dec_not_requested.missing_states

    dec_no_stock = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(
            profile=enabled, explicit_request=True, capability=cap_run, available_inputs={"data_path": "orders.csv"}
        ),
    )
    assert dec_no_stock.verdict == GateVerdict.WAITING
    assert "stock_path" in dec_no_stock.missing_inputs

    dec_wild = gate.evaluate(
        PRE_COMMERCIAL_TOOL_KEY,
        build_pre_commercial_execution_context(
            profile=enabled, explicit_request=True, capability=cap_wild, available_inputs=valid_args
        ),
    )
    assert dec_wild.verdict == GateVerdict.READY


def test_orchestrator_end_to_end_opt_in_vertical_and_state_path(tmp_path):
    pytest.importorskip("guardrail_gate")
    orders_p, stock_p, demo_params = _demo_files(tmp_path / "inputs")
    state_root = tmp_path / "state"
    json_params = {
        "stock_path": stock_p,
        "own_prices_path": demo_params["own_prices_path"],
        "competitor_offers_path": demo_params["competitor_offers_path"],
        "campaign_calendar_path": demo_params["campaign_calendar_path"],
        "presale_queries_path": demo_params["presale_queries_path"],
        "market": "cl",
        "as_of": demo_params["as_of"],
        "meli_demo": True,
        "state_client_id": "acme-on",
        "state_path": str(state_root),
    }
    clients_root = tmp_path / "clients"
    disabled = client_profile.upsert_profile("Acme Off", "Acme Off", root=clients_root, pre_commercial_enabled=False)
    ok_off, _ = check_client_opt_in(disabled)
    assert ok_off is False

    reg = ToolRegistry()
    reg.register(build_pre_commercial_tool())
    orch = Orchestrator(
        registry=reg,
        provider=llm.RulesFallback(),
        knowledge=_NoKnowledge(),
        pre_tool_gate=build_pre_commercial_gate(),
        clients_root=clients_root,
    )
    blocked_out = tmp_path / "blocked_out"
    res_blocked = orch.run(
        "pre_commercial_playbook",
        data_path=orders_p,
        job_type=PRE_COMMERCIAL_TOOL_KEY,
        overrides=json_params,
        client="Acme Off",
        out_dir=blocked_out,
        execution_context=build_pre_commercial_execution_context(
            profile=disabled,
            explicit_request=True,
            capability=Capability(tenant=disabled.client_id, actions=frozenset({PRE_COMMERCIAL_ACTION})),
        ),
    )
    assert res_blocked.status == STATUS_ERROR
    assert res_blocked.reason_code == "pretool_forbidden"
    assert not blocked_out.exists()

    # Vertical "alimentos" injects intake.ALIASES (which includes "exposure") via orchestrator.py:398;
    # PreCommercialGuardrailGate._build_call_args strips column_aliases before check_tool_call.
    enabled = client_profile.upsert_profile(
        "Acme On",
        "Acme On",
        root=clients_root,
        vertical="alimentos",
        pre_commercial_enabled=True,
        pre_commercial_market="eu",
    )
    orch_on, ctx_on = orchestrator_for_pre_commercial(
        profile=enabled,
        explicit_request=True,
        capability=Capability(
            tenant=enabled.client_id,
            actions=frozenset({PRE_COMMERCIAL_ACTION}),
            expires_at="2026-12-31T00:00:00Z",
        ),
        clients_root=clients_root,
        now="2026-11-10T00:00:00Z",
        provider=llm.RulesFallback(),
        knowledge=_NoKnowledge(),
    )
    ok_out = tmp_path / "ok_out"
    res_ok = orch_on.run(
        "run pre_commercial_playbook",
        data_path=orders_p,
        job_type=PRE_COMMERCIAL_TOOL_KEY,
        overrides=json_params,
        client="Acme On",
        out_dir=ok_out,
        execution_context=ctx_on,
    )
    assert res_ok.status == STATUS_OK
    assert res_ok.ignored_params == []
    assert Path(res_ok.deliverables["plays_csv"]).exists()
    assert Path(res_ok.deliverables["deck_md"]).exists()
    assert (state_root / "acme-on").exists()

    # Missing CSV path via Orchestrator must map to STATUS_NEEDS_DATA (constitution I.3), never internal_error.
    assert "verification_anchor" not in inspect.signature(PreCommercialGuardrailGate.evaluate).parameters
    res_missing = orch_on.run(
        "run pre_commercial_playbook",
        data_path=str(tmp_path / "does_not_exist_orders.csv"),
        job_type=PRE_COMMERCIAL_TOOL_KEY,
        overrides=json_params,
        client="Acme On",
        out_dir=tmp_path / "missing_out",
        execution_context=ctx_on,
    )
    assert res_missing.status == STATUS_NEEDS_DATA


def test_cli_enforces_client_profile_opt_in_and_enable_flag(tmp_path):
    orders_p, stock_p, demo_params = _demo_files(tmp_path / "inputs")
    clients_root = tmp_path / "clients"
    state_root = tmp_path / "cli_state"
    cli_script = str(Path(__file__).resolve().parents[1] / "examples" / "run_pre_commercial.py")
    base_cmd = [
        sys.executable,
        cli_script,
        "--orders",
        orders_p,
        "--stock",
        stock_p,
        "--competitors",
        demo_params["competitor_offers_path"],
        "--client",
        "Retail Co",
        "--clients-root",
        str(clients_root),
        "--state-client-id",
        "retail-co",
        "--state-path",
        str(state_root),
    ]

    denied_out = tmp_path / "denied_out"
    res_denied = subprocess.run([*base_cmd, "--out", str(denied_out)], capture_output=True, text=True, check=False)
    assert res_denied.returncode == 2
    assert "OPT-IN REFUSED" in res_denied.stderr
    assert not denied_out.exists()

    enabled_out = tmp_path / "enabled_out"
    res_enable = subprocess.run(
        [*base_cmd, "--enable-for-client", "--market", " EU ", "--out", str(enabled_out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_enable.returncode == 0, res_enable.stderr
    assert (enabled_out / "commercial_plays.csv").exists()
    assert (state_root / "retail-co").exists()
    prof = client_profile.load_profile("retail-co", root=clients_root)
    assert prof is not None and prof.pre_commercial_enabled is True and prof.pre_commercial_market == "eu"

    # Re-running --enable-for-client without --market preserves existing "eu" rather than resetting to "cl".
    re_enable_out = tmp_path / "re_enable_out"
    res_re = subprocess.run([*base_cmd, "--enable-for-client", "--out", str(re_enable_out)], capture_output=True, text=True, check=False)
    assert res_re.returncode == 0, res_re.stderr
    prof_after = client_profile.load_profile("retail-co", root=clients_root)
    assert prof_after is not None and prof_after.pre_commercial_market == "eu"

    repeat_out = tmp_path / "repeat_out"
    res_repeat = subprocess.run([*base_cmd, "--out", str(repeat_out)], capture_output=True, text=True, check=False)
    assert res_repeat.returncode == 0, res_repeat.stderr
    assert (repeat_out / "commercial_plays.csv").exists()
