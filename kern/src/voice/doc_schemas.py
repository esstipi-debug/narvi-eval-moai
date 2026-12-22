"""Logistics document field maps (capability M16, credential-free).

The 12 document types the voice agent reads, and the high-value fields to extract
from each. A shared base (shipper/consignee/notify/hs_code/weight/incoterm) recurs
across docs. The doc-reader (Claude PDF + citations) extracts to these schemas; this
module is just the structure + field map, so it needs no credentials to build/test.
Reference: research field map (BOL, invoice, packing list, PO, ASN, POD, customs,
arrival notice, freight invoice, certificate of origin, AWB, booking).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

FieldType = Literal["string", "number", "date", "lines", "string_list"]

_SHARED = ("shipper", "consignee", "notify_party", "hs_code", "gross_weight", "incoterm")


@dataclass(frozen=True)
class DocField:
    name: str
    required: bool = False
    description: str = ""
    field_type: FieldType = "string"


@dataclass(frozen=True)
class DocSchema:
    doc_type: str
    title: str
    fields: tuple[DocField, ...]
    notes: str = ""


def _f(spec: tuple) -> tuple[DocField, ...]:
    return tuple(DocField(*s) if isinstance(s, tuple) else DocField(s) for s in spec)


_DOC_SCHEMAS: dict[str, DocSchema] = {
    "bill_of_lading": DocSchema("bill_of_lading", "Bill of Lading (Ocean)", _f((
        ("bl_no", True), ("booking_no", False), ("container_no", True), ("seal_no", False),
        ("vessel_voyage", True), ("pol", True), ("pod", True),
        ("etd", False, "", "date"), ("eta", False, "", "date"),
        "freight_terms", ("on_board_date", False, "", "date"), "is_negotiable",
        "shipper", "consignee", "notify_party", "hs_code",
        ("gross_weight", False, "", "number"), "incoterm",
    )), notes="MBL vs HBL differ only in shipper/consignee/notify; Sea Waybill drops # originals."),
    "commercial_invoice": DocSchema("commercial_invoice", "Commercial Invoice", _f((
        ("invoice_no", True), ("invoice_date", True, "", "date"), "seller", "buyer", "po_ref",
        "country_of_origin", "incoterm", "currency",
        ("line_items", False, "Line items with sku, description, qty, unit_price, line_total, hs_code", "lines"),
        ("total_value", False, "", "number"), ("total_qty", False, "", "number"),
        ("freight", False, "", "number"), ("insurance", False, "", "number"),
        "payment_terms", "hs_code", "rut_importador",
        ("dolar_aduanero", False, "", "number"), "uninsured",
    ))),
    "packing_list": DocSchema("packing_list", "Packing List", _f((
        ("pl_no", False), "linked_invoice", "linked_po",
        ("carton_count", False, "", "number"), ("units_per_carton", False, "", "number"),
        ("total_qty", False, "", "number"), "sku_upc",
        ("net_weight", False, "", "number"), ("gross_weight", False, "", "number"),
        "carton_dims", ("total_cbm", False, "", "number"),
        ("pallet_ids", False, "List of pallet IDs or SSCCs", "string_list"),
        ("line_items", False, "Line items with sku, qty, cartons, gross_weight, net_weight, cbm", "lines"),
    ))),
    "purchase_order": DocSchema("purchase_order", "Purchase Order", _f((
        ("po_no", True), ("po_date", True, "", "date"), "buyer", "supplier_id", "ship_to",
        ("requested_ship_date", False, "", "date"), ("cancel_date", False, "", "date"),
        ("line_items", False, "Ordered SKU lines", "lines"), "currency", "incoterm",
        "payment_terms", ("total_value", False, "", "number"),
    ))),
    "asn": DocSchema("asn", "Advance Shipping Notice (EDI 856)", _f((
        ("shipment_id", True), "bl_no", "carrier_scac", ("ship_date", False, "", "date"),
        "ship_from", "ship_to", "po_no", "pallet_sscc", "carton_gtin", "sku_upc",
        ("qty_shipped", False, "", "number"), "lot_serial",
    )), notes="Hierarchical: Shipment -> Order -> Tare(pallet SSCC) -> Pack(carton) -> Item."),
    "delivery_note_pod": DocSchema("delivery_note_pod", "Delivery Note / Proof of Delivery", _f((
        ("delivery_note_no", False), ("delivery_datetime", False, "", "date"), "linked_order", "consignee",
        "actual_location", "qty_received_vs_ordered", "exception_notes",
        ("recipient_signature", False), "driver_carrier", "pro_no",
    ))),
    "customs_entry": DocSchema("customs_entry", "Customs Entry / CBP 7501 / DIN Chile", _f((
        ("entry_no", True), "entry_type", "importer_of_record", "ultimate_consignee",
        "port_of_entry", "country_of_origin", "bl_or_awb_no", ("hts_code", True),
        ("entered_value", False, "", "number"), ("duty_rate", False, "", "number"),
        ("duty_amount", False, "", "number"), ("mpf", False, "", "number"),
        ("hmf", False, "", "number"), ("add_cvd", False, "", "number"),
        ("gross_weight", False, "", "number"),
        "rut_importador", ("dolar_aduanero", False, "", "number"),
        "codigo_acuerdo_tlc", ("cif_value", False, "", "number"),
        ("vat_amount", False, "", "number"), "almacenista", "visto_bueno",
    ))),
    "arrival_notice": DocSchema("arrival_notice", "Arrival Notice", _f((
        ("an_no", False), ("bl_no", True), "vessel_voyage", "pod", ("eta", True, "", "date"),
        ("discharge_date", False, "", "date"),
        "container_no", "seal_no", "consignee", "cargo_description",
        ("packages", False, "", "number"), ("last_free_day", True, "", "date"),
        "charges_due", "release_status",
    )), notes="last_free_day is the demurrage trigger the agent must surface."),
    "freight_invoice": DocSchema("freight_invoice", "Freight Invoice (EDI 210)", _f((
        ("freight_invoice_no", True), ("freight_invoice_date", False, "", "date"), "carrier_scac", "bill_to",
        "bl_or_awb_no", "pro_no", "origin", "destination", "container_size",
        ("charge_lines", False, "Freight and local charge breakdown lines", "lines"),
        ("chargeable_weight", False, "", "number"), "currency",
        ("total", False, "", "number"), "freight_terms",
    ))),
    "certificate_of_origin": DocSchema("certificate_of_origin", "Certificate of Origin", _f((
        ("cert_no", False), ("cert_date", False, "", "date"), "exporter", "consignee",
        ("country_of_origin", True), "goods_description", "hs_code", "qty_weight",
        "invoice_ref", "issuing_authority", "origin_criterion", "blanket_period",
    )), notes="USMCA preferential needs 9 elements; no form required."),
    "air_waybill": DocSchema("air_waybill", "Air Waybill (AWB)", _f((
        ("awb_no", True), "issuing_carrier", "shipper", "consignee", "agent",
        "origin_airport", "destination_airport", "routing",
        ("pieces", False, "", "number"), ("gross_weight", False, "", "number"),
        ("chargeable_weight", True, "", "number"), ("rate", False, "", "number"),
        ("total", False, "", "number"), "hs_code",
        ("declared_value", False, "", "number"), "charge_code",
    )), notes="AWB no. = 3-digit prefix - 7-digit serial - 1 check digit. MAWB vs HAWB."),
    "booking_confirmation": DocSchema("booking_confirmation", "Booking Confirmation", _f((
        ("booking_no", True), "booking_status", "carrier_scac", "shipper", "vessel_voyage",
        "pol", "pod", ("etd", False, "", "date"), ("eta", False, "", "date"),
        ("vgm_cutoff", False), ("doc_si_cutoff", False), "gate_in_cutoff",
        "container_qty_type", "commodity", "hs_code", "freight_terms", "incoterm",
    )), notes="Cut-offs (VGM / SI / gate-in) are the time-critical fields."),
}

DOC_TYPES = tuple(_DOC_SCHEMAS.keys())


def list_doc_schemas() -> list[str]:
    return list(_DOC_SCHEMAS.keys())


def get_doc_schema(doc_type: str) -> DocSchema:
    if doc_type not in _DOC_SCHEMAS:
        raise KeyError(f"unknown document type: {doc_type}")
    return _DOC_SCHEMAS[doc_type]


def required_fields(schema: DocSchema) -> list[str]:
    return [f.name for f in schema.fields if f.required]
