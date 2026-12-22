"""The one reader of export rows: every field taken exactly, in the declared format, or the row is rejected.

`ExportNormalizer` is the engine every ERP's Level-0 module uses. An ERP module only says which
column holds which field (`DEFAULT_COLUMNS`) and how its bill statuses read (`BILL_STATUS`).

Per row, all or nothing: a row with one unreadable field goes whole to `l0_rejections`, one entry
per field that failed, with its source file and line. Per document too: a document with one
unreadable line (DOCUMENT_PARTLY_UNREADABLE) or with lines in two currencies
(MIXED_CURRENCY_IN_DOCUMENT) is rejected whole. An agreed price belongs to no document: each row is
read alone, and one whose validity ends before it starts is rejected (VALIDITY_ENDS_BEFORE_START).
A vendor name is never stored: it is replaced by a keyed hash, and a rejection never repeats it.
What a rejection does repeat of a cell is cut short and can never start like a spreadsheet formula.
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import re
import sqlite3
import unicodedata
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

from ...tx import sqlite_tx
from ..live.jsonwire import JsonWireError, loads_exact
from ..money import MoneyError, currency_exponent, price_e6, quantity_e4, to_minor
from .canonical import insert_rows
from .contract import (
    ADJUSTMENT_LINES,
    AGREED_PRICES,
    APPROVAL_STEPS,
    BILL_LINES,
    PO_LINES,
    RECEIPT_LINES,
    STEP_CLASSES,
    Level0Error,
    Level0Options,
    Level0Sources,
    NormalizationReport,
)


MAX_SOURCE_BYTES = 256 * 1024 * 1024
MAX_COLUMNS = 512  # an export wider than this is not a ledger export, and every row would hold that many cells
MAX_ECHO = 160  # characters of a cell a rejection may repeat
MAX_JSON_EXPONENT = 40  # a JSON number further from the decimal point than this is not a ledger value
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


@dataclass(frozen=True)
class FieldSpec:
    name: str
    # text | qty | signed_qty | price | amount | currency | date | timestamp_utc | step_class | vendor | bill_status
    kind: str
    required: bool


def _fields(*specs: tuple[str, str, bool]) -> tuple[FieldSpec, ...]:
    return tuple(FieldSpec(*spec) for spec in specs)


# Currency comes first in each spec: an amount is read in its row's currency.
TABLE_SPECS: dict[str, tuple[FieldSpec, ...]] = {
    PO_LINES: _fields(
        ("currency", "currency", True), ("po_key", "text", True), ("document_number", "text", False),
        ("vendor_key", "vendor", True), ("sku", "text", True), ("qty_e4", "qty", True),
        ("unit_price_e6", "price", True), ("amount_minor", "amount", True), ("created_date", "date", True),
        ("site_id", "text", False), ("status", "text", False),
    ),
    RECEIPT_LINES: _fields(
        ("receipt_key", "text", True), ("po_key", "text", False), ("vendor_key", "vendor", False),
        ("sku", "text", True), ("qty_e4", "qty", True), ("received_date", "date", True), ("site_id", "text", False),
    ),
    BILL_LINES: _fields(
        ("currency", "currency", True), ("bill_key", "text", True), ("vendor_key", "vendor", True),
        ("bill_number", "text", True), ("po_key", "text", False), ("sku", "text", False), ("qty_e4", "qty", False),
        ("unit_price_e6", "price", False), ("amount_minor", "amount", True), ("bill_date", "date", True),
        ("status", "bill_status", False),
    ),
    ADJUSTMENT_LINES: _fields(
        ("adjustment_key", "text", True), ("sku", "text", True), ("qty_e4", "signed_qty", True),
        ("adjusted_date", "date", True), ("reason", "text", False), ("posted_by", "person", False),
        ("site_id", "text", False),
    ),
    # A blank validity is open on that side; the assertions that read these need both columns in the file.
    AGREED_PRICES: _fields(
        ("currency", "currency", True), ("agreement_key", "text", False), ("vendor_key", "vendor", True),
        ("sku", "text", True), ("unit_price_e6", "price", True), ("valid_from", "date", False),
        ("valid_to", "date", False),
    ),
    # Workflow transition / approval-queue step; step_class and calendar are checked by P2P_9 / latency_cost.
    APPROVAL_STEPS: _fields(
        ("step_key", "text", True), ("po_key", "text", False), ("sku", "text", False),
        ("step_class", "step_class", False), ("started_at_utc", "timestamp_utc", True),
        ("ended_at_utc", "timestamp_utc", True), ("actor_key", "person", False), ("calendar", "text", False),
    ),
}  # fmt: skip
DOCUMENT_KEY = {  # an export with no entry here holds no documents: each of its rows stands alone
    PO_LINES: "po_key",
    RECEIPT_LINES: "receipt_key",
    BILL_LINES: "bill_key",
    ADJUSTMENT_LINES: "adjustment_key",
}

_DATES = {
    "ISO": re.compile(r"(?P<y>[0-9]{4})-(?P<m>[0-9]{2})-(?P<d>[0-9]{2})"),
    "MDY": re.compile(r"(?P<m>[0-9]{1,2})/(?P<d>[0-9]{1,2})/(?P<y>[0-9]{4})"),
    "DMY": re.compile(r"(?P<d>[0-9]{1,2})/(?P<m>[0-9]{1,2})/(?P<y>[0-9]{4})"),
}
_ISO_TS_TZ = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|[+-][0-9]{2}:[0-9]{2})")
_ISO_TS_NAIVE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}")


class FieldRejected(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def read_date(text: str, date_format: str) -> str:
    match = _DATES[date_format].fullmatch(text.strip())
    if match is None:
        raise FieldRejected("DATE_UNREADABLE", f"{text!r} is not a {date_format} date.")
    try:
        return date(int(match["y"]), int(match["m"]), int(match["d"])).isoformat()
    except ValueError as impossible:
        raise FieldRejected("DATE_UNREADABLE", f"{text!r} is not a real day.") from impossible


def read_timestamp_utc(text: str) -> str:
    """Parse an ISO-8601 timestamp with an explicit UTC offset and normalize it to `YYYY-MM-DDTHH:MM:SSZ`."""
    cleaned = text.strip()
    if _ISO_TS_NAIVE.fullmatch(cleaned):
        raise FieldRejected("TIMESTAMP_NAIVE", f"{text!r} has no UTC offset; naive timestamps are refused.")
    if not _ISO_TS_TZ.fullmatch(cleaned):
        raise FieldRejected("TIMESTAMP_UNREADABLE", f"{text!r} is not an ISO-8601 UTC timestamp.")
    try:
        parsed = datetime.fromisoformat(cleaned).astimezone(timezone.utc)
    except ValueError as impossible:
        raise FieldRejected("TIMESTAMP_UNREADABLE", f"{text!r} is not a real timestamp.") from impossible
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_step_class(raw: str) -> str:
    value = raw.strip().upper()
    if value not in STEP_CLASSES:
        raise FieldRejected("STEP_CLASS_UNKNOWN", f"{raw!r} must be one of {STEP_CLASSES}.")
    return value


def _read_currency(raw: str) -> str:
    try:
        currency_exponent(raw)
    except MoneyError as unknown:
        raise FieldRejected(unknown.code, unknown.detail) from unknown
    return raw.strip().upper()


def keyed_name(raw: str, salt: bytes | None) -> str:
    """A name, replaced by a keyed hash of its normalized form; the name itself is never stored.

    Normalized: Unicode NFKC, runs of whitespace collapsed, case folded, so "ACME  Pty" and "acme pty"
    are one name to the checks that compare them.
    """
    normalized = " ".join(unicodedata.normalize("NFKC", raw).split()).casefold()
    return f"h:{hmac.new(salt or b'', normalized.encode('utf-8'), hashlib.sha256).hexdigest()[:24]}"


def vendor_key(raw: str, options: Level0Options, erp: str) -> str:
    """An internal id is kept as `<erp>:<id>`; a name becomes a keyed hash, never stored."""
    if options.vendor_column_holds == "id":
        return f"{erp}:{raw.strip()}"
    return keyed_name(raw, options.vendor_salt)


def person_key(raw: str, options: Level0Options) -> str:
    """Who posted: a user id is kept as written; a person's name becomes a keyed hash, never stored."""
    return raw.strip() if options.person_column_holds == "id" else keyed_name(raw, options.vendor_salt)


def _safe_echo(text: str) -> str:
    """What a rejection repeats of a cell: short, and never something a spreadsheet would run as a formula."""
    clipped = text if len(text) <= MAX_ECHO else f"{text[:MAX_ECHO]}…"
    return f"'{clipped}" if clipped.startswith(_FORMULA_START) else clipped


def _json_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        if not value.is_finite() or abs(value.adjusted()) > MAX_JSON_EXPONENT:
            return "NUMBER_OUT_OF_RANGE"  # read later as an unreadable number, in scope
        return format(value, "f")
    return str(value)


def _number(kind: str, text: str, currency: str | None) -> int:
    try:
        if kind == "price":
            value = price_e6(text)
        elif kind == "amount":
            if currency is None:
                raise FieldRejected("AMOUNT_WITHOUT_CURRENCY", "The row's currency could not be read.")
            value = to_minor(text, currency)
        else:
            value = quantity_e4(text)
    except MoneyError as unreadable:
        raise FieldRejected(unreadable.code, unreadable.detail) from unreadable
    if kind == "signed_qty":
        if value == 0:
            raise FieldRejected("ZERO_QUANTITY", "An adjustment of zero adjusts nothing.")
        return value
    if value < 0 or (kind == "qty" and value == 0):
        raise FieldRejected("NOT_POSITIVE", f"{text!r} must be above zero here.")
    return value


@dataclass(frozen=True)
class _Reader:
    options: Level0Options
    erp: str
    bill_status: Mapping[str, str]

    def blank(self, spec: FieldSpec) -> object:
        """What an empty cell (or a column the export does not carry) reads as."""
        if spec.kind == "currency" and self.options.home_currency:
            return self.options.home_currency  # declared by the caller: a blank is the home currency
        if spec.required:
            raise FieldRejected("FIELD_MISSING", "Empty where a value is required.")
        return "LIVE" if spec.kind == "bill_status" else None

    def field(self, spec: FieldSpec, raw: str | None, currency: str | None) -> object:
        if raw is None or not raw.strip():
            return self.blank(spec)
        if spec.kind in ("qty", "signed_qty", "price", "amount"):
            return _number(spec.kind, raw, currency)
        readers = {
            "currency": _read_currency,
            "date": lambda text: read_date(text, self.options.date_format),
            "timestamp_utc": read_timestamp_utc,
            "step_class": _read_step_class,
            "vendor": lambda text: vendor_key(text, self.options, self.erp),
            "person": lambda text: person_key(text, self.options),
            "bill_status": lambda text: self.bill_status.get(text.strip().casefold(), "LIVE"),
        }
        reader = readers.get(spec.kind)
        return reader(raw) if reader is not None else raw.strip()


def _cells_from_json(text: str, name: str) -> tuple[list[str], list[tuple[int, list[str]]]]:
    try:
        records = loads_exact(text)
    except JsonWireError as broken:
        raise Level0Error("SOURCE_UNREADABLE", f"{name}: {broken.detail}") from broken
    if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
        raise Level0Error("SOURCE_UNREADABLE", f"{name}: expected a list of flat objects.")
    header = list(dict.fromkeys(key for record in records for key in record))
    _require_width(header, name)  # before every record is given one cell per key the file names
    rows = []
    for position, record in enumerate(records, start=1):
        cells = []
        for key in header:
            value = record.get(key)
            if isinstance(value, bool) or (value is not None and not isinstance(value, (str, int, Decimal))):
                raise Level0Error("SOURCE_UNREADABLE", f"{name}: object {position} holds a nested or boolean value.")
            cells.append(_json_cell(value))
        rows.append((position, cells))
    return header, rows


def read_source(path: Path) -> tuple[list[str], list[tuple[int, list[str]]]]:
    """Header and rows (with their line number) of one export; Excel is refused, not converted."""
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm", ".xls"):
        raise Level0Error("EXCEL_NOT_READ", f"{path.name}: export it as CSV; Excel numeric cells arrive as floats.")
    if suffix not in (".csv", ".txt", ".json"):
        raise Level0Error("SOURCE_FORMAT_UNKNOWN", f"{path.name}: only CSV and JSON exports are read.")
    if path.stat().st_size > MAX_SOURCE_BYTES:
        raise Level0Error("SOURCE_TOO_LARGE", f"{path.name}: above {MAX_SOURCE_BYTES} bytes; split the export.")
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as undecodable:
        raise Level0Error("SOURCE_NOT_UTF8", f"{path.name}: not UTF-8 ({undecodable.reason}).") from undecodable
    if path.suffix.lower() == ".json":
        return _cells_from_json(text, path.name)
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        header = [cell.strip() for cell in next(reader, [])]
        _require_width(header, path.name)
        rows = [(reader.line_num, row) for row in reader if any(cell.strip() for cell in row)]
    except csv.Error as broken:
        raise Level0Error("SOURCE_UNREADABLE", f"{path.name}, line {reader.line_num}: {broken}.") from broken
    return header, rows


def _require_width(header: list[str], name: str) -> None:
    if len(header) > MAX_COLUMNS:
        raise Level0Error("SOURCE_TOO_WIDE", f"{name}: {len(header)} columns, above {MAX_COLUMNS}.")


def _rejection(kind: str, source: str, line: int, column: str, code: str, detail: str, key: object) -> dict:
    return {"kind": kind, "source": source, "source_row": line, "column_name": column, "code": code,
            "detail": _safe_echo(detail), "document_key": None if key is None else str(key)}  # fmt: skip


def _echoed(rejection: dict) -> dict:
    """What is stored of a rejection: every text that came from the file cut short and never formula-like."""
    key = rejection["document_key"]
    return {**rejection, "source": _safe_echo(rejection["source"]), "column_name": _safe_echo(rejection["column_name"]),
            "document_key": None if key is None else _safe_echo(key)}  # fmt: skip


def _split_partly_unreadable(kind: str, accepted: list[dict], rejections: list[dict]) -> tuple[list[dict], list[dict]]:
    """A document with one unreadable line is rejected whole: its other lines alone would undercount it."""
    key = DOCUMENT_KEY[kind]
    broken = {rejection["document_key"] for rejection in rejections if rejection["document_key"] is not None}
    moved = [
        _rejection(kind, row["source"], row["source_row"], "*", "DOCUMENT_PARTLY_UNREADABLE",
                   f"another line of document {row[key]} could not be read", row[key])  # fmt: skip
        for row in accepted
        if str(row[key]) in broken
    ]
    return [row for row in accepted if str(row[key]) not in broken], moved


def _split_mixed_currency(kind: str, accepted: list[dict]) -> tuple[list[dict], list[dict]]:
    """Documents whose lines carry more than one currency are rejected whole."""
    key = DOCUMENT_KEY[kind]
    currencies: dict[object, set[str]] = defaultdict(set)
    for row in accepted:
        if "currency" in row:
            currencies[row[key]].add(row["currency"])
    mixed = {document for document, codes in currencies.items() if len(codes) > 1}
    rejected = [
        _rejection(
            kind,
            row["source"],
            row["source_row"],
            "currency",
            "MIXED_CURRENCY_IN_DOCUMENT",
            f"document {row[key]} carries {sorted(currencies[row[key]])}",
            row[key],
        )  # fmt: skip
        for row in accepted
        if row[key] in mixed
    ]
    return [row for row in accepted if row[key] not in mixed], rejected


class ExportNormalizer:
    """Level-0 normalizer: `normalize` writes one run's exports into a canonical database."""

    erp: ClassVar[str]
    DEFAULT_COLUMNS: ClassVar[Mapping[str, Mapping[str, str]]]
    BILL_STATUS: ClassVar[Mapping[str, str]] = {}

    def __init__(self, options: Level0Options) -> None:
        self.options = options
        self._reader = _Reader(options, self.erp, self.BILL_STATUS)

    def columns(self, kind: str) -> dict[str, str]:
        return {**self.DEFAULT_COLUMNS[kind], **self.options.column_overrides.get(kind, {})}

    def normalize(self, sources: Level0Sources, conn: sqlite3.Connection) -> NormalizationReport:
        provided = sources.provided()
        accepted, rejected, present = {}, {}, {}
        with sqlite_tx(conn):
            if conn.execute("SELECT 1 FROM l0_meta LIMIT 1").fetchone() is not None:
                raise Level0Error("CANONICAL_DB_NOT_EMPTY", "One run per canonical database.")
            for kind, path in provided.items():
                accepted[kind], rejected[kind], present[kind] = self._normalize_source(conn, kind, path)
            meta = {
                "erp": self.erp,
                "date_format": self.options.date_format,
                "vendor_keying": self.options.vendor_column_holds,
                "provided": ",".join(sorted(provided)),
                # which fields each export carried: an assertion that needs one it lacks is NOT_EVALUABLE
                **{f"columns:{kind}": ",".join(names) for kind, names in present.items()},
            }
            conn.executemany("INSERT INTO l0_meta (key, value) VALUES (?, ?)", sorted(meta.items()))
        return NormalizationReport(self.erp, tuple(sorted(provided)), accepted, rejected)

    def _normalize_source(self, conn: sqlite3.Connection, kind: str, path: Path) -> tuple[int, int, list[str]]:
        header, rows = read_source(path)
        specs, columns = TABLE_SPECS[kind], self.columns(kind)
        home = self.options.home_currency
        absent = [
            f"{columns.get(s.name)!r} ({s.name})"
            for s in specs
            if s.required and columns.get(s.name) not in header and not (s.kind == "currency" and home)
        ]
        if absent:
            raise Level0Error("MISSING_CRITICAL_COLUMN", f"{path.name} has no column {', '.join(absent)}.")
        repeated = sorted({columns[s.name] for s in specs if s.name in columns and header.count(columns[s.name]) > 1})
        if repeated:
            raise Level0Error("DUPLICATE_COLUMN", f"{path.name} names {repeated} twice; which one counts is a guess.")
        index = {spec.name: header.index(columns[spec.name]) for spec in specs if columns.get(spec.name) in header}
        document = DOCUMENT_KEY.get(kind)
        accepted, rejections, lines = [], [], defaultdict(int)
        for line, cells in rows:
            row, problems = self._read_row(specs, index, cells, len(header))
            key = row.get(document) if document else None
            if problems:
                rejections += [_rejection(kind, path.name, line, *problem, key) for problem in problems]
                continue
            lines[key] += 1
            accepted.append({**row, "line_no": lines[key], "source": path.name, "source_row": line})
        if document:  # a document is read whole or not at all; a row that stands alone is its own judge
            accepted, partly = _split_partly_unreadable(kind, accepted, rejections)
            accepted, mixed = _split_mixed_currency(kind, accepted)
            rejections += partly + mixed
        insert_rows(conn, kind, accepted)
        conn.executemany(
            "INSERT INTO l0_rejections (kind, source, source_row, column_name, code, detail, document_key) "
            "VALUES (:kind, :source, :source_row, :column_name, :code, :detail, :document_key)",
            [_echoed(rejection) for rejection in rejections],
        )
        carried = sorted({*index, *(["currency"] if home and any(s.kind == "currency" for s in specs) else [])})
        return len(accepted), len(rejections), carried

    def _read_row(
        self, specs: tuple[FieldSpec, ...], index: dict[str, int], cells: list[str], width: int
    ) -> tuple[dict, list[tuple[str, str, str]]]:
        if len(cells) != width:
            return {}, [("*", "ROW_SHAPE", f"{len(cells)} cells under {width} columns")]
        row: dict = {}
        problems: list[tuple[str, str, str]] = []
        for spec in specs:
            raw = cells[index[spec.name]] if spec.name in index else None
            try:
                row[spec.name] = self._reader.field(spec, raw, row.get("currency"))
            except FieldRejected as rejected:
                detail = rejected.detail if spec.kind != "vendor" else "vendor value not stored"
                problems.append((spec.name, rejected.code, detail))
        return row, problems + _validity_problems(row) + _timing_problems(row)


def _validity_problems(row: dict) -> list[tuple[str, str, str]]:
    """A price in force until before the day it starts is in force on no day: a slip, never an agreement."""
    start, end = row.get("valid_from"), row.get("valid_to")
    if start is not None and end is not None and end < start:
        return [("valid_to", "VALIDITY_ENDS_BEFORE_START", f"in force from {start} to {end}")]
    return []


def _timing_problems(row: dict) -> list[tuple[str, str, str]]:
    """Compute integer elapsed_seconds for approval_steps rows; refuse clocks that run backward."""
    start, end = row.get("started_at_utc"), row.get("ended_at_utc")
    if not (isinstance(start, str) and isinstance(end, str)):
        return []
    delta = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    seconds = delta.days * 86400 + delta.seconds
    if seconds < 0:
        return [("ended_at_utc", "ENDED_BEFORE_STARTED", f"ended at {end} before start {start}")]
    row["elapsed_seconds"] = seconds
    return []
