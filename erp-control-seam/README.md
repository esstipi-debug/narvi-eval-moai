# ERP Control Seam — a flexible/rigid boundary for Procure-to-Pay

Standalone Python reference implementation of a deterministic control seam for one critical flow:

> **Purchase order → physical receipt at the dock (103 / 105 / 124 / 555) → 3-way match → external general ledger**

It shows how a probabilistic extractor (LLM, OCR, speech) can be confined to proposing data, while money, physical stock, human authorization and parity with the external ledger are enforced by deterministic, cryptographically verified code.

This repository belongs to Narvi, the ecosystem; the seam is one of its products. See [ARCHITECTURE_MAP.md](../ARCHITECTURE_MAP.md) for the module overview and repository boundaries.

---

## Scope and honest limitations

**What this repository is.** A self-contained, executable reference, backed by SQLite (WAL), verified against a simulated external ledger (`SimulatedExternalERP`) with fault injection. It was hardened against a hostile audit of 27 findings; every finding and every control probe of that audit is reproduced in `tests/test_audit_regression_27.py`. Two independent reviews then read the hardened code cold; what they found is closed in `tests/test_post_review_hardening.py`.

**What it is not.** A production ERP deployment, a live warehouse integration, or evidence of field adoption.

**Connectors to real ledgers.** The core writes through one port, `adapters.port.ExternalLedgerPort`. Behind it sit the double and Level-1 connectors to Oracle NetSuite, Microsoft Dynamics 365 Business Central, Xero and QuickBooks Online (`adapters/live/`), plus Level-0 readers of their exports (`adapters/level0/`). Every connector was built from vendor documentation and tested against a fake server; none has run against a live tenant. What each one guarantees, and what it does not, is in [docs/ERP_CONNECTORS_MATRIX.md](docs/ERP_CONNECTORS_MATRIX.md), with sources in [docs/connectors/SOURCES.md](docs/connectors/SOURCES.md).

**Known limits, stated plainly:**

- The simulated ledger prices a line with the same rounding rule as the subledger (`line_amount_minor`), so reconciliation cannot surface rounding or tax differences a real ledger would have. The connectors report the ERP's own net, tax and gross; reconciliation compares the net under an explicit tolerance (exact by default) and freezes the tax the first time a bill is read as posted.
- No ERP behind a connector takes a fencing token. A request that already left can land after recovery gave it up: reconciliation reports it (`ORPHAN_GL_ENTRY`, `DUPLICATE_ORIGIN`) and locks the PO, and a bill the seam adopts beyond the received quantity locks it again (`ADOPTED_BEYOND_LIMITS`). It is detected, not prevented.
- Business Central, Xero and QuickBooks Online keep no field for the seam's origin, so their connectors find their writes by vendor and number. A live document under that key that cannot be the seam's write is refused before anything is sent (`DOC_NUMBER_TAKEN_IN_LEDGER`). After a lost answer, Business Central and QuickBooks cannot tell their own write from a document someone typed meanwhile under the same key, and take it for the write; its amounts are still reconciled.
- When a bill lands pending approval in the ERP (safe-staging) and a person rejects it there, the seam cannot mirror the rejection: the purchase order stays locked until the ledger is corrected, the same limit as a void.
- The connector's input tax is not checked against the vendor's invoice: the seam signs the net, and the tax is whatever the ERP computed.
- A bill that an accountant voids on purpose in the ledger cannot be mirrored in the subledger: the purchase order stays locked until the ledger is corrected.
- The Charter's hard cap (`max_loss_minor`) applies to each command. The rolling 24 h cumulative cap covers unattended (T1) commands only, so above it the pressure is toward splitting invoices that each need a human signature.
- A human approval lives at most 120 s. If it lapses before execution, the document must be staged again as a new revision (`revision_no`).
- A break-glass permit is single-use per site-node database: run one gateway database per site. All sites share one gateway key in this reference.
- There are no schema migrations: databases are created fresh.
- **What a compromised handheld can still do.** Scale readings, badges and carrier acknowledgements are asserted by the device. A device with the device key can book part of an expected delivery as scrap or as a return and so hide a shortage; it cannot exceed the expected quantity, invent a delivery, or learn the expected quantity by trying. The detective control is the SQL audit (segregation of duties between who counts and who removes).
- `VERIFIED_DOC` means *parsed without a model*, not *authenticated*: the XML parser does not verify who issued the document.
- A rubber-stamp alert takes autonomy away from draft POs; it does not stop an approver who keeps signing bills, which always need a human anyway.
- Reconciliation compares posted bills. A draft purchase order edited directly in the ledger is not seen.
- `rollback_draft` carries no signature of its own: the audit row records the reason, not who asked.
- Time is whatever the caller passes as `now_utc`, and a pressure reading is computed from the arrivals, exception rates, staff and ledger drift the caller reports: the integrity of the clock and of that telemetry is assumed, not enforced.
- Before pointing this at a real ledger, the boundary should be benchmarked offline on dirty third-party event logs to measure whether the exception pressure `B` stays below `0.80` under real document noise.
- `P2P_7` and `P2P_8` have run on test data only: no public purchase log carries agreed prices, so what share of a real log they mark is not known yet. They take the order line and the agreement to be in the same unit of measure. Quantity breaks are not read: in Business Central a price per minimum quantity is a second agreement in force and marks the line ambiguous, and in NetSuite a line is held to the contract's base rate, so a quantity discount the order should have had goes unseen. An agreement is judged on the order's date, even where NetSuite bases it on the expected receipt date.
- `P2P_9_APPROVAL_LATENCY` and `latency_cost.py` have run on synthetic fixtures and a seeded Net-30 placebo benchmark only; no real client workflow transition log has been tested yet. Both require explicit `step_class` and `calendar` columns, refusing naive timestamps (`TIMESTAMP_NAIVE`) and excluding `CONTRACTUAL_TERM` / `SYSTEM_PAUSE` rows so contractual terms are never misattributed as human approval queues.

---

## Architecture

```mermaid
flowchart LR
    subgraph Flex["Flexible edge: can only propose"]
        PDF["Vendor PDF / email / OCR"] --> LLM["UntrustedTransducerBoundary<br/>taint = UNTRUSTED_AI"]
        XML["Structured tax XML"] --> PARSER["DeterministicXmlParser<br/>no model, taint = VERIFIED_DOC"]
    end

    subgraph Site["Site (works offline)"]
        DEV["Handheld / gate / scale<br/>device key"] --> NODE["SiteEdgeNode<br/>freshness, FSM, quarantine admission,<br/>hash-chained outbox, gateway key"]
    end

    subgraph Core["Control plane: one SQLite database"]
        LLM --> SUB["OperationalSubledger<br/>PO anchor, mass conservation,<br/>3-way match, bill reservations"]
        PARSER --> SUB
        NODE -->|"sealed envelopes, in sequence"| DESK["SiteReceivingDesk<br/>blind count vs expected quantity,<br/>dead letters"]
        DESK --> SUB
        DESK -->|"signed ServerDisposition"| NODE
        SUB --> QUEUE["ApprovalQueue + PolicyEvaluator<br/>signed Charter, T1 / human, clearance seal"]
        QUEUE -->|"sealed SignedLedgerCommand"| COORD["ControlPlaneCoordinator<br/>reserve + claim, write, settle"]
        CTRL["AutonomyController<br/>pressure breaker, signed re-arm"] --- QUEUE
    end

    subgraph Ext["External ledger"]
        COORD -->|"fencing token"| ERP["ExternalLedgerPort<br/>the double, or a connector to<br/>NetSuite, Business Central, Xero, QBO"]
        ERP <--> REC["BidirectionalReconciler<br/>document by document"]
        REC --> SUB
        REC --> CTRL
    end
```

`ControlPlaneCoordinator` is the single entry point that writes to the ledger. The subledger, the approval queue, the audit ledger and the autonomy controller share one control-plane connection, so every step that must be atomic is one `BEGIN IMMEDIATE` transaction.

### Modules

| Module | Responsibility |
|---|---|
| `crypto.py` | HMAC-SHA256 and Ed25519, each bound to one of eleven domain tags; canonical JSON |
| `wire.py` | Strict pydantic contracts: proposals, site envelopes, ledger commands, signed proofs |
| `tx.py` | `BEGIN IMMEDIATE` transactions and savepoints over one shared connection |
| `flexible_edge.py` | Untrusted extractor boundary and deterministic XML parser |
| `ledger_types.py` | Value types of the core: catalog, PO line, staged proposal, states, error |
| `subledger_schema.py` | Tables of the subledger and the movement types it understands |
| `subledger.py` | PO anchor, physical movements, 3-way match, vendor bills |
| `po_locks.py` | Append-only reconciliation locks and their signed release |
| `site_edge.py` | Site node: device events, receiving state machine, quarantine, outbox |
| `site_ingest.py` | Server side of the site seam: blind-count challenges, envelope ingestion, dispositions |
| `charter.py` | Signed Charter, its version anchor, the policy evaluator |
| `proofs.py` | What a signer signs (approval, veto, unlock) and the queue's clearance seal |
| `governance.py` | Approval queue, review discipline, rubber-stamp detector |
| `autonomy.py` | Persistent route tiers, exception-pressure breaker, signed re-arm |
| `erp_bridge.py` | Audit ledger and the writeback engine (authorization of every command) |
| `coordinator.py` | Reserve → write → settle, recovery of writes left in flight, draft rollback |
| `erp_double.py` | The simulated external ledger and its faults |
| `ledger_parity.py` | Subledger ↔ ledger comparison, document by document, over one listing: net under a tolerance, tax, gross, one document per origin |
| `reconciler.py` | Runs the comparison, locks what differs and degrades autonomy |
| `sql_audit.py` | Fail-closed SQL assertions over the live tables, and a Level-0 adapter for SAP-style dumps |
| `demo.py` | One-command end-to-end demo |
| `adapters/port.py` | The port every ledger implements, its conduct rules, `ConnectorCapabilities` and `ParityPolicy` |
| `adapters/money.py` | Exact money and quantities: text and JSON numbers to integers, or a refusal |
| `adapters/matrix.py` | Renders the capability matrix from the code |
| `adapters/live/` | Level 1: transport, exact JSON, the connector's notebook, the shared algorithm, and one module per ERP |
| `adapters/level0/` | Level 0: canonical STRICT schema, the export reader, the P2P assertions, and one column map per ERP |

---

## What is enforced, and where it is tested

| Control | Where | Tests |
|---|---|---|
| The extractor only proposes: a control field in its answer is refused, and a document with a missing unit, an abstention flag or a line read with less than 0.85 confidence never becomes a proposal; the XML parser takes no DTD | `flexible_edge.py` | AR-01, AR-03, `test_the_edge_abstains_instead_of_guessing`, `test_wire_and_crypto.py` |
| A command's risk tier is derived from its operation, its exposure is recomputed, and every field that decides what is written is inside the content hash | `wire.py`, `erp_bridge.py` | `test_h01_*`, `test_h02_*`, `test_n2_n3_*` |
| Nothing reaches the ledger without the approval queue's seal; irreversible operations need a named Ed25519 signer; a model-extracted invoice never runs unattended | `governance.py`, `proofs.py`, `erp_bridge.py` | `test_h01_*`, `test_h03_*`, AR-05 |
| The seal covers the validity window, so an unattended clearance cannot be given a new one; and it is void once T1 is paused or degraded | `proofs.py`, `coordinator.py` | `test_an_unattended_clearance_cannot_be_given_a_new_window`, `test_an_unattended_clearance_is_void_once_t1_is_off` |
| An idempotency key is bound to its content | `erp_bridge.py`, `governance.py` | `test_h04_*` |
| Signature, nonce, window, Charter hash, source-document hash and seal are persisted as evidence | `erp_bridge.py`, `governance.py` | `test_h09_*` |
| The Charter is anchored: no rollback to an older version, hard loss cap, owner-only above an envelope, rolling 24 h cap for T1 | `charter.py` | `test_h10_*`, `test_h23_*` |
| A veto is signed, judged at its own time and terminal | `governance.py` | `test_h24_*`, `test_a_veto_is_judged_at_its_own_time_and_only_once` |
| Autonomy state is persistent; overload pauses T1 instead of flooding reviewers; T1 only returns through a signed re-arm; mechanical approvals raise an alert | `autonomy.py`, `governance.py` | `test_h25_*`, AR-09, AR-10 |
| A re-arm is refused while promotion is frozen (`REARM_PROMOTION_FROZEN`): every trip and every stress reading freezes it, and only the controller's own calm reading thaws it, whatever numbers the request claims; a day must also pass without a rubber-stamp alert | `autonomy.py` | `test_h25_*`, `test_stress_freezes_promotion_until_the_controller_itself_reads_calm`, `test_rearm_waits_out_the_alert_window_and_the_log_tells_the_story` |
| PO lines are immutable; receipts and bills are capped by the ordered quantity; invoice lines are summed per SKU; the invoiced unit price stays within the tolerance of the PO price, and a zero-priced PO line accepts only a zero-priced invoice line | `subledger.py` | `test_h20_*`, `test_h21_*`, `test_price_tolerance_and_the_core_checks_behind_the_coordinator` |
| One live bill per supplier and invoice number: the same invoice read twice is not paid twice | `subledger.py` | `test_the_same_invoice_number_is_not_paid_twice` |
| Reconciliation works document by document, so neither a void-and-re-entry nor a swap between two POs can net to zero | `ledger_parity.py`, `reconciler.py` | `test_h22_*`, AR-08 |
| Reserve + fenced claim before the ledger is called; settle only under the token still in force; one document per origin | `coordinator.py`, `erp_double.py` | `test_h11_*` to `test_h14_*`, `test_h18_*`, AR-07, `test_n4_*` |
| Writes left in flight are recovered by age, with the old writer fenced out; a late retry settles what the ledger already holds | `coordinator.py` | `test_h11_*`, `test_h12_*`, `test_h13_*`, `test_n5_*` |
| A lock is released only by a signature and only with zero open differences | `po_locks.py` | `test_h16_*` |
| Read-validate-write blocks take the write lock first | `tx.py` | `test_h17_*` |
| Rolling back a draft is idempotent, refused once the PO has receipts or bills, and takes the PO (`CANCELLING`) before the ledger is asked, so nothing lands on it in between | `coordinator.py`, `subledger.py` | `test_h19_*`, `test_cancelling_a_po_leaves_no_window_for_a_receipt` |
| Device key and gateway key are separate domains; the node enforces site, freshness and gateway metadata; the server accepts only sealed, in-sequence envelopes | `site_edge.py`, `site_ingest.py`, `wire.py` | `test_h05_*`, `test_h07_*`, `test_n6_*`, AR-04, AR-06 |
| Envelope ingestion is atomic and idempotent; a rejected envelope is undone, dead-lettered, and the chain moves on | `site_ingest.py` | `test_h15_*` |
| A blind count is bound to delivery, PO, bin, SKU and unit, verified by HMAC, single-use, and judged by the server's clock; the expected quantity never leaves the server and decides release or hold; a held count is released only by a new count | `site_ingest.py`, `wire.py` | `test_h06_*`, `test_a_held_count_is_released_only_by_a_new_count` |
| A return or a scrap is taken only for a delivery the server expects and never beyond what it expects | `site_ingest.py` | `test_removals_cannot_invent_a_delivery_nor_reveal_the_expected_quantity` |
| A break-glass permit is single-use and bound to site, delivery, load, capacity and a 300 s window; the overflow is logged as `OVERFLOW_IMPUTED` | `site_edge.py` | `test_h08_*` |
| The quarantine slot is freed only by the server's signed disposition, applied in sequence | `site_edge.py`, `site_ingest.py` | `test_h26_*` |
| SQL assertions refuse a go-live date that is not a real ASCII ISO day, keep non-ISO rows in scope, cover quality and blocked stock, catch split orders, and also run over the system's own tables; a site database knows its site, so a wiped outbox is reported | `sql_audit.py`, `site_edge.py` | `test_h27_*`, `test_sql_assertions_fail_closed.py`, `test_go_live_date_must_be_a_real_day_written_in_ascii`, `test_site_audit_does_not_go_quiet_when_the_site_evidence_is_gone` |
| Numbers that make no sense (NaN, negative, infinite) are read by the breaker as overload, never as calm | `autonomy.py` | `test_the_breaker_reads_senseless_numbers_as_overload` |
| A constructor that fails closes the connection it opened | `tx.py` | `test_a_constructor_that_fails_leaves_no_file_locked` |
| Every ledger passes the same contract: one document per origin, a lost answer recovered onto it, a cut write fenced or reported, a definite refusal that gives the reservation back, a failed read never taken for "not there" | `adapters/port.py`, `adapters/live/base.py` | `test_connector_contract.py` (each kit) |
| A ledger without fencing cannot turn a late write into a silent double payment: one listing, `DUPLICATE_ORIGIN`, `ADOPTED_BEYOND_LIMITS`, recovery that sets aside what it cannot read and waits out the ledger's processing ceiling | `ledger_parity.py`, `coordinator.py`, `subledger.py` | `test_connector_safety.py` |
| A capability is declared, never implied: a missing guarantee without its gap, or a gap contradicting a guarantee, is refused; the recovery age must exceed the processing ceiling the ERP documents | `adapters/port.py` | `test_a_ledger_cannot_claim_by_silence_what_it_does_not_do` |
| A connector without an origin key takes a document under its natural key for its own write only after a create of that origin went out unrefused; it refuses a live one that cannot be that write (`DOC_NUMBER_TAKEN_IN_LEDGER`); two sent creates under one key make the read fail (`ORIGIN_KEY_AMBIGUOUS`), never answer "not there" | `adapters/live/base.py`, `adapters/live/state.py` | `test_phase3_review_findings.py`, `test_live_<erp>.py` |
| No float carries money: JSON numbers are Decimals; an amount with more decimals than its currency, or one Decimal's default context would round, is refused | `adapters/money.py`, `adapters/live/jsonwire.py` | `test_live_common.py`, `test_adapters_edges.py` |
| Level 0 never fills a gap: an unreadable row or document stays in scope as a violation; a missing export, or a column an assertion needs missing from it, makes that assertion NOT_EVALUABLE; vendor and person names are hashed and never stored | `adapters/level0/` | `test_level0_*.py`, `test_adapters_hardening.py`, `test_phase3_review_findings.py` |
| An order line priced above the agreement in force on its date, for its vendor and item, beyond a tolerance the caller declares, is marked; there is no default tolerance, and one of 100 % or more, or finer than a millionth, is refused. A line bought from a vendor with no agreement, for an item another vendor has one for, is marked as off contract. Two agreements in force mark the line instead of one being chosen, and one in another currency marks it too. Without the agreed-price export, without its validity columns, with no row in it, or when no order line in scope meets an agreement (a vendor or item written otherwise joins nothing), both rules answer NOT_EVALUABLE; each counts the order lines that met one, the share of buying under contract | `adapters/level0/p2p_assertions.py` | `test_level0_agreed_prices.py` |
| Workflow transition delays (`APPROVAL_QUEUE`, `HANDOFF_WAIT`) over the caller's threshold are flagged (`P2P_9_APPROVAL_LATENCY`) and valued as safety-stock and pipeline working capital (`latency_cost.py`); naive timestamps are refused (`TIMESTAMP_NAIVE`), `step_class` and `calendar` are mandatory (else `NOT_EVALUABLE`), and `CONTRACTUAL_TERM` / `SYSTEM_PAUSE` rows are excluded before aggregation | `adapters/level0/p2p_assertions.py`, `adapters/level0/latency_cost.py` | `test_level0_approval_latency.py` |
| Every code the adapters can produce is asserted in a test | `adapters/` | `test_refusal_codes_are_asserted.py` |

### Formulas the code computes

- **Money:** `line_amount_minor(qty, unit_price_minor)` — quantity × unit price, half-up to a whole minor unit, per line. Quantities are 4-decimal strings; signed payloads carry no floats.
- **Three-way match, per invoice line:** the SKU and unit are on the PO of that supplier; `|invoiced price − PO price| / PO price ≤ price_tolerance_pct` (2 % by default); and the quantity, summed per SKU with everything already billed or reserved, fits in what was released.
- **Agreed price, per PO line:** with exactly one agreement in force on the PO's date for its vendor and item, in the PO's currency, `ordered unit price ≤ agreed unit price × (1 + agreed_price_tolerance_pct)`, compared on integers. An agreement is in force from `valid_from` to `valid_to`, both included; a blank one is open on that side.
- **Mass conservation, per PO line:** `103_net ≤ ordered × (1 + over_delivery_tolerance)`, `105_net + 124_net + 555_net ≤ 103_net`, `122_net ≤ 105_net`, and `billed (posted + reserved) ≤ 105_net − 122_net`.
- **Blind count:** released when `counted + returned (124) + scrapped (555) = expected` for the delivery and SKU, within `blind_count_tolerance_pct` (0 by default); otherwise `DISCREPANCY_HOLD`, which only a new challenge and a new count can lift. Returns and scrap never exceed `expected`.
- **Exception pressure:** `B = λ · p_e · h / n`, with `λ` arrivals per hour, `p_e = 1 − (1 − p_e_physical)(1 − p_e_agent)`, `h` hours per exception and `n` people resolving them. `B ≥ 0.80` opens the breaker (LLM off, T1 on hold). `B ≥ 0.65`, or docks at their service limit, is `STRESS`: promotion is frozen and an extractor failing 15 % of the time or more is switched off. While promotion is frozen no re-arm is accepted; it thaws only when the controller itself reads `B < 0.50` with no drift and the quarantine in order. A re-arm then needs one hour since the last trip, a day without rubber-stamp alerts and the executive's signature.
- **Docks (Erlang-C, M/M/c):** `a = λ/μ`, `ρ = a/c`, `P_W = (aᶜ/c!) / ((1 − ρ) Σₖ₍₀…c₋₁₎ aᵏ/k! + aᶜ/c!)`, `W_q = P_W / (cμ − λ)`.
- **Quarantine floor (Little's law):** `L = λ · retention_rate · resolution_h`. Admission is classified `OPERATIONAL`, `FRONTIER_STRESS` (`W_q` above the service level), `FLOOR_OVERFLOW` or `DOCK_COLLAPSE` (`ρ ≥ 1`); the last two require a break-glass permit.
- **Rubber-stamp detector, over the last 20 approvals of an operation:** at least 18 within 1.1 × the minimum review time, or a median within 1.25 × with a standard deviation of at most 0.5 s and under 10 % of vetoes.

---

## Quick start

Requires Python `>= 3.11`, `pydantic >= 2.7`, `cryptography >= 42.0`; for the tests, `pytest >= 8.0` and `hypothesis >= 6.100`. A live connector also needs an HTTP transport: `pip install -e .[live]` adds `httpx`, which the core never imports.

### 1. Run the demo

```bash
# POSIX
PYTHONPATH=src python -m erp_control_seam.demo
```

```powershell
# Windows PowerShell
$env:PYTHONPATH="src"; python -m erp_control_seam.demo
```

In a temporary directory, through `ControlPlaneCoordinator`:

1. A draft PO is cleared under the Charter (T1); the ledger's answer is lost; recovery settles the write: one document, PO `OPEN`.
2. The WAN link drops; the site node buffers a truck's yard events, a count taken in the wrong bay and a two-pallet blind count; back online, the outbox drains in order, the wrong count is undone and kept as a dead letter (`BLIND_CHALLENGE_BINDING`) and the right one releases the receipt (`READY_FOR_SERVER_105`).
3. A prompt injection is refused at the edge (`PROMPT_INJECTION_CONTROL_FIELD`) and a well-formed invoice against the wrong PO is refused by the core (`CRACK1_PO_SKU_MISMATCH`).
4. A tax XML is matched three ways, signed by the CFO (TTL 120 s) and posted.
5. Reconciliation finds nothing and the SQL audit over the live tables reports zero violations.
6. An accountant voids the bill in the ledger: the reconciler reports it, locks the PO and degrades draft POs to human review.
7. A signed unlock is refused while the difference is open (`UNLOCK_DRIFT_NONZERO`) and accepted once the ledger is corrected.
8. Exception pressure is computed from the extractor's own exception rate: calm again (`NORMAL`), and draft POs still need a human until a signed re-arm.

### 2. Run the tests

```bash
python -m pytest -v
```

| File | What it covers |
|---|---|
| `test_audit_regression_27.py` | The 27 audit findings (`test_h01_*` … `test_h27_*`), each asserting its exact rejection code, and the 14 control probes (`test_n1_*` … `test_n6_*`) |
| `test_adversarial_replay.py` | Ten adversarial replays, AR-01 to AR-10 |
| `test_site_offline_and_blind.py` | Offline outbox and hash chain, blind count, scrap, tolerance, dead letters, site state machine, Erlang-C |
| `test_wire_and_crypto.py` | Domain separation, wire validation, the XML parser, Charter integrity |
| `test_defense_in_depth.py` | Second lines of defense: what the engine refuses from a compromised queue, coordinator edge paths, input validation, and the demo itself |
| `test_post_review_hardening.py` | What two independent reviews found after the audit was closed |
| `test_no_orphan_promises.py` | The regimes, states and refusals no other suite reached, so that every refusal code in the source is asserted somewhere |
| `test_sql_assertions_fail_closed.py` | Level-0 SQL assertions over a SAP-style dump |
| `test_stateful_fuzzer.py` | A model of the whole seam (`fuzz_model.py`, `fuzz_attacks.py`) driven by a seeded random walk for at least 10,000 **effective** transitions, and by a Hypothesis state machine that shrinks failures |
| `test_connector_contract.py` | The contract every ledger passes, run once per kit in `connector_kits.py`: the double and each connector behind its fake ERP (`fakes/`) |
| `test_connector_safety.py` | What keeps a ledger without fencing from paying twice in silence, and what a ledger may declare |
| `test_live_common.py`, `test_adapters_edges.py`, `test_adapters_hardening.py` | The shared connector pieces, their edges, and each finding of the two independent reviews |
| `test_phase3_review_findings.py` | Each finding of the two reviews of the Business Central, Xero and QuickBooks connectors |
| `test_live_<erp>.py` | What is each ERP's own: staging, tax, rounding, rate limits, refusals, paging, version checks |
| `test_level0_<erp>.py` | Each ERP's exports, clean and dirty, through the P2P assertions |
| `test_level0_agreed_prices.py` | `P2P_7` and `P2P_8`: a price over the agreement in force, an ambiguous agreement, buying off contract, the exact tolerance, and each ERP's route to its agreed prices |
| `test_level0_approval_latency.py` | `P2P_9_APPROVAL_LATENCY` and `latency_cost`: UTC timestamp parsing, `step_class`/`calendar` fail-closed gates, Net-30 placebo invariance, working-capital valuation, and Hypothesis conservation |
| `test_connector_matrix.py`, `test_refusal_codes_are_asserted.py` | The matrix document matches the code; every adapter code is asserted somewhere |

The fuzzer prints what it exercised (`effective_transitions`, `multi_line_bills`, `crashes_recovered`, `attacks_blocked`, `reconciliations_tripped`, …) and checks eight invariants after every action; none of them is ever switched off.

### 3. Lint

```bash
python -m ruff check src tests
```
