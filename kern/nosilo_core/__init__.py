"""nosilo_core — the domain-agnostic control plane every domain pack runs on.

This package is the part of Kern that is *not* about supply chain. It carries no
knowledge of EOQ, safety stock, replenishment or pricing, and it must stay that
way: it is the substrate a second domain pack (source-to-pay, order-to-cash,
customer operations) is meant to reuse without inheriting SCM.

What lives here, and why each piece is core rather than domain:

``guided``
    The never-unprotected contract. Every result is ``EXECUTED`` or carries an
    executable path (``OPTIONS`` / ``HANDOFF`` / ``ESCALATED``). Nothing about
    that shape is supply-chain specific.
``governance_limits``
    Sociotechnical workflow guardrails: 5-rung deployment maturity caps,
    shift-only review load breaker (BetrVG §87), and EXPLOIT/RUN/SHAPE/ASSURE
    duty separation with bounded-TTL human intervention locks.
``escalation``
    Typed routes to the right human, built on ``guided``'s packets.
``writeback``
    The safe-staging write plane: dry-run changeset -> risk tier by
    reversibility -> signed, content-bound approval -> idempotent apply ->
    auditable rollback. A connector to *any* system of record implements the
    same surface.
``writeback_store``
    Durable audit/idempotency ledger for the above.
``edge_policy``
    Which staged changes may be applied without a per-change signature: a
    charter signed by a named executive, per-field tolerance bands its owner
    calibrates (tighten freely, loosen with their signature, never past the
    charter), and an ``evaluate`` that fails closed. Unconfigured (no policy
    file) it changes nothing for existing callers.
``egress_gate``
    Deterministic outbound LLM egress guardrail: inspects prompts, nested JSON,
    Base64 layers, and attachments against sensitivity policies (credentials,
    private vault, supplier pricing, PII, unverified binaries), redacts or
    blocks before network transport, and seals zero-leak ``event-envelope/1``
    audit records.
``registry``
    The ``prepare -> run -> qa -> deliver`` tool contract and the registry that
    drives it, including the "QA fails => no deliverable" veto.
``types``
    ``JobRequest`` / ``JobResult`` and the status vocabulary shared by every
    tool in every domain.
``llm``
    The ``LLMProvider`` protocol plus a rules-only fallback, so a domain pack
    never imports a vendor SDK directly. This is the seat a multi-model router
    takes later.
``quarantine``
    CaMeL-style P-LLM / Q-LLM quarantine boundary: sanitizes untrusted text and
    extracted payloads, enforces schema allowlists, and wraps outputs in taint.
``taint``
    Information Flow Control (IFC) taint lattice, provenance records, explicit
    promotion gates, and fail-closed wrappers blocking implicit coercion.
``access``
    Identity and policy: who is acting, a capability algebra that can only
    narrow authority, per-field sensitivity classification, and the decision
    point that ties them together. Unconfigured it permits everything, so it
    lands without changing any existing caller.
``approver_keys``
    Per-approver Ed25519 public-key registry (``LINCHPIN_APPROVER_KEYS``),
    with small-order point rejection and atomic all-or-nothing loading.
``entities``
    Canonical entities: stable identity, per-field provenance, bitemporal
    history, and cross-references to source-system ids. The core stores them
    without knowing what any of them mean - entity types are declared by the
    domain (``src/entities.py`` for the supply-chain ones).

``sobre``
    Common event-envelope publisher (``event-envelope/1``): canonical JSON,
    hash chaining, and role/HMAC actor seals without personal names.
``state_machine``
    Declarative finite state machine kernel and JSON-safe lifecycle snapshots
    shared across control-plane gates and domain packs.
``tool_gate``
    Tripartite pre-tool authorization and precondition gate (``READY`` /
    ``WAITING`` / ``FORBIDDEN``) with monotonic capability non-expansion.

Dependency direction is one-way and enforced by
``tests/test_core_boundary.py``: ``nosilo_core`` may not import from ``src``,
``scm_agent``, ``jobs`` or ``webapp``. Domain packs depend on the core; the core
never depends on a domain. If a change here needs something from ``src``, that
is the signal the thing being added is domain logic and belongs in the domain
pack instead.

Imports inside this package are relative on purpose: the package is meant to be
liftable into its own distribution without editing a single import line.
"""

from . import (
    access,
    approver_keys,
    autonomy,
    bounded_loop,
    client_lessons,
    edge_policy,
    egress_gate,
    entities,
    escalation,
    governance_limits,
    guided,
    llm,
    quarantine,
    registry,
    sobre,
    state_machine,
    taint,
    tool_gate,
    types,
    writeback,
    writeback_store,
)

__all__ = [
    "access",
    "approver_keys",
    "autonomy",
    "bounded_loop",
    "client_lessons",
    "edge_policy",
    "egress_gate",
    "entities",
    "escalation",
    "governance_limits",
    "guided",
    "llm",
    "quarantine",
    "registry",
    "sobre",
    "state_machine",
    "taint",
    "tool_gate",
    "types",
    "writeback",
    "writeback_store",
]
