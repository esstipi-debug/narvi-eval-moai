"""Adapters between the control seam and real external ledgers.

- `port`: the one port the control plane writes a ledger through (`ExternalLedgerPort`), what a
  ledger declares it can and cannot guarantee (`ConnectorCapabilities`), and the errors that tell
  "the ledger did not write" apart from "the outcome is unknown".

Nothing here is imported by the core at import time except `port`, so the deterministic core keeps
working without any optional dependency.
"""
