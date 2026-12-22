"""What each tool accepts in ``params``, declared as data.

Plan ``specs/003-frontera-determinista/plan.md`` (PR-2a, invariants I7 and I8). Until this
file, a tool's parameters existed only as ``params.get(...)`` calls spread over 82 files and
as prose in ``webapp/mcp_tool_specs.py``: 430 distinct keys, 0 declared. A mistyped key
(``service_levl=0.99``) ran with the default and came back ``ok``, and nothing said so.

Each constant below is one tool's contract, referenced from its ``x_tool()`` in
``scm_agent/tools.py`` (``param_specs=tool_params.PRICING``). They live here and not inline
because two tests read ``tools.py`` with regular expressions over ``key="..."``
(``tests/test_citation_gate.py``, ``tests/test_i18n.py``): a ``ParamSpec(...)`` there would
look like a tool key to both.

``tests/test_param_contract.py`` keeps each declaration honest against the code: every
literal key the tool reads is declared, every declared key is read (or listed as dynamic
with its reason), and a declared default equals the literal the code falls back to. Tools
not declared yet stay in ``UNDECLARED_PARAM_TOOLS`` there, a list that only shrinks.

What a declaration changes at run time (``scm_agent/surface.py::apply_contract``): a key
the tool does not declare comes back named in ``JobResult.ignored_params``; on a public
surface it is also dropped, together with every key whose exposure is not ``public``.
"""

from __future__ import annotations

from nosilo_core.registry import EXPOSURE_INTERNAL, EXPOSURE_LOCAL, ParamSpec


def _column(name: str, field: str) -> ParamSpec:
    return ParamSpec(name, "str", None, f"name of the column that holds the {field}, when detection misses it")


# -- shared vocabulary ----------------------------------------------------------------------

PERIOD = ParamSpec("period", "str", "W", "pandas period alias the history is aggregated to (W, M, D)")
SERVICE_LEVEL = ParamSpec("service_level", "float", 0.95, "cycle service level, between 0 and 1")
HOLDING_RATE = ParamSpec("holding_rate", "float", 0.25, "annual holding cost as a fraction of unit cost")
ORDER_COST = ParamSpec("order_cost", "float", 75.0, "fixed cost of placing one order")
PRODUCT_COL = _column("product_col", "product id")
COST_COL = _column("cost_col", "unit cost")
STATE_CLIENT_ID = ParamSpec(
    "state_client_id", "str", None,
    "which client's Tower memory partition this run writes; absent means nothing is written",
    exposure=EXPOSURE_LOCAL,
)
STATE_PATH = ParamSpec("state_path", "str", None, "where state partitions are rooted", exposure=EXPOSURE_LOCAL)

# -- the first batch --------------------------------------------------------------------------

PRICING: tuple[ParamSpec, ...] = (
    PERIOD,
    ParamSpec("cost_ratio", "float", 0.6, "cost as a fraction of price when the file has no cost column"),
    ParamSpec(
        "column_overrides", "mapping", None,
        "canonical field -> this file's column, e.g. {'price': 'precio'}; wins over detection",
    ),
)

DATA_QUALITY: tuple[ParamSpec, ...] = (
    PRODUCT_COL,
    _column("name_col", "product name"),
    _column("gtin_col", "GTIN/EAN barcode"),
    COST_COL,
    ParamSpec("name_threshold", "float", 90.0, "fuzzy-match score (0-100) above which two names are duplicates"),
)

ABC_XYZ: tuple[ParamSpec, ...] = (
    PRODUCT_COL,
    _column("demand_col", "demand per period"),
    COST_COL,
    ParamSpec("abc_thresholds", "sequence", (0.80, 0.95), "cumulative value cuts between A/B and B/C"),
    ParamSpec("cv_cuts", "sequence", (0.5, 1.0), "coefficient-of-variation cuts between X/Y and Y/Z"),
    ParamSpec(
        "service_level_by_class", "mapping", None,
        "service level per ABC-XYZ class, e.g. {'AX': 0.99}; the vertical pack sets it",
    ),
    ParamSpec(
        "negative_quantity_threshold", "float", 0.02,
        "share of negative flow rows above which QA blocks the deliverable",
    ),
)

NEWSVENDOR: tuple[ParamSpec, ...] = (
    PRODUCT_COL,
    _column("mean_col", "mean demand"),
    _column("price_col", "selling price"),
    _column("unit_cost_col", "unit cost"),
    _column("std_col", "demand standard deviation"),
    _column("salvage_col", "salvage value"),
    _column("goodwill_col", "goodwill (stockout) cost"),
)

FINANCIAL_KPIS: tuple[ParamSpec, ...] = (
    PRODUCT_COL,
    _column("cogs_col", "cost of goods sold"),
    _column("inventory_col", "average inventory value"),
    _column("margin_col", "gross margin"),
    _column("units_sold_col", "units sold"),
    _column("units_on_hand_col", "units on hand"),
    _column("net_sales_col", "net sales"),
    ParamSpec("dso", "float", None, "days sales outstanding, for the cash conversion cycle"),
    ParamSpec("dpo", "float", None, "days payable outstanding, for the cash conversion cycle"),
    ParamSpec("stockout_periods", "int", None, "periods with a stockout; with total_periods gives the stockout rate"),
    ParamSpec("total_periods", "int", None, "periods observed; with stockout_periods gives the stockout rate"),
)

INVENTORY_OPTIMIZATION: tuple[ParamSpec, ...] = (
    PERIOD,
    SERVICE_LEVEL,
    HOLDING_RATE,
    ORDER_COST,
    ParamSpec("budget", "float", None, "investment cap; absent means no cap"),
    ParamSpec("periods_per_year", "float", 52.0, "periods in a year for the chosen period"),
    ParamSpec("service_levels", "mapping", None, "service level per SKU, overriding service_level"),
    ParamSpec("differentiate_by_class", "bool", False, "set service levels by ABC class"),
    ParamSpec("lead_times", "mapping", None, "lead time per SKU, in periods"),
    ParamSpec("lead_time_stds", "mapping", None, "lead-time standard deviation per SKU, in periods"),
    ParamSpec("observed_fill_rates", "mapping", None, "measured fill rate per SKU, to tune the service level"),
    ParamSpec("target_fill_rate", "float", 0.95, "fill rate the tuning aims at"),
    ParamSpec("intake_quality_threshold", "float", 0.2, "dropped-row fraction above which the run is escalated"),
    ParamSpec("negative_quantity_threshold", "float", 0.02, "negative-quantity flow share above which QA blocks the run"),
    ParamSpec("stockout_days", "mapping", None, "days out of stock per SKU, for realized service"),
    ParamSpec("delivery_promise_days", "float", None, "days the client promises delivery in, for OTIF"),
    ParamSpec("minimum_order_quantities", "mapping", None, "supplier MOQ per SKU, overriding the file"),
    ParamSpec("order_multiples", "mapping", None, "supplier order multiple per SKU, overriding the file"),
    ParamSpec("on_hand_by_sku", "mapping", None, "units on the shelf per SKU, overriding the file"),
    ParamSpec("on_order_by_sku", "mapping", None, "units already on order per SKU, overriding the file"),
    ParamSpec("lead_time_days", "float", 14.0, "lead time in days where the file carries none"),
    ParamSpec("default_unit_cost", "float", 1.0, "unit cost where the file carries none (a placeholder, not a cost)"),
    ParamSpec(
        "column_overrides", "mapping", None,
        "canonical field -> this file's column, e.g. {'on_hand': 'Stock Bodega'}; wins over detection",
    ),
    ParamSpec(
        "column_aliases", "mapping", None, "header vocabulary; set by the client's vertical pack",
        exposure=EXPOSURE_INTERNAL,
    ),
    STATE_CLIENT_ID,
    STATE_PATH,
)

PHYSICAL_AUDIT: tuple[ParamSpec, ...] = (
    ParamSpec("jurisdiction", "str", "cl", "road weight regulation jurisdiction code (e.g. cl, us, eu, br)"),
    ParamSpec("reporting_currency", "str", "USD", "reporting currency for Comex customs valuation (e.g. USD, CLP)"),
    ParamSpec("allow_3pl_overflow", "bool", False, "whether discrete zone pallet overflow may spill to 3PL when a zone rate is provided"),
    ParamSpec("overflow_days", "float", None, "storage duration in days for 3PL overflow fee calculation (defaults to 30 when omitted)"),
    ParamSpec("sep", "str", None, "explicit CSV delimiter override when auto-detection is ambiguous"),
)
