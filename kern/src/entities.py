"""The supply-chain entity types, declared on top of the generic core store.

``nosilo_core.entities`` stores entities without knowing what any of them mean.
This module supplies the meaning for the three master-data entities every
supply-chain conversation eventually needs a stable identity for: **SKU**,
**supplier** and **location**.

Why these three and nothing else yet: they are the entities that already appear
in every connector DTO and every job's output, under a different id in each
system. Until they have one identity, "the same SKU in Odoo and Shopify" is a
string-matching problem solved independently (and inconsistently) in a dozen
places. Orders, invoices and shipments matter just as much, but they are
transactional rather than master data and want the resolution and correction
machinery this layer deliberately does not have yet.

The declarations below are the entire vocabulary the core needs. Note what that
implies: a source-to-pay pack registers ``Invoice`` and ``PurchaseOrder`` exactly
like this, in its own module, with no change to ``nosilo_core``. That is the
property the whole extraction exists to buy, and this file is the first proof
of it.

Nothing here changes how any existing Kern job behaves. Observing entities is
additive: connectors and jobs can start feeding the store without any of them
having to read from it yet.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Mapping

from nosilo_core.access import (
    BUCKET,
    CONFIDENTIAL,
    DROP,
    INTERNAL,
    MASK,
    PUBLIC,
    RESTRICTED,
    Classification,
    FieldPolicy,
    PolicySet,
    Rule,
)
from nosilo_core.entities import (
    ABSENT,
    EntityType,
    EntityTypeRegistry,
    ObserveResult,
    SourceRef,
    SqliteEntityStore,
    to_decimal,
)
from src.data_quality import is_valid_gtin

# ---- source systems ---------------------------------------------------------
# Named constants rather than bare strings: these appear in field_owners below,
# and a typo there silently disables an ownership rule instead of failing.

SOURCE_ODOO = "odoo"
SOURCE_SHOPIFY = "shopify"
SOURCE_MELI = "meli"
SOURCE_EXCEL = "excel"
SOURCE_UNLEASHED = "unleashed"
SOURCE_MANUAL = "manual"
SOURCE_WMS = "wms"
SOURCE_QMS = "qms"
SOURCE_SECURITY = "security"

#: Canonical contextual vocabularies for SKU-site roles and risk tiers.
OPERATIONAL_ROLES = frozenset({"RAW", "WIP", "FG", "MRO", "PACKAGING", "CONSUMABLE"})
CRITICALITY_TIERS = frozenset({"V", "E", "D"})
SECURITY_ZONES = frozenset({"OPEN", "CONTROLLED", "CAGED"})

#: Systems that may own ``unit_cost`` -- the ones holding a book value rather than a
#: display figure. A set rather than a bare parameter so ``build_scm_registry`` rejects a
#: typo, or a storefront being handed ownership, instead of accepting it and producing a
#: registry where the guarantee is silently inverted.
COST_OWNING_SYSTEMS = frozenset({SOURCE_ODOO, SOURCE_UNLEASHED, SOURCE_EXCEL, SOURCE_MANUAL})


# ---- entity types -----------------------------------------------------------

def sku_entity_type(cost_owner: str = SOURCE_ODOO) -> EntityType:
    """The SKU type, with ``unit_cost`` owned by whichever system is the ERP here.

    ``cost_owner`` is a parameter and not a constant because the ERP is. Odoo was the
    only one when this module was written; Unleashed is the Australian equivalent and
    holds the same book value.

    Why this had to change rather than stay hardcoded: ownership only decides ties among
    systems that actually reported. With ``SOURCE_ODOO`` fixed and no Odoo observation in
    play, a storefront's display cost wins on recency and overwrites the book value the
    restock is priced at -- which is the exact bug this declaration exists to prevent,
    reappearing through the seam that made the ERP swappable. Measured, not assumed: with
    the constant hardcoded and Unleashed as the ERP, Shopify's 18.00 beat the ERP's 12.00.
    """
    if cost_owner not in COST_OWNING_SYSTEMS:
        raise ValueError(
            f"{cost_owner!r} cannot own unit_cost; expected one of {sorted(COST_OWNING_SYSTEMS)}. "
            "A storefront or marketplace reports a display price, not a book cost."
        )
    return EntityType(
        name="sku",
        # The SKU code is the primary cross-system key; GS1 GTIN provides an exact
        # secondary natural key (and prevents colliding distinct products from
        # merging silently when two records accidentally share a sku_code).
        natural_keys=("sku_code", "gtin"),
        # Intrinsic master fields and book cost belong to the ERP / PLM owner.
        field_owners={
            "sku_code": cost_owner,
            "unit_cost": cost_owner,
            "taxonomy_code": cost_owner,
            "base_uom": cost_owner,
            "first_production_date": cost_owner,
            "shelf_life_days": cost_owner,
        },
        # Contract/list price and lifecycle end dates are guarded, not owned:
        # automated feeds never silently rewrite established values.
        guarded_fields=frozenset({"list_price", "end_of_life_date"}),
    )


def sku_site_entity_type(erp_owner: str = SOURCE_ODOO) -> EntityType:
    """Contextual role of a canonical SKU at a specific canonical location."""
    if erp_owner not in COST_OWNING_SYSTEMS:
        raise ValueError(
            f"{erp_owner!r} cannot own sku_site ERP fields; expected one of {sorted(COST_OWNING_SYSTEMS)}."
        )
    return EntityType(
        name="sku_site",
        natural_keys=(("sku_nosilo_id", "location_nosilo_id"),),
        field_owners={
            "operational_role": erp_owner,
            "storage_security_zone": SOURCE_WMS,
        },
        guarded_fields=frozenset({"criticality_tier", "downtime_cost_per_hour"}),
    )


#: The default shapes, kept as module constants for callers that predate a swappable
#: ERP and legitimately mean "the Odoo one".
SKU = sku_entity_type()
SKU_SITE = sku_site_entity_type()

SUPPLIER = EntityType(
    name="supplier",
    # Tax id is the identifier that survives name changes, punctuation and the
    # seven spellings of the same company across seven systems.
    natural_keys=("tax_id",),
    field_owners={"legal_name": SOURCE_ODOO},
    # Bank details and credit limit are never auto-updated by a data feed, at
    # any trust level. Supplier bank-account takeover arrives looking exactly
    # like a routine master-data sync, and the cost of being wrong once dwarfs
    # the cost of a human confirming every legitimate change.
    guarded_fields=frozenset({"bank_account", "credit_limit", "payment_terms"}),
)

LOCATION = EntityType(
    name="location",
    natural_keys=("location_code",),
    field_owners={"address": SOURCE_ODOO},
    guarded_fields=frozenset(),
)

SCM_ENTITY_TYPES = (SKU, SKU_SITE, SUPPLIER, LOCATION)


# ---- how sensitive each field is --------------------------------------------
# The core stores values; the domain says how exposed each one may be. A buyer
# legitimately needs a supplier's name and lead time while having no business
# seeing its bank account, so this is per field rather than per record.
#
# Undeclared attributes fall to the Classification default (INTERNAL, dropped
# below clearance) rather than PUBLIC: a field nobody has classified yet must not
# be the one that leaks.

SKU_CLASSIFICATION = Classification(
    fields={
        "sku_code": FieldPolicy(level=PUBLIC),
        "gtin": FieldPolicy(level=PUBLIC),
        "title": FieldPolicy(level=PUBLIC),
        "taxonomy_code": FieldPolicy(level=PUBLIC),
        "base_uom": FieldPolicy(level=PUBLIC),
        "first_production_date": FieldPolicy(level=PUBLIC),
        # Book cost is the margin input. Bucketed rather than dropped for readers
        # below the bar, because order of magnitude is often all a planning
        # conversation needs and the exact figure is what must not travel.
        "unit_cost": FieldPolicy(level=CONFIDENTIAL, below_clearance=BUCKET),
        "list_price": FieldPolicy(level=INTERNAL),
        "end_of_life_date": FieldPolicy(level=INTERNAL),
        "shelf_life_days": FieldPolicy(level=INTERNAL),
    }
)

SKU_SITE_CLASSIFICATION = Classification(
    fields={
        "sku_nosilo_id": FieldPolicy(level=PUBLIC),
        "location_nosilo_id": FieldPolicy(level=PUBLIC),
        "operational_role": FieldPolicy(level=INTERNAL),
        "channel_shelf_life_min_pct": FieldPolicy(level=INTERNAL),
        "storage_security_zone": FieldPolicy(level=INTERNAL),
        "criticality_tier": FieldPolicy(level=CONFIDENTIAL, below_clearance=BUCKET),
        "downtime_cost_per_hour": FieldPolicy(level=CONFIDENTIAL, below_clearance=BUCKET),
        "confirmed_theft_rate": FieldPolicy(level=RESTRICTED, below_clearance=DROP),
    }
)

SUPPLIER_CLASSIFICATION = Classification(
    fields={
        "tax_id": FieldPolicy(level=INTERNAL, below_clearance=MASK),
        "legal_name": FieldPolicy(level=INTERNAL),
        # RESTRICTED and dropped, not masked: a masked account number still
        # confirms which account is on file, which is enough to make a
        # convincing change request.
        "bank_account": FieldPolicy(level=RESTRICTED, below_clearance=DROP),
        "credit_limit": FieldPolicy(level=RESTRICTED, below_clearance=DROP),
        "payment_terms": FieldPolicy(level=CONFIDENTIAL),
    }
)

LOCATION_CLASSIFICATION = Classification(
    fields={
        "location_code": FieldPolicy(level=PUBLIC),
        "name": FieldPolicy(level=PUBLIC),
        "address": FieldPolicy(level=INTERNAL),
    }
)

SCM_CLASSIFICATIONS = {
    SKU.name: SKU_CLASSIFICATION,
    SKU_SITE.name: SKU_SITE_CLASSIFICATION,
    SUPPLIER.name: SUPPLIER_CLASSIFICATION,
    LOCATION.name: LOCATION_CLASSIFICATION,
}


def scm_policy(version: str, rules: tuple[Rule, ...] = ()) -> PolicySet:
    """A :class:`PolicySet` carrying the supply-chain field classifications.

    Rules are supplied by the deployment, not hardcoded here: who may do what is
    a customer's decision, while how sensitive a supplier's bank account is, is
    not.
    """
    return PolicySet(version=version, rules=rules, classifications=SCM_CLASSIFICATIONS)


def build_scm_registry(*, cost_owner: str = SOURCE_ODOO) -> EntityTypeRegistry:
    """A registry with the four supply-chain entity types registered.

    Returns a fresh instance rather than a module-level singleton, matching
    ``build_default_registry()``'s instance-based choice: two stores in the same
    process (a test and a job, say) must not share mutable registration state.

    ``cost_owner`` names the ERP in play -- see :func:`sku_entity_type`. Callers that do
    not pass one get the Odoo shape, which is what every caller written before the ERP
    became swappable meant.
    """
    registry = EntityTypeRegistry()
    registry.register(sku_entity_type(cost_owner))
    registry.register(sku_site_entity_type(cost_owner))
    for entity_type in (SUPPLIER, LOCATION):
        registry.register(entity_type)
    return registry


def open_scm_store(path: str | None = None, *, cost_owner: str = SOURCE_ODOO) -> SqliteEntityStore:
    """A store pre-loaded with the supply-chain entity types."""
    registry = build_scm_registry(cost_owner=cost_owner)
    return SqliteEntityStore(registry, path) if path else SqliteEntityStore(registry)


# ---- adapters from the existing connector DTOs ------------------------------
# These are the bridge from what Kern already reads to what the store keeps.
# Deliberately one-way and additive: a connector can start feeding the store
# without any existing code path changing behaviour.


def _validate_iso_date(value: object, field_name: str) -> str:
    if not isinstance(value, str) or len(value.strip()) != 10:
        raise ValueError(f"{field_name} must be an ISO YYYY-MM-DD date, got {value!r}")
    return date.fromisoformat(value.strip()).isoformat()


def _validate_positive_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a positive finite number, got {value!r}")
    num = float(value)
    if not math.isfinite(num) or num <= 0:
        raise ValueError(f"{field_name} must be > 0, got {value!r}")
    return num


def sku_attributes(
    sku_code: str,
    *,
    title: str | None = None,
    unit_cost: object | None = None,
    list_price: object | None = None,
    gtin: object = ABSENT,
    taxonomy_code: object = ABSENT,
    base_uom: object = ABSENT,
    first_production_date: object = ABSENT,
    end_of_life_date: object = ABSENT,
    shelf_life_days: object = ABSENT,
) -> dict[str, Any]:
    """Canonical SKU attributes from loose connector values.

    Money arrives from connector DTOs as ``float`` (see
    ``src.connectors.Product``) and is converted through ``str`` so binary
    floating point never reaches a stored monetary value: ``Decimal(0.1)`` is
    not 0.1, ``Decimal("0.1")`` is. Omitted values are left out entirely rather
    than sent as ``None`` - "this source did not report cost" and "this source
    says cost is nothing" are different claims and must not collapse.
    """
    attributes: dict[str, Any] = {"sku_code": sku_code}
    if title is not None:
        attributes["title"] = title
    if unit_cost is not None:
        attributes["unit_cost"] = to_decimal(unit_cost)
    if list_price is not None:
        attributes["list_price"] = to_decimal(list_price)
    if gtin is not ABSENT:
        if gtin is None:
            attributes["gtin"] = None
        else:
            cleaned_gtin = str(gtin).strip()
            if not is_valid_gtin(cleaned_gtin):
                raise ValueError(f"invalid GTIN/EAN check digit: {gtin!r}")
            attributes["gtin"] = cleaned_gtin
    if taxonomy_code is not ABSENT:
        if not isinstance(taxonomy_code, str) or not taxonomy_code.strip():
            raise ValueError(f"taxonomy_code must be a non-empty string, got {taxonomy_code!r}")
        attributes["taxonomy_code"] = taxonomy_code.strip()
    if base_uom is not ABSENT:
        if not isinstance(base_uom, str) or not base_uom.strip():
            raise ValueError(f"base_uom must be a non-empty string, got {base_uom!r}")
        attributes["base_uom"] = base_uom.strip().upper()
    if first_production_date is not ABSENT:
        attributes["first_production_date"] = _validate_iso_date(
            first_production_date, "first_production_date"
        )
    if end_of_life_date is not ABSENT:
        attributes["end_of_life_date"] = (
            None
            if end_of_life_date is None
            else _validate_iso_date(end_of_life_date, "end_of_life_date")
        )
    if shelf_life_days is not ABSENT:
        attributes["shelf_life_days"] = (
            None
            if shelf_life_days is None
            else _validate_positive_float(shelf_life_days, "shelf_life_days")
        )
    return attributes


def _set_optional_choice(
    attributes: dict[str, Any],
    field_name: str,
    value: object,
    allowed: frozenset[str],
    *,
    allow_none: bool = True,
) -> None:
    if value is ABSENT:
        return
    if allow_none and value is None:
        attributes[field_name] = None
        return
    parsed = str(value).strip().upper()
    if parsed not in allowed:
        raise ValueError(f"{field_name} must be one of {sorted(allowed)}, got {value!r}")
    attributes[field_name] = parsed


def _apply_optional_site_numerics(
    attributes: dict[str, Any],
    downtime_cost_per_hour: object,
    channel_shelf_life_min_pct: object,
) -> None:
    if downtime_cost_per_hour is not ABSENT:
        if downtime_cost_per_hour is None:
            attributes["downtime_cost_per_hour"] = None
        else:
            dec = to_decimal(downtime_cost_per_hour)
            if dec < 0:
                raise ValueError(
                    f"downtime_cost_per_hour must be >= 0, got {downtime_cost_per_hour!r}"
                )
            attributes["downtime_cost_per_hour"] = dec
    if channel_shelf_life_min_pct is not ABSENT:
        if channel_shelf_life_min_pct is None:
            attributes["channel_shelf_life_min_pct"] = None
        else:
            pct = _validate_positive_float(channel_shelf_life_min_pct, "channel_shelf_life_min_pct")
            if pct > 1.0:
                raise ValueError(f"channel_shelf_life_min_pct must be in (0, 1], got {pct!r}")
            attributes["channel_shelf_life_min_pct"] = pct


def sku_site_attributes(
    sku_nosilo_id: str,
    location_nosilo_id: str,
    *,
    operational_role: object = ABSENT,
    criticality_tier: object = ABSENT,
    downtime_cost_per_hour: object = ABSENT,
    storage_security_zone: object = ABSENT,
    channel_shelf_life_min_pct: object = ABSENT,
) -> dict[str, Any]:
    """Canonical contextual attributes for a ``sku_site`` entity."""
    if not isinstance(sku_nosilo_id, str) or not sku_nosilo_id.strip():
        raise ValueError("sku_nosilo_id must be a non-empty string")
    if not isinstance(location_nosilo_id, str) or not location_nosilo_id.strip():
        raise ValueError("location_nosilo_id must be a non-empty string")

    attributes: dict[str, Any] = {
        "sku_nosilo_id": sku_nosilo_id,
        "location_nosilo_id": location_nosilo_id,
    }
    _set_optional_choice(
        attributes, "operational_role", operational_role, OPERATIONAL_ROLES, allow_none=False
    )
    _set_optional_choice(attributes, "criticality_tier", criticality_tier, CRITICALITY_TIERS)
    _set_optional_choice(
        attributes, "storage_security_zone", storage_security_zone, SECURITY_ZONES
    )
    _apply_optional_site_numerics(
        attributes, downtime_cost_per_hour, channel_shelf_life_min_pct
    )
    return attributes


def observe_sku_site(
    store: SqliteEntityStore,
    sku_nosilo_id: str,
    location_nosilo_id: str,
    *,
    system: str,
    source_entity: str = "sku_site",
    source_id: str | None = None,
    recorded_at: str | None = None,
    valid_from: str | None = None,
    trust: float = 1.0,
    change_reason: str = "",
    operational_role: object = ABSENT,
    criticality_tier: object = ABSENT,
    downtime_cost_per_hour: object = ABSENT,
    storage_security_zone: object = ABSENT,
    channel_shelf_life_min_pct: object = ABSENT,
) -> ObserveResult:
    """Record a contextual ``sku_site`` observation."""
    attrs = sku_site_attributes(
        sku_nosilo_id,
        location_nosilo_id,
        operational_role=operational_role,
        criticality_tier=criticality_tier,
        downtime_cost_per_hour=downtime_cost_per_hour,
        storage_security_zone=storage_security_zone,
        channel_shelf_life_min_pct=channel_shelf_life_min_pct,
    )
    sid = source_id or f"{sku_nosilo_id}:{location_nosilo_id}"
    return store.observe(
        SKU_SITE.name,
        SourceRef(system=system, entity=source_entity, id=sid),
        attrs,
        valid_from=valid_from,
        recorded_at=recorded_at,
        trust=trust,
        change_reason=change_reason,
    )


def observe_product(
    store: SqliteEntityStore,
    product: Any,
    *,
    system: str,
    source_entity: str,
    source_id: str | None = None,
    recorded_at: str | None = None,
    trust: float = 1.0,
) -> ObserveResult:
    """Record a ``src.connectors.Product`` as an observation of a SKU entity.

    ``source_id`` defaults to the SKU code because several connectors key their
    catalogue that way; pass the system's own primary key when it has one
    (Odoo's numeric ``product.product`` id, a Shopify variant id) so the xref
    survives a SKU recode.
    """
    reference = SourceRef(system=system, entity=source_entity, id=source_id or product.sku)
    return store.observe(
        SKU.name,
        reference,
        sku_attributes(
            product.sku,
            title=getattr(product, "title", None),
            unit_cost=_reported_money(getattr(product, "cost", None)),
            list_price=_reported_money(getattr(product, "price", None)),
        ),
        recorded_at=recorded_at,
        trust=trust,
    )


def _reported_money(value: object | None) -> object | None:
    """Treat a non-positive amount from a connector DTO as "not reported".

    ``src.connectors.Product.cost`` defaults to ``0.0``, so a storefront that
    simply does not track cost is indistinguishable from one asserting the cost
    is zero - and the second reading would let a Shopify read write a zero book
    cost over a real one for as long as it took the ERP to speak. A genuinely
    free item is rare, and cost is owned by the ERP anyway, so dropping the
    claim is the safer half of the trade.
    """
    if value is None:
        return None
    return value if to_decimal(value) > 0 else None


def observe_attributes(
    store: SqliteEntityStore,
    entity_type: str,
    *,
    system: str,
    source_entity: str,
    source_id: str,
    attributes: Mapping[str, Any],
    valid_from: str | None = None,
    recorded_at: str | None = None,
    trust: float = 1.0,
    change_reason: str = "",
) -> ObserveResult:
    """Generic escape hatch for sources without a typed DTO (Excel, manual entry)."""
    return store.observe(
        entity_type,
        SourceRef(system=system, entity=source_entity, id=source_id),
        attributes,
        valid_from=valid_from,
        recorded_at=recorded_at,
        trust=trust,
        change_reason=change_reason,
    )
