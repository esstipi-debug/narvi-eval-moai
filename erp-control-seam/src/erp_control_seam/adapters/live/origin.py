"""How a seam origin (`NARVI:bill-…`, `NARVI:dpo-…`) is written into an ERP field and read back.

Origins come from `ledger_types.build_staged`: `NARVI:` + a key prefix (`bill-` for a vendor bill,
`dpo-` for a draft purchase order) + hex. Many ERP key fields refuse a colon (NetSuite external IDs
take only letters, digits, underscores and hyphens), so the colon is written as an underscore. The
mapping is exact both ways for every origin this system makes; anything else is refused, never
squeezed into shape.
"""

from __future__ import annotations

import re

from ...wire import LedgerOperation
from ..port import WritebackExecutionError

_ORIGIN = re.compile(r"NARVI:(?P<key>(?:bill|dpo)-[A-Za-z0-9-]{1,52})")
_TOKEN = re.compile(r"NARVI_(?P<key>(?:bill|dpo)-[A-Za-z0-9-]{1,52})")


def encode_origin(origin_ref: str) -> str:
    match = _ORIGIN.fullmatch(origin_ref)
    if match is None:
        raise WritebackExecutionError("ORIGIN_REF_NOT_ENCODABLE", f"{origin_ref!r} is not an origin this seam makes.")
    return f"NARVI_{match['key']}"


def decode_origin(token: str | None) -> str | None:
    """The origin an ERP field holds, or None when it holds anything else."""
    match = _TOKEN.fullmatch(token) if isinstance(token, str) else None
    return None if match is None else f"NARVI:{match['key']}"


def kind_of_origin(origin_ref: str) -> LedgerOperation:
    match = _ORIGIN.fullmatch(origin_ref)
    if match is None:
        raise WritebackExecutionError("ORIGIN_REF_NOT_ENCODABLE", f"{origin_ref!r} is not an origin this seam makes.")
    return LedgerOperation.POST_VENDOR_BILL if match["key"].startswith("bill-") else LedgerOperation.CREATE_DRAFT_PO
