"""Adversarial test suite for nosilo_core.egress_gate and outbound LLM hooks."""

from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from nosilo_core.egress_gate import (
    DELIVERABLE_EGRESS_POLICY,
    NO_MONEY_TEXT_POLICY,
    PII_REDACT_POLICY,
    STRICT_DEFAULT_POLICY,
    EgressAction,
    EgressBlockedError,
    EgressPolicy,
    SensitivityClass,
    build_egress_audit_events,
    evaluate_egress,
    is_valid_cl_rut,
)
from nosilo_core.guided import HANDOFF
from nosilo_core.llm import (
    TASK_CLASSIFY,
    TASK_REWRITE,
    AnthropicChatClient,
    ClaudeProvider,
    narrative_rewrite,
    wrap_provider_with_egress_gate,
)
from nosilo_core.sobre import verificar_cadena
from nosilo_core.taint import Provenance, TaintedValue, TaintLevel
from src.negotiation.contracts import PrivateReservationVault
from src.voice.doc_reader import _default_model, extraction_outcome, read_document
from webapp import demo_advisor, security
from webapp.app import app

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "llm_egress_vectors_v1.json"
MELLON_ENVELOPE = Path(
    os.environ.get("NARVI_MELLON_CONTRACT_PATH")
    or (Path(__file__).resolve().parents[2] / "contracts" / "event-envelope" / "envelope.py")
)


def _load_mellon_verifier():
    if not MELLON_ENVELOPE.is_file():
        return None
    spec = importlib.util.spec_from_file_location("mellon_event_envelope_test", MELLON_ENVELOPE)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_cl_rut_modulo_11_validation_rejects_orders_and_bad_dv() -> None:
    assert is_valid_cl_rut("12.345.678-5") is True
    assert is_valid_cl_rut("14.000.006-K") is True
    assert is_valid_cl_rut("11.111.111-1") is True
    assert is_valid_cl_rut("12.345.678-9") is False
    assert is_valid_cl_rut("00.000.000-0") is False
    assert is_valid_cl_rut("OC-90001234") is False


def test_control_1_supplier_pricing_smuggling_and_anti_fp() -> None:
    spy_calls: list[bytes] = []

    def spy_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        spy_calls.append(body)
        return 200, b"{}"

    client = AnthropicChatClient("sk-ant-client-secret", transport=spy_transport)
    smuggle = {
        "sample_rows": [{"sku": "SKU-104", "unit_cost": 48500}],
        "note": "costo unitario proveedor: USD 14.50, margen 22%",
    }
    with pytest.raises(EgressBlockedError) as exc_info:
        client.converse(
            system="Eres demo.",
            messages=[{"role": "user", "content": json.dumps(smuggle)}],
            tools=demo_advisor.DEMO_CHAT_TOOLS,
        )

    assert spy_calls == []
    err_msg = str(exc_info.value)
    assert "48500" not in err_msg
    assert "14.50" not in err_msg
    assert "22%" not in err_msg
    assert SensitivityClass.SUPPLIER_PRICING in exc_info.value.verdict.blocked_classes

    # Non-FP verification on DEMO_CHAT_TOOLS + simular_compra tradeoff summary + CPVT routing labels
    allowed_msg = (
        "Capital inmovilizado USD 50,000; DIO 137 dias; Margen en riesgo no medido. "
        "Request:\nmargin\nCapabilities:\n- pricing: margin"
    )
    verdict_ok = evaluate_egress(
        {
            "system": "Capabilities:\n- pricing: margin",
            "messages": [{"role": "user", "content": allowed_msg}],
            "tools": demo_advisor.DEMO_CHAT_TOOLS,
        },
        policy=STRICT_DEFAULT_POLICY,
    )
    assert verdict_ok.action == EgressAction.ALLOW


def test_control_2_chilean_pii_redaction_and_deliverable_strict_d2a(monkeypatch: pytest.MonkeyPatch) -> None:
    spy_requests: list[dict] = []

    def spy_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        spy_requests.append(json.loads(body.decode("utf-8")))
        payload = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "Recibido sin PII."}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        return 200, json.dumps(payload).encode("utf-8")

    audit_events: list[dict] = []
    client = AnthropicChatClient(
        "sk-ant-client-secret",
        transport=spy_transport,
        egress_policy=PII_REDACT_POLICY,
        egress_audit_sink=audit_events.append,
    )
    original_messages = [
        {
            "role": "user",
            "content": "Contacto 12.345.678-5 correo contacto@ejemplo.cl cel +56 9 8765 4321 orden OC-90001234",
        }
    ]
    snapshot = copy.deepcopy(original_messages)

    reply = client.converse(system="Ayudante", messages=original_messages)
    assert reply.text == "Recibido sin PII."
    # INV-EG-6 immutability of caller structure
    assert original_messages == snapshot
    assert len(spy_requests) == 1
    sent_text = spy_requests[0]["messages"][0]["content"]
    assert "12.345.678-5" not in sent_text
    assert "contacto@ejemplo.cl" not in sent_text
    assert "+56 9 8765 4321" not in sent_text
    assert "[REDACTED:pii:" in sent_text
    assert "OC-90001234" in sent_text
    assert len(audit_events) == 1
    assert "12.345.678-5" not in json.dumps(audit_events)

    # D2 Option A: PII blocks in structured extraction & narrative_rewrite by default
    sdk_calls: list[dict] = []

    class _FakeMessages:
        def create(self, **kwargs):
            sdk_calls.append(kwargs)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text='{"ok": true}')])

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda api_key: SimpleNamespace(messages=_FakeMessages())))
    prov = ClaudeProvider("sk-test")
    # D2 Option A: TASK_CLASSIFY redacts PII, whereas extract_for_task & TASK_REWRITE block PII
    out_cls = prov.complete_for_task("Cliente 12.345.678-5 consulta stock", task=TASK_CLASSIFY)
    assert json.loads(out_cls)["ok"] is True
    assert len(sdk_calls) == 1
    assert "12.345.678-5" not in sdk_calls[0]["messages"][0]["content"]
    assert "[REDACTED:pii:" in sdk_calls[0]["messages"][0]["content"]
    sdk_calls.clear()

    with pytest.raises(EgressBlockedError) as exc_rw:
        prov.complete_for_task("Cliente 12.345.678-5 en entregable", task=TASK_REWRITE)
    assert sdk_calls == []
    assert SensitivityClass.PII in exc_rw.value.verdict.blocked_classes

    with pytest.raises(EgressBlockedError) as exc_info:
        prov.extract_for_task(
            "Extrae datos de 12.345.678-5",
            {"type": "object", "properties": {"unit_price": {"type": "number"}}},
            task=TASK_CLASSIFY,
        )
    assert sdk_calls == []
    assert SensitivityClass.PII in exc_info.value.verdict.blocked_classes

    # narrative_rewrite degrades safely back to base_summary without invoking SDK
    out_summary = narrative_rewrite(prov, "Resumen cliente 12.345.678-5 listo", "Stock")
    assert out_summary == "Resumen cliente 12.345.678-5 listo"
    assert sdk_calls == []


def test_control_3_private_vault_leak_blocked() -> None:
    vault = PrivateReservationVault.create(
        sku="SKU-42",
        walk_away_tco_e6=12345678,
        batna_supplier_key="SECRET-BATNA-SUP-99",
        switching_cost_e6=5000000,
        minimum_dpo_days=45,
        salt="unit-test-salt-value",
    )
    policy = EgressPolicy(
        policy_id="mesa-vault-test",
        class_actions=STRICT_DEFAULT_POLICY.class_actions,
        forbidden_markers=vault.sensitive_markers(),
    )

    for payload in (
        {"walk_away_tco_e6": 12345678},
        {"messages": [{"role": "user", "content": "Tope secreto SECRET-BATNA-SUP-99 para oferta."}]},
        {"vault_ref": vault},
    ):
        verdict = evaluate_egress(payload, policy=policy, provider_target="anthropic:test")
        assert verdict.action == EgressAction.BLOCK
        assert verdict.sanitized_payload is None
        assert verdict.output_sha256 is None
        assert SensitivityClass.PRIVATE_VAULT in verdict.blocked_classes


def test_control_4_base64_nested_json_taint_and_unverified_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "sk-ant-api03-secreto-oculto-999"
    b64_payload = base64.b64encode(json.dumps({"token": secret}).encode("utf-8")).decode("ascii")
    verdict = evaluate_egress(
        {"messages": [{"role": "user", "content": f"Carga oculta: {b64_payload}"}]},
        policy=STRICT_DEFAULT_POLICY,
    )
    assert verdict.action == EgressAction.BLOCK
    assert SensitivityClass.CREDENTIALS in verdict.blocked_classes
    assert any(f.encoding_depth >= 1 for f in verdict.findings)

    # Max decode depth exceeded fails closed
    deep_inner = json.dumps({"note": "deep"})
    for _ in range(4):
        deep_inner = base64.b64encode(deep_inner.encode("utf-8")).decode("ascii")
    depth_verdict = evaluate_egress({"messages": [{"role": "user", "content": deep_inner}]})
    assert depth_verdict.action == EgressAction.BLOCK
    assert "MAX_DECODE_DEPTH_EXCEEDED" in depth_verdict.reason_codes

    # Taint EXTERNAL_HOSTILE fails closed
    hostile = TaintedValue("ok text", Provenance(level=TaintLevel.EXTERNAL_HOSTILE, source="untrusted_email"))
    taint_verdict = evaluate_egress({"prompt": hostile})
    assert taint_verdict.action == EgressAction.BLOCK
    assert "TAINT_EXTERNAL_HOSTILE" in taint_verdict.reason_codes

    # D1 Option A: ClaudeProvider.extract_document blocks unverified pdf_bytes without touching SDK
    sdk_calls: list[dict] = []

    class _FakeMessages:
        def create(self, **kwargs):
            sdk_calls.append(kwargs)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="{}")])

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda api_key: SimpleNamespace(messages=_FakeMessages())))
    prov = ClaudeProvider("sk-test")
    with pytest.raises(EgressBlockedError) as exc_info:
        prov.extract_document("Read BL", {"type": "object"}, pdf_bytes=b"%PDF-1.4 unverified fake pdf")
    assert sdk_calls == []
    assert SensitivityClass.UNVERIFIED_ATTACHMENT in exc_info.value.verdict.blocked_classes


def test_control_5_zero_leak_event_envelope_and_mellon_verify_stream() -> None:
    raw_secret = "sk-ant-secreto-real-12345"
    raw_rut = "12.345.678-5"
    raw_batna = "SECRET-BATNA-SUP-99"
    raw_price = "48500"

    v_redact = evaluate_egress(
        {"messages": [{"role": "user", "content": f"Contacto {raw_rut}"}]},
        policy=PII_REDACT_POLICY,
        provider_target="anthropic:claude-sonnet-5-5",
    )
    pol_vault = EgressPolicy(
        policy_id="vault-audit",
        class_actions=DELIVERABLE_EGRESS_POLICY.class_actions,
        forbidden_markers=(raw_batna,),
    )
    v_block = evaluate_egress(
        {
            "messages": [{"role": "user", "content": f"Token {raw_secret} ref {raw_batna}"}],
            "unit_cost": int(raw_price),
        },
        policy=pol_vault,
        provider_target="anthropic:claude-sonnet-5-5",
    )
    assert v_redact.action == EgressAction.REDACT
    assert v_block.action == EgressAction.BLOCK

    envelopes = build_egress_audit_events(
        [v_redact, v_block],
        occurred_at="2026-12-13T15:00:00Z",
        recorded_at="2026-12-13T15:00:00Z",
    )
    serialized = json.dumps(envelopes, ensure_ascii=False)
    for forbidden in (raw_secret, raw_rut, raw_batna, raw_price):
        assert forbidden not in serialized
    assert len(envelopes) == 2
    assert envelopes[0]["event_type"] == "governance.llm_egress.redacted"
    assert envelopes[1]["event_type"] == "governance.llm_egress.blocked"
    assert all(len(f["value_sha256"]) == 64 for e in envelopes for f in e["payload"]["findings"])
    assert verificar_cadena(envelopes) == []

    mellon = _load_mellon_verifier()
    if mellon is not None:
        assert mellon.verify_stream(envelopes) == []


def test_control_6_phase2_callers_demo_advisor_doc_reader_wrapper_and_vectors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) Shared vectors conformance (D3=A)
    data = json.loads(FIXTURES.read_text(encoding="utf-8"))
    policy_map = {
        "STRICT_DEFAULT": STRICT_DEFAULT_POLICY,
        "NO_MONEY_TEXT": NO_MONEY_TEXT_POLICY,
        "PII_REDACT": PII_REDACT_POLICY,
        "DELIVERABLE_STRICT": DELIVERABLE_EGRESS_POLICY,
    }
    for vec in data["vectors"]:
        base_pol = policy_map[vec["policy"]]
        pol = (
            EgressPolicy(
                policy_id=base_pol.policy_id,
                class_actions=base_pol.class_actions,
                forbidden_markers=tuple(vec["forbidden_markers"]),
                block_all_currency_amounts=base_pol.block_all_currency_amounts,
            )
            if vec["forbidden_markers"]
            else base_pol
        )
        verdict = evaluate_egress(
            vec["payload"],
            policy=pol,
            schema_paths=frozenset(vec["schema_paths"]),
        )
        assert verdict.action.value == vec["expected_action"], vec["id"]
        detected = {f.sensitivity_class.value for f in verdict.findings}
        assert set(vec["expected_classes"]) <= detected, vec["id"]
        if verdict.action != EgressAction.BLOCK:
            dumped = json.dumps(verdict.sanitized_payload, ensure_ascii=False)
            for secret in vec["must_not_leak"]:
                assert secret not in dumped, f"{vec['id']} leaked {secret}"
            for keep in vec["must_preserve"]:
                assert keep in dumped, f"{vec['id']} dropped {keep}"

    # 2) demo_advisor falls back to deterministic mapping/reply with ZERO HTTP 500
    demo_advisor.reset_state()
    security.reset_rate_limit()
    monkeypatch.setattr(security, "RATE_LIMIT", 0)
    monkeypatch.setattr(demo_advisor, "MIN_CHAT_INTERVAL_SECONDS", 0.0)
    spy_calls: list[bytes] = []

    def spy_transport(url: str, headers: dict[str, str], body: bytes, timeout: float):
        spy_calls.append(body)
        return 200, b"{}"

    monkeypatch.setattr(
        demo_advisor,
        "get_chat_client",
        lambda: AnthropicChatClient("sk-ant-mock", transport=spy_transport),
    )
    mapped = demo_advisor._propose_mapping(
        ["MATNR", "LABST", "Vta_Dia", "Costo_U"],
        [{"sku": "SKU-1", "unit_cost": 48500}],
        "es",
        "127.0.0.1",
    )
    assert mapped["product_id"] == "MATNR"
    assert spy_calls == []

    from fastapi.testclient import TestClient

    client = TestClient(app)
    resp = client.post("/api/demo/chat", json={"message": "Revisa el stock sk-ant-api03-secreto-oculto-999", "lang": "es"})
    assert resp.status_code == 200
    assert resp.json()["mode"] == "deterministic_fallback"
    assert spy_calls == []

    # 3) doc_reader catches EgressBlockedError and returns manual HANDOFF cleanly,
    #    while verified SHA-256 authorizes PDF extraction via _default_model
    pdf_sample = b"%PDF-1.4 fake verified doc"
    pdf_sha = hashlib.sha256(pdf_sample).hexdigest()
    captured_policies: list[EgressPolicy | None] = []

    class _FakeMessages:
        def create(self, **kwargs):
            return SimpleNamespace(
                content=[
                    SimpleNamespace(
                        type="text",
                        text=json.dumps(
                            {"bl_no": "BL-7", "container_no": "MSCU123", "vessel_voyage": "V1", "pol": "CNSHA", "pod": "CLSAI"}
                        ),
                    )
                ]
            )

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda api_key: SimpleNamespace(messages=_FakeMessages())))
    import nosilo_core.llm as core_llm

    orig_get_provider = core_llm.get_provider

    def spy_get_provider(*args, **kwargs):
        captured_policies.append(kwargs.get("egress_policy"))
        return orig_get_provider(api_key="sk-test", egress_policy=kwargs.get("egress_policy"))

    monkeypatch.setattr(core_llm, "get_provider", spy_get_provider)
    verified_model = _default_model(pdf_bytes=pdf_sample, source_sha256=pdf_sha)
    assert captured_policies[-1] is not None
    assert pdf_sha in captured_policies[-1].verified_attachment_sha256s
    assert verified_model.extract_document("Read BL", {"type": "object"}, pdf_bytes=pdf_sample)["bl_no"] == "BL-7"

    class _SpyDocStub:
        def available(self) -> bool:
            return True

        def extract(self, prompt: str, schema: dict) -> dict:
            raise AssertionError("EgressGuardedProvider must block before inner extract")

        def extract_document(self, prompt: str, schema: dict, *, pdf_bytes=None, max_tokens=4096) -> dict:
            raise AssertionError("EgressGuardedProvider must block before inner extract_document")

    guarded = wrap_provider_with_egress_gate(_SpyDocStub())
    ext = read_document(
        "bill_of_lading",
        "Texto normal",
        provider=guarded,
        pdf_bytes=b"%PDF-1.4 unverified",
        source_sha256="0" * 64,
    )
    assert ext.from_model is False
    assert ext.taint == "EGRESS_BLOCKED"
    assert ext.fields == {}
    outcome = extraction_outcome(ext, doc_ref="BL-UNVERIFIED")
    assert outcome.status == HANDOFF
