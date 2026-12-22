"""Level 1: connectors that write a real ERP through `ExternalLedgerPort`.

- `transport`: the HTTP seam a connector is given, already authenticated; tests give it a fake.
- `jsonwire`: JSON with numbers kept exact (Decimal in, Decimal out, never float).
- `state`: the connector's own SQLite notebook (intents, bindings, local fence, tombstones, baselines).
- `base`: the algorithm every connector shares; each ERP module fills in its HTTP dialect.
- `httpx_transport`: an optional transport over `httpx` (`pip install erp-control-seam[live]`).

No module here opens a network connection by itself, and none holds a credential.
"""
