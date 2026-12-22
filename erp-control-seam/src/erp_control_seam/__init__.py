"""Flexible/rigid control seam for purchase order -> physical receipt -> 3-way match -> external ledger.

- The flexible edge only proposes: an untrusted extractor is stamped `UNTRUSTED_AI`, a
  deterministic parser `VERIFIED_DOC`, and neither can set a control field.
- Every purpose has its own cryptographic domain: HMAC for the site device, the site gateway,
  the server's dispositions, blind-count challenges and the queue's clearance seal; Ed25519
  for the Charter, approvals, vetoes, unlocks, promotions and break-glass permits.
- The site node keeps receiving through a WAN outage (SQLite WAL outbox, hash chain); the blind
  count is judged on the server against an expected quantity the site never sees.
- The subledger anchors purchase orders, conserves physical mass and reserves a bill before
  the ledger is called; the coordinator writes under a fencing token and settles atomically.
- Reconciliation with the external ledger is document by document; a difference locks the
  purchase order until a signed unlock finds it gone.
- Exception pressure B = lam * p_e * h / n drives a breaker that pauses unattended work
  instead of pushing it onto reviewers; autonomy returns only through a signed re-arm.
"""

__version__ = "0.1.0"
