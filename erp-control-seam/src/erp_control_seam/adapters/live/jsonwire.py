"""JSON for ERP bodies with every number exact: Decimal in, Decimal out, never a float.

`json.loads` with its defaults turns `115.10` into a binary float; an ERP total read that way can be
off by a fraction of a cent before anyone compares it. Here a JSON number with a fraction or an
exponent becomes a `Decimal`, and NaN and Infinity are refused. Writing goes the other way: a
`Decimal` is written as the exact number it holds, and a float is refused.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal


class JsonWireError(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


MAX_JSON_CHARS = 32 * 1024 * 1024  # an answer larger than this is refused before it is parsed


def _refuse_constant(name: str) -> object:
    raise JsonWireError("JSON_NON_FINITE", f"{name} is not an amount.")


def _no_repeated_keys(pairs: list[tuple[str, object]]) -> dict:
    record: dict = {}
    for key, value in pairs:
        if key in record:
            raise JsonWireError("JSON_DUPLICATE_KEY", f"Key {key[:64]!r} appears twice; which one counts is a guess.")
        record[key] = value
    return record


def loads_exact(text: str) -> object:
    if len(text) > MAX_JSON_CHARS:
        raise JsonWireError("JSON_TOO_LARGE", f"{len(text)} characters; the limit is {MAX_JSON_CHARS}.")
    try:
        return json.loads(
            text, parse_float=Decimal, parse_constant=_refuse_constant, object_pairs_hook=_no_repeated_keys
        )
    except JsonWireError:
        raise
    except json.JSONDecodeError as broken:
        raise JsonWireError("JSON_UNREADABLE", f"Not JSON: {broken.msg} at {broken.pos}.") from broken
    except (RecursionError, ValueError) as broken:  # nesting too deep, an integer with thousands of digits
        raise JsonWireError("JSON_UNREADABLE", f"Not readable as JSON here: {type(broken).__name__}.") from broken


def _number(value: Decimal) -> str:
    if not value.is_finite():
        raise JsonWireError("JSON_NON_FINITE", f"{value} is not an amount.")
    return format(value, "f")


def dumps_exact(value: object) -> str:
    """Compact JSON; key order is kept, so the same body always reads the same."""
    if value is None or isinstance(value, bool):
        return json.dumps(value)
    if isinstance(value, float):
        raise JsonWireError("JSON_FLOAT_REFUSED", f"{value!r}: send a Decimal or an int.")
    if isinstance(value, Decimal):
        return _number(value)
    if isinstance(value, (int, str)):
        return json.dumps(value)
    if isinstance(value, Mapping):
        items = []
        for key, item in value.items():
            if not isinstance(key, str):
                raise JsonWireError("JSON_KEY_NOT_TEXT", f"Key {key!r} is not text.")
            items.append(f"{json.dumps(key)}:{dumps_exact(item)}")
        return "{" + ",".join(items) + "}"
    if isinstance(value, Sequence):
        return "[" + ",".join(dumps_exact(item) for item in value) + "]"
    raise JsonWireError("JSON_TYPE_REFUSED", f"{type(value).__name__} has no JSON form here.")
