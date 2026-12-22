"""Level 0: audit an ERP's exports offline, with no network and no credentials.

- `contract`: what a normalizer takes (`Level0Sources`, a column map per export, and the
  agreed-price template for an ERP that keeps none) and what it refuses (`Level0Error`), and the
  per-row rejections it keeps in scope.
- `canonical`: the canonical SQLite schema (STRICT tables: integers stay integers), plus views
  that let `sql_audit.run_fail_closed_sql_audit` run over it.
- `parsing`: the one reader of export rows: exact numbers, declared date format, anonymized vendors.
- `p2p_assertions`: the Procure-to-Pay assertions, each answering VIOLATIONS, CLEAN or NOT_EVALUABLE.
- `latency_cost`: working-capital valuation of preventable approval and handoff latency.
- `netsuite`: the column maps for NetSuite saved-search exports, and how to build those searches.
"""

from .latency_cost import (
    CurrencyLatencyTotals,
    LatencyCostReport,
    SkuDemandProfile,
    SkuLatencyCost,
    estimate_approval_latency_capital,
)
from .narvi_intake_bridge import (
    StagedLevel0Source,
    is_rust_intake_available,
    profile_level0_export,
    stage_level0_source,
)

__all__ = [
    "CurrencyLatencyTotals",
    "LatencyCostReport",
    "SkuDemandProfile",
    "SkuLatencyCost",
    "StagedLevel0Source",
    "estimate_approval_latency_capital",
    "is_rust_intake_available",
    "profile_level0_export",
    "stage_level0_source",
]
