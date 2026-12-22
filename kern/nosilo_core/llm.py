"""Pluggable LLM layer. Claude when a key is available; an inert rules fallback
otherwise. The deterministic core never requires a provider."""

from __future__ import annotations

import base64
import json
import logging
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .egress_gate import (
    DELIVERABLE_EGRESS_POLICY,
    STRICT_DEFAULT_POLICY,
    EgressAction,
    EgressBlockedError,
    EgressPolicy,
    EgressVerdict,
    build_egress_audit_events,
    evaluate_egress,
)

DEFAULT_MODEL = "claude-opus-4-8"
DEMO_CHAT_MODEL = "claude-sonnet-5-5"
DEMO_CHAT_EFFORT = "low"
FAST_MODEL = DEMO_CHAT_MODEL
VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})

TASK_CLASSIFY = "classify"
TASK_REWRITE = "rewrite"
TASK_EXTRACT = "extract"
TASK_DEEP = "deep"
VALID_TASK_TIERS = frozenset({TASK_CLASSIFY, TASK_REWRITE, TASK_EXTRACT, TASK_DEEP})

#: US$ por millon de tokens: (input, output, cache_read); cache_write = 1.25 * input.
MODEL_PRICING_USD_PER_MTOK: dict[str, tuple[float, float, float]] = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-haiku-4-5": (1.00, 5.00, 0.10),
}
UNKNOWN_MODEL_PRICING: tuple[float, float, float] = (10.00, 50.00, 1.00)

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"

logger = logging.getLogger(__name__)

_LANG_NAMES = {"es": "Spanish", "en": "English"}


class LLMTransportError(RuntimeError):
    """Raised when the Anthropic Messages HTTP transport fails or returns invalid data."""


@dataclass(frozen=True)
class ToolCall:
    """One tool_use block requested by Claude."""

    id: str
    name: str
    input: dict


@dataclass(frozen=True)
class ChatReply:
    """Parsed Anthropic Messages API reply including usage metrics."""

    text: str
    tool_calls: tuple[ToolCall, ...]
    stop_reason: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int


TransportFn = Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]]


def _urllib_post(url: str, headers: dict[str, str], body: bytes, timeout: float) -> tuple[int, bytes]:
    """Perform an HTTPS POST using stdlib urllib without exposing credentials."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)), resp.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            err_json = json.loads(exc.read().decode("utf-8", errors="replace"))
            err_obj = err_json.get("error") if isinstance(err_json, dict) else None
            if isinstance(err_obj, dict) and err_obj.get("type"):
                detail = f" ({err_obj['type']})"
        except Exception:
            detail = ""
        raise LLMTransportError(f"Anthropic API returned HTTP {exc.code}{detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LLMTransportError(f"Anthropic API transport error: {type(exc).__name__}") from None


def _parse_chat_reply(raw_bytes: bytes) -> ChatReply:
    """Decode Anthropic Messages JSON response into ChatReply."""
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LLMTransportError("Anthropic API returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise LLMTransportError("Anthropic API returned non-object JSON")
    texts: list[str] = []
    calls: list[ToolCall] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            texts.append(str(block.get("text", "")))
        elif btype == "tool_use":
            calls.append(
                ToolCall(
                    id=str(block.get("id", "")),
                    name=str(block.get("name", "")),
                    input=dict(block.get("input") or {}),
                )
            )
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    return ChatReply(
        text="".join(texts).strip(),
        tool_calls=tuple(calls),
        stop_reason=str(data.get("stop_reason", "")),
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
        cache_creation_tokens=int(usage.get("cache_creation_input_tokens") or 0),
    )


def _emit_egress_audit(
    verdict: EgressVerdict,
    policy: EgressPolicy,
    audit_sink: Callable[[dict[str, Any]], None] | None,
) -> None:
    if audit_sink is None:
        return
    if verdict.action == EgressAction.ALLOW and not policy.emit_audit_on_allow:
        return
    try:
        for envelope in build_egress_audit_events([verdict]):
            audit_sink(envelope)
    except Exception:
        logger.debug("egress audit sink failed", exc_info=True)


def _enforce_provider_egress(
    *,
    prompt: str,
    system: str | None = None,
    schema: dict | None = None,
    pdf_bytes: bytes | None = None,
    policy: EgressPolicy,
    model_name: str,
    audit_sink: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[str, str | None]:
    payload: dict[str, Any] = {"prompt": prompt}
    if system is not None:
        payload["system"] = system
    if schema is not None:
        payload["schema"] = schema
    verdict = evaluate_egress(
        payload,
        policy=policy,
        provider_target=f"anthropic:{model_name}",
        pdf_bytes=pdf_bytes,
        schema_paths=frozenset({"schema"}),
    )
    _emit_egress_audit(verdict, policy, audit_sink)
    if verdict.action == EgressAction.BLOCK:
        raise EgressBlockedError(verdict)
    if verdict.action == EgressAction.REDACT and isinstance(verdict.sanitized_payload, dict):
        san_prompt = str(verdict.sanitized_payload.get("prompt", prompt))
        san_sys = verdict.sanitized_payload.get("system", system)
        return san_prompt, str(san_sys) if san_sys is not None else None
    return prompt, system


class AnthropicChatClient:
    """Stdlib HTTPS client for Anthropic Messages API with effort and prompt caching."""

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEMO_CHAT_MODEL,
        effort: str = DEMO_CHAT_EFFORT,
        timeout: float = 25.0,
        transport: TransportFn | None = None,
        egress_policy: EgressPolicy | None = None,
        egress_audit_sink: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        key = (api_key or "").strip()
        if not key:
            raise ValueError("api_key must not be empty")
        if effort not in VALID_EFFORTS:
            raise ValueError(f"invalid effort {effort!r}; expected one of {sorted(VALID_EFFORTS)}")
        self._api_key = key
        self._model = model
        self._effort = effort
        self._timeout = float(timeout)
        self._transport = transport or _urllib_post
        self._egress_policy = egress_policy
        self._egress_audit_sink = egress_audit_sink

    @property
    def model(self) -> str:
        return self._model

    @property
    def effort(self) -> str:
        return self._effort

    def _gate_payload(self, payload: dict, policy_override: EgressPolicy | None) -> dict:
        policy = policy_override or self._egress_policy or STRICT_DEFAULT_POLICY
        verdict = evaluate_egress(
            payload,
            policy=policy,
            provider_target=f"anthropic:{self._model}",
            schema_paths=frozenset({"tools"}),
        )
        _emit_egress_audit(verdict, policy, self._egress_audit_sink)
        if verdict.action == EgressAction.BLOCK:
            raise EgressBlockedError(verdict)
        if verdict.action == EgressAction.REDACT and isinstance(verdict.sanitized_payload, dict):
            return dict(verdict.sanitized_payload)
        return payload

    def converse(
        self,
        *,
        system: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        max_tokens: int = 500,
        effort: str | None = None,
        cache_system: bool = True,
        egress_policy: EgressPolicy | None = None,
    ) -> ChatReply:
        """Send a Messages request with adaptive thinking effort and optional tools."""
        eff = self._effort if effort is None else effort
        if eff not in VALID_EFFORTS:
            raise ValueError(f"invalid effort {eff!r}; expected one of {sorted(VALID_EFFORTS)}")
        system_block: str | list[dict] = (
            [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
            if cache_system
            else system
        )
        payload: dict = {
            "model": self._model,
            "max_tokens": min(max(int(max_tokens), 1), 700),
            "output_config": {"effort": eff},
            "system": system_block,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools
        gated_payload = self._gate_payload(payload, egress_policy)
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        body = json.dumps(gated_payload).encode("utf-8")
        try:
            status, raw = self._transport(ANTHROPIC_MESSAGES_URL, headers, body, self._timeout)
        except LLMTransportError:
            raise
        except Exception as exc:
            raise LLMTransportError(f"Anthropic transport failure: {type(exc).__name__}") from None
        if not 200 <= status < 300:
            raise LLMTransportError(f"Anthropic API returned HTTP {status}")
        return _parse_chat_reply(raw)


def get_chat_client(
    api_key: str | None = None,
    *,
    model: str | None = None,
    effort: str | None = None,
    transport: TransportFn | None = None,
    egress_policy: EgressPolicy | None = None,
    egress_audit_sink: Callable[[dict[str, Any]], None] | None = None,
) -> AnthropicChatClient | None:
    """Build an AnthropicChatClient when a key is present, else return None."""
    key = (api_key if api_key is not None else os.environ.get("ANTHROPIC_API_KEY", "")).strip()
    if not key:
        return None
    resolved_model = (model or os.environ.get("KERN_DEMO_CHAT_MODEL", "")).strip() or DEMO_CHAT_MODEL
    raw_effort = (effort or os.environ.get("KERN_DEMO_CHAT_EFFORT", "")).strip().lower() or DEMO_CHAT_EFFORT
    resolved_effort = raw_effort if raw_effort in VALID_EFFORTS else DEMO_CHAT_EFFORT
    return AnthropicChatClient(
        key,
        model=resolved_model,
        effort=resolved_effort,
        transport=transport,
        egress_policy=egress_policy,
        egress_audit_sink=egress_audit_sink,
    )


@runtime_checkable
class LLMProvider(Protocol):
    def available(self) -> bool: ...
    def complete(self, prompt: str) -> str: ...
    def extract(self, prompt: str, schema: dict) -> dict: ...


def parse_json_object(text: str) -> dict:
    """Return the first balanced top-level JSON object in `text`, or {}.

    Tolerant of code fences and surrounding prose — scans for the first '{'
    and matches braces (ignoring those inside strings)."""
    start = text.find("{")
    if start == -1:
        return {}
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    obj = json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    return {}
                return obj if isinstance(obj, dict) else {}
    return {}


class RulesFallback:
    """Always-available no-op provider. `available()` is False so callers take
    the deterministic path."""

    def available(self) -> bool:
        return False

    def complete(self, prompt: str) -> str:
        return ""

    def extract(self, prompt: str, schema: dict) -> dict:
        return {}

    def extract_document(
        self,
        prompt: str,
        schema: dict,
        *,
        pdf_bytes: bytes | None = None,
        max_tokens: int = 4096,
    ) -> dict:
        return {}


def estimate_call_cost_usd(
    model: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_creation_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> float:
    """Estimate USD cost for one Anthropic call including ephemeral cache rates."""
    inp, out, cache_read = MODEL_PRICING_USD_PER_MTOK.get(model, UNKNOWN_MODEL_PRICING)
    return (
        max(0, int(input_tokens)) * inp
        + max(0, int(cache_creation_tokens)) * inp * 1.25
        + max(0, int(cache_read_tokens)) * cache_read
        + max(0, int(output_tokens)) * out
    ) / 1_000_000.0


@dataclass(frozen=True)
class RouteTarget:
    """Deterministic model/effort/cache configuration for one LLM task tier."""

    model: str
    effort: str
    max_tokens: int
    cache_system: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("RouteTarget.model must be a non-empty string")
        if self.effort not in VALID_EFFORTS:
            raise ValueError(f"invalid effort {self.effort!r}; expected one of {sorted(VALID_EFFORTS)}")
        if isinstance(self.max_tokens, bool) or not isinstance(self.max_tokens, int) or self.max_tokens < 1:
            raise ValueError(f"RouteTarget.max_tokens must be int >= 1, got {self.max_tokens!r}")


@dataclass(frozen=True)
class ModelRoutingPolicy:
    """Deterministic task-to-model routing policy (CPVT routing)."""

    classify: RouteTarget = RouteTarget(model=FAST_MODEL, effort="low", max_tokens=128, cache_system=True)
    rewrite: RouteTarget = RouteTarget(model=FAST_MODEL, effort="low", max_tokens=256, cache_system=True)
    extract: RouteTarget = RouteTarget(model=DEFAULT_MODEL, effort="medium", max_tokens=1024, cache_system=True)
    deep: RouteTarget = RouteTarget(model=DEFAULT_MODEL, effort="high", max_tokens=4096, cache_system=True)

    def resolve(self, task: str) -> RouteTarget:
        """Return the RouteTarget for a valid task tier."""
        if task not in VALID_TASK_TIERS:
            raise ValueError(f"Unknown routing task {task!r}; expected one of {sorted(VALID_TASK_TIERS)}")
        return getattr(self, task)


def default_routing_policy() -> ModelRoutingPolicy:
    """Build default deterministic CPVT routing policy with optional env model overrides."""
    fast_model = os.environ.get("KERN_LLM_FAST_MODEL", "").strip() or FAST_MODEL
    deep_model = os.environ.get("KERN_LLM_MODEL", "").strip() or DEFAULT_MODEL
    return ModelRoutingPolicy(
        classify=RouteTarget(model=fast_model, effort="low", max_tokens=128, cache_system=True),
        rewrite=RouteTarget(model=fast_model, effort="low", max_tokens=256, cache_system=True),
        extract=RouteTarget(model=deep_model, effort="medium", max_tokens=1024, cache_system=True),
        deep=RouteTarget(model=deep_model, effort="high", max_tokens=4096, cache_system=True),
    )


class ClaudeProvider:
    """Anthropic-backed provider with deterministic task-tier routing.

    Imports the SDK lazily on first network use.
    """

    def __init__(
        self,
        api_key: str,
        model: str | None = None,
        *,
        routing_policy: ModelRoutingPolicy | None = None,
        egress_policy: EgressPolicy | None = None,
        egress_audit_sink: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = (model or "").strip() or DEFAULT_MODEL
        self._explicit_model = model is not None and bool(model.strip()) and routing_policy is None
        self._routing_policy = routing_policy or default_routing_policy()
        self._egress_policy = egress_policy
        self._egress_audit_sink = egress_audit_sink
        self._client = None

    def available(self) -> bool:
        return True

    def route_for_task(self, task: str) -> RouteTarget:
        """Resolve the model/effort/cache configuration for ``task``."""
        target = self._routing_policy.resolve(task)
        if self._explicit_model:
            return RouteTarget(
                model=self._model,
                effort=target.effort,
                max_tokens=target.max_tokens,
                cache_system=target.cache_system,
            )
        return target

    def _ensure_client(self):
        if self._client is None:
            import anthropic  # lazy: optional dependency

            self._client = anthropic.Anthropic(api_key=self._api_key)
        return self._client

    def _send_complete(self, prompt: str) -> str:
        client = self._ensure_client()
        msg = client.messages.create(
            model=self._model,
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        return "".join(
            block.text for block in msg.content if getattr(block, "type", None) == "text"
        )

    def _send_complete_for_task(self, prompt: str, *, target: RouteTarget, system: str | None) -> str:
        client = self._ensure_client()
        kwargs: dict = {
            "model": target.model,
            "max_tokens": target.max_tokens,
            "output_config": {"effort": target.effort},
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            kwargs["system"] = (
                [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
                if target.cache_system
                else system
            )
        msg = client.messages.create(**kwargs)
        return "".join(
            block.text for block in msg.content if getattr(block, "type", None) == "text"
        )

    def complete(self, prompt: str) -> str:
        clean_prompt, _ = _enforce_provider_egress(
            prompt=prompt,
            policy=self._egress_policy or STRICT_DEFAULT_POLICY,
            model_name=self._model,
            audit_sink=self._egress_audit_sink,
        )
        return self._send_complete(clean_prompt)

    def complete_for_task(self, prompt: str, *, task: str, system: str | None = None) -> str:
        """Complete ``prompt`` using the deterministic CPVT tier for ``task``."""
        target = self.route_for_task(task)
        default_pol = DELIVERABLE_EGRESS_POLICY if task == TASK_REWRITE else STRICT_DEFAULT_POLICY
        clean_prompt, clean_sys = _enforce_provider_egress(
            prompt=prompt,
            system=system,
            policy=self._egress_policy or default_pol,
            model_name=target.model,
            audit_sink=self._egress_audit_sink,
        )
        return self._send_complete_for_task(clean_prompt, target=target, system=clean_sys)

    def extract(self, prompt: str, schema: dict) -> dict:
        clean_prompt, _ = _enforce_provider_egress(
            prompt=prompt,
            schema=schema,
            policy=self._egress_policy or DELIVERABLE_EGRESS_POLICY,
            model_name=self._model,
            audit_sink=self._egress_audit_sink,
        )
        instruction = (
            f"{clean_prompt}\n\nRespond with ONLY a single JSON object matching this schema "
            f"(no prose, no code fence):\n{json.dumps(schema)}"
        )
        return parse_json_object(self._send_complete(instruction))

    def extract_for_task(
        self,
        prompt: str,
        schema: dict,
        *,
        task: str,
        system: str | None = None,
    ) -> dict:
        """Structured JSON extraction routed via the deterministic tier for ``task``."""
        target = self.route_for_task(task)
        clean_prompt, clean_sys = _enforce_provider_egress(
            prompt=prompt,
            system=system,
            schema=schema,
            policy=self._egress_policy or DELIVERABLE_EGRESS_POLICY,
            model_name=target.model,
            audit_sink=self._egress_audit_sink,
        )
        instruction = (
            f"{clean_prompt}\n\nRespond with ONLY a single JSON object matching this schema "
            f"(no prose, no code fence):\n{json.dumps(schema)}"
        )
        return parse_json_object(self._send_complete_for_task(instruction, target=target, system=clean_sys))

    def extract_document(
        self,
        prompt: str,
        schema: dict,
        *,
        pdf_bytes: bytes | None = None,
        max_tokens: int = 4096,
    ) -> dict:
        """Structured extraction with optional native PDF document block and larger token budget."""
        clean_prompt, _ = _enforce_provider_egress(
            prompt=prompt,
            schema=schema,
            pdf_bytes=pdf_bytes,
            policy=self._egress_policy or STRICT_DEFAULT_POLICY,
            model_name=self._model,
            audit_sink=self._egress_audit_sink,
        )
        instruction = (
            f"{clean_prompt}\n\nRespond with ONLY a single JSON object matching this schema "
            f"(no prose, no code fence):\n{json.dumps(schema)}"
        )
        content: list[dict] | str
        if pdf_bytes is not None:
            encoded = base64.standard_b64encode(pdf_bytes).decode("ascii")
            content = [
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": encoded,
                    },
                },
                {"type": "text", "text": instruction},
            ]
        else:
            content = instruction

        client = self._ensure_client()
        msg = client.messages.create(
            model=self._model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": content}],
        )
        text = "".join(
            block.text for block in msg.content if getattr(block, "type", None) == "text"
        )
        return parse_json_object(text)


class EgressGuardedProvider:
    """Wrap any ``LLMProvider`` instance with deterministic outbound egress gating."""

    def __init__(
        self,
        provider: Any,
        *,
        policy: EgressPolicy | None = None,
        audit_sink: Callable[[dict[str, Any]], None] | None = None,
        model_name: str = DEFAULT_MODEL,
    ) -> None:
        self._inner = provider
        self._policy = policy
        self._audit_sink = audit_sink
        self._model_name = model_name

    def available(self) -> bool:
        return bool(self._inner.available())

    def complete(self, prompt: str) -> str:
        clean_prompt, _ = _enforce_provider_egress(
            prompt=prompt,
            policy=self._policy or STRICT_DEFAULT_POLICY,
            model_name=self._model_name,
            audit_sink=self._audit_sink,
        )
        return str(self._inner.complete(clean_prompt))

    def complete_for_task(self, prompt: str, *, task: str, system: str | None = None) -> str:
        default_pol = DELIVERABLE_EGRESS_POLICY if task == TASK_REWRITE else STRICT_DEFAULT_POLICY
        clean_prompt, clean_sys = _enforce_provider_egress(
            prompt=prompt,
            system=system,
            policy=self._policy or default_pol,
            model_name=self._model_name,
            audit_sink=self._audit_sink,
        )
        fn = getattr(self._inner, "complete_for_task", None)
        if callable(fn):
            return str(fn(clean_prompt, task=task, system=clean_sys))
        combined = f"{clean_sys}\n\n{clean_prompt}" if clean_sys else clean_prompt
        return str(self._inner.complete(combined))

    def extract(self, prompt: str, schema: dict) -> dict:
        clean_prompt, _ = _enforce_provider_egress(
            prompt=prompt,
            schema=schema,
            policy=self._policy or DELIVERABLE_EGRESS_POLICY,
            model_name=self._model_name,
            audit_sink=self._audit_sink,
        )
        res = self._inner.extract(clean_prompt, schema)
        return res if isinstance(res, dict) else {}

    def extract_for_task(
        self,
        prompt: str,
        schema: dict,
        *,
        task: str,
        system: str | None = None,
    ) -> dict:
        clean_prompt, clean_sys = _enforce_provider_egress(
            prompt=prompt,
            system=system,
            schema=schema,
            policy=self._policy or DELIVERABLE_EGRESS_POLICY,
            model_name=self._model_name,
            audit_sink=self._audit_sink,
        )
        fn = getattr(self._inner, "extract_for_task", None)
        if callable(fn):
            res = fn(clean_prompt, schema, task=task, system=clean_sys)
            return res if isinstance(res, dict) else {}
        combined = f"{clean_sys}\n\n{clean_prompt}" if clean_sys else clean_prompt
        res = self._inner.extract(combined, schema)
        return res if isinstance(res, dict) else {}

    def extract_document(
        self,
        prompt: str,
        schema: dict,
        *,
        pdf_bytes: bytes | None = None,
        max_tokens: int = 4096,
    ) -> dict:
        clean_prompt, _ = _enforce_provider_egress(
            prompt=prompt,
            schema=schema,
            pdf_bytes=pdf_bytes,
            policy=self._policy or STRICT_DEFAULT_POLICY,
            model_name=self._model_name,
            audit_sink=self._audit_sink,
        )
        fn = getattr(self._inner, "extract_document", None)
        if callable(fn):
            res = fn(clean_prompt, schema, pdf_bytes=pdf_bytes, max_tokens=max_tokens)
            return res if isinstance(res, dict) else {}
        return self.extract(clean_prompt, schema)


def wrap_provider_with_egress_gate(
    provider: Any,
    *,
    policy: EgressPolicy | None = None,
    audit_sink: Callable[[dict[str, Any]], None] | None = None,
) -> EgressGuardedProvider:
    """Wrap an existing ``LLMProvider`` instance in an ``EgressGuardedProvider``."""
    if isinstance(provider, EgressGuardedProvider) and policy is None and audit_sink is None:
        return provider
    return EgressGuardedProvider(provider, policy=policy, audit_sink=audit_sink)


def get_provider(
    api_key: str | None = None,
    model: str | None = None,
    *,
    routing_policy: ModelRoutingPolicy | None = None,
    egress_policy: EgressPolicy | None = None,
    egress_audit_sink: Callable[[dict[str, Any]], None] | None = None,
) -> LLMProvider:
    """Factory: ClaudeProvider when a key + SDK are present, else RulesFallback."""
    key = api_key or os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return RulesFallback()
    try:
        import anthropic  # noqa: F401  (probe only)
    except ImportError:
        return RulesFallback()
    return ClaudeProvider(
        key,
        model=model,
        routing_policy=routing_policy,
        egress_policy=egress_policy,
        egress_audit_sink=egress_audit_sink,
    )


def complete_routed(
    provider: LLMProvider,
    prompt: str,
    *,
    task: str,
    system: str | None = None,
) -> str:
    """Dispatch to ``complete_for_task`` when available, keeping 3-method stubs intact."""
    routed_fn = getattr(provider, "complete_for_task", None)
    if callable(routed_fn):
        return str(routed_fn(prompt, task=task, system=system))
    combined = f"{system}\n\n{prompt}" if system else prompt
    return provider.complete(combined)


def extract_routed(
    provider: LLMProvider,
    prompt: str,
    schema: dict,
    *,
    task: str,
    system: str | None = None,
) -> dict:
    """Dispatch to ``extract_for_task`` when available, keeping 3-method stubs intact."""
    routed_fn = getattr(provider, "extract_for_task", None)
    if callable(routed_fn):
        res = routed_fn(prompt, schema, task=task, system=system)
        return res if isinstance(res, dict) else {}
    combined = f"{system}\n\n{prompt}" if system else prompt
    res = provider.extract(combined, schema)
    return res if isinstance(res, dict) else {}


def narrative_rewrite(
    provider: LLMProvider,
    base_summary: str,
    tool_title: str,
    *,
    lang: str | None = None,
    citations: Sequence[str] | None = None,
    persona: str = "",
) -> str:
    """Optional LLM polish of a tool's result summary, in the target language.

    Shared by the Orchestrator's single-tool path and the commercial-package
    runner (``scm_agent/packages.py``) - the only place ``lang`` reaches an
    LLM-generated narrative (see ``src/i18n.py`` for the static-label path
    used everywhere a provider is not configured). Always optional decoration
    over the engine's own deterministic summary: falls back to
    ``base_summary`` unchanged when no provider is available or the call
    fails, never load-bearing.

    ``lang=None`` (the default) omits the language clause entirely, producing
    the exact prompt wording this function had before it grew a ``lang``
    parameter -- required so the Orchestrator's existing production callers
    (``webapp/app.py``, ``webapp/mcp_server.py``, ``examples/run_agent.py``,
    none of which pass a language today) keep their current output language
    unchanged. Only callers that KNOW they want a specific language pass one
    explicitly -- the commercial-package runner does, via ``PackageSpec.lang``.
    """
    if not provider.available():
        return base_summary
    lang_clause = f" in {_LANG_NAMES.get(lang, _LANG_NAMES['es'])}" if lang else ""
    ground = ""
    if citations:
        ground = "\nGround it in these sources where relevant: " + "; ".join(citations)
    if persona:
        voice_clause = (f"{lang_clause}, in your voice" if lang_clause else " in your voice")
        instruction = (
            f"You are {persona}. Rewrite this {tool_title} result summary in one clear, "
            f"client-ready sentence{voice_clause}. Keep every number. "
            "Return only the sentence."
        )
    else:
        instruction = (
            f"Rewrite this {tool_title} result summary in one clear, client-ready sentence"
            f"{lang_clause}. Keep every number. Return only the sentence."
        )
    try:
        text = complete_routed(
            provider,
            f"{base_summary}{ground}",
            task=TASK_REWRITE,
            system=instruction,
        )
    except EgressBlockedError as exc:
        logger.warning(
            "narrative_rewrite egress blocked: policy=%s target=%s findings=%d",
            exc.verdict.policy_id,
            exc.verdict.provider_target,
            len(exc.verdict.findings),
        )
        return base_summary
    except Exception:
        logger.debug("narrative upgrade failed", exc_info=True)
        return base_summary
    return text.strip() or base_summary
