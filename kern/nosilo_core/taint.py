"""Information Flow Control (IFC) taint tracking primitives (stdlib-only).

Provides explicit provenance tracking and a fail-closed taint lattice for data
flowing across untrusted LLM extraction boundaries and deterministic control-plane
sinks (such as ``nosilo_core.writeback.stage``).
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields, is_dataclass
from enum import Enum
from typing import Any, Generic, NoReturn, TypeVar

T = TypeVar("T")
U = TypeVar("U")


class TaintLevel(str, Enum):
    """Total-ordered IFC confidentiality/integrity lattice for data provenance.

    Ordering: ``VERIFIED_SYS < UNTRUSTED_AI < EXTERNAL_HOSTILE``.
    """

    VERIFIED_SYS = "VERIFIED_SYS"
    UNTRUSTED_AI = "UNTRUSTED_AI"
    EXTERNAL_HOSTILE = "EXTERNAL_HOSTILE"

    @property
    def rank(self) -> int:
        return _TAINT_RANK[self]

    def __lt__(self, other: object) -> bool:
        if isinstance(other, TaintLevel):
            return self.rank < other.rank
        return NotImplemented

    def __le__(self, other: object) -> bool:
        if isinstance(other, TaintLevel):
            return self.rank <= other.rank
        return NotImplemented

    def __gt__(self, other: object) -> bool:
        if isinstance(other, TaintLevel):
            return self.rank > other.rank
        return NotImplemented

    def __ge__(self, other: object) -> bool:
        if isinstance(other, TaintLevel):
            return self.rank >= other.rank
        return NotImplemented


_TAINT_RANK: dict[TaintLevel, int] = {
    TaintLevel.VERIFIED_SYS: 0,
    TaintLevel.UNTRUSTED_AI: 1,
    TaintLevel.EXTERNAL_HOSTILE: 2,
}


def join_taint(left: TaintLevel, right: TaintLevel) -> TaintLevel:
    """Lattice join (least upper bound): combining inputs yields the higher taint."""
    return left if left >= right else right


class TaintViolationError(Exception):
    """Raised on implicit taint coercion, invalid promotion, or unpromoted sink access."""


@dataclass(frozen=True)
class Provenance:
    """Immutable provenance record attached to a ``TaintedValue``."""

    level: TaintLevel
    source: str
    origin_sha256: str = ""
    promoted_by: str | None = None
    promotion_reason: str | None = None
    audit_trail: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.level, TaintLevel):
            object.__setattr__(self, "level", TaintLevel(self.level))
        if not isinstance(self.audit_trail, tuple):
            object.__setattr__(self, "audit_trail", tuple(self.audit_trail))


def _block_coercion(op: str, provenance: Provenance) -> NoReturn:
    raise TaintViolationError(
        f"implicit coercion/operation '{op}' forbidden on TaintedValue "
        f"(level={provenance.level.value}, source={provenance.source!r}); "
        "promote and unwrap_verified() explicitly first"
    )


@dataclass(frozen=True)
class TaintedValue(Generic[T]):
    """Value wrapper carrying IFC taint provenance and blocking implicit coercion."""

    value: T
    provenance: Provenance

    def is_trusted(self) -> bool:
        """Return True only when provenance is ``TaintLevel.VERIFIED_SYS``."""
        return self.provenance.level == TaintLevel.VERIFIED_SYS

    def unwrap_verified(self) -> T:
        """Return the underlying value iff ``VERIFIED_SYS``, else raise ``TaintViolationError``."""
        if not self.is_trusted():
            raise TaintViolationError(
                f"cannot unwrap unverified TaintedValue (level={self.provenance.level.value}, "
                f"source={self.provenance.source!r})"
            )
        return self.value

    def derive(self, fn: Callable[[T], U], *, source: str | None = None) -> TaintedValue[U]:
        """Apply ``fn`` explicitly while propagating provenance and audit trail."""
        fn_name = getattr(fn, "__name__", type(fn).__name__)
        result = fn(self.value)
        if isinstance(result, TaintedValue):
            joined = join_taint(self.provenance.level, result.provenance.level)
            trail = self.provenance.audit_trail + result.provenance.audit_trail + (f"derive:{fn_name}",)
            prov = Provenance(
                level=joined,
                source=source or self.provenance.source,
                origin_sha256=self.provenance.origin_sha256 or result.provenance.origin_sha256,
                promoted_by=self.provenance.promoted_by if joined == TaintLevel.VERIFIED_SYS else None,
                promotion_reason=self.provenance.promotion_reason if joined == TaintLevel.VERIFIED_SYS else None,
                audit_trail=trail,
            )
            return TaintedValue(result.value, prov)

        prov = Provenance(
            level=self.provenance.level,
            source=source or self.provenance.source,
            origin_sha256=self.provenance.origin_sha256,
            promoted_by=self.provenance.promoted_by,
            promotion_reason=self.provenance.promotion_reason,
            audit_trail=self.provenance.audit_trail + (f"derive:{fn_name}",),
        )
        return TaintedValue(result, prov)

    def __float__(self) -> float:
        _block_coercion("__float__", self.provenance)

    def __int__(self) -> int:
        _block_coercion("__int__", self.provenance)

    def __index__(self) -> int:
        _block_coercion("__index__", self.provenance)

    def __add__(self, other: object) -> Any:
        _block_coercion("__add__", self.provenance)

    def __radd__(self, other: object) -> Any:
        _block_coercion("__radd__", self.provenance)

    def __sub__(self, other: object) -> Any:
        _block_coercion("__sub__", self.provenance)

    def __rsub__(self, other: object) -> Any:
        _block_coercion("__rsub__", self.provenance)

    def __mul__(self, other: object) -> Any:
        _block_coercion("__mul__", self.provenance)

    def __rmul__(self, other: object) -> Any:
        _block_coercion("__rmul__", self.provenance)

    def __truediv__(self, other: object) -> Any:
        _block_coercion("__truediv__", self.provenance)

    def __rtruediv__(self, other: object) -> Any:
        _block_coercion("__rtruediv__", self.provenance)

    def __floordiv__(self, other: object) -> Any:
        _block_coercion("__floordiv__", self.provenance)

    def __rfloordiv__(self, other: object) -> Any:
        _block_coercion("__rfloordiv__", self.provenance)

    def __mod__(self, other: object) -> Any:
        _block_coercion("__mod__", self.provenance)

    def __rmod__(self, other: object) -> Any:
        _block_coercion("__rmod__", self.provenance)

    def __pow__(self, other: object) -> Any:
        _block_coercion("__pow__", self.provenance)

    def __rpow__(self, other: object) -> Any:
        _block_coercion("__rpow__", self.provenance)

    def __neg__(self) -> Any:
        _block_coercion("__neg__", self.provenance)

    def __pos__(self) -> Any:
        _block_coercion("__pos__", self.provenance)

    def __abs__(self) -> Any:
        _block_coercion("__abs__", self.provenance)

    def __lt__(self, other: object) -> bool:
        _block_coercion("__lt__", self.provenance)

    def __le__(self, other: object) -> bool:
        _block_coercion("__le__", self.provenance)

    def __gt__(self, other: object) -> bool:
        _block_coercion("__gt__", self.provenance)

    def __ge__(self, other: object) -> bool:
        _block_coercion("__ge__", self.provenance)


def _value_sha256(value: Any) -> str:
    return hashlib.sha256(repr(value).encode("utf-8")).hexdigest()


def promote(
    tv_or_val: TaintedValue[T] | T,
    *,
    actor: str,
    reason: str,
    validator: Callable[[Any], bool] | None = None,
    audit_log: list[dict[str, Any]] | None = None,
) -> TaintedValue[T]:
    """Explicitly promote a tainted or raw value to ``TaintLevel.VERIFIED_SYS``.

    Requires a non-empty ``actor``, non-empty ``reason``, and a passing ``validator``
    (if supplied). Raises ``TaintViolationError`` on any validation failure.
    """
    if not isinstance(actor, str) or not actor.strip():
        raise TaintViolationError("promotion requires a non-empty actor")
    if not isinstance(reason, str) or not reason.strip():
        raise TaintViolationError("promotion requires a non-empty reason")

    actor_clean = actor.strip()
    reason_clean = reason.strip()

    if isinstance(tv_or_val, TaintedValue):
        raw_val = tv_or_val.value
        prev = tv_or_val.provenance
        from_level = prev.level
        source = prev.source
        origin_sha = prev.origin_sha256 or _value_sha256(raw_val)
        trail = prev.audit_trail
    else:
        raw_val = tv_or_val
        from_level = TaintLevel.UNTRUSTED_AI
        source = "direct_promote"
        origin_sha = _value_sha256(raw_val)
        trail = ()

    if contains_untrusted(raw_val):
        raise TaintViolationError(
            "cannot promote container holding nested unpromoted TaintedValue elements"
        )

    if validator is not None:
        try:
            valid = bool(validator(raw_val))
        except Exception as exc:
            raise TaintViolationError(
                f"promotion validator raised {type(exc).__name__}: {exc}"
            ) from exc
        if not valid:
            raise TaintViolationError(
                f"promotion validator rejected value for actor={actor_clean!r}"
            )

    entry_text = (
        f"promoted:{from_level.value}->{TaintLevel.VERIFIED_SYS.value}"
        f" by={actor_clean} reason={reason_clean}"
    )
    if audit_log is not None:
        audit_log.append(
            {
                "action": "promote",
                "actor": actor_clean,
                "reason": reason_clean,
                "from_level": from_level.value,
                "to_level": TaintLevel.VERIFIED_SYS.value,
                "source": source,
                "origin_sha256": origin_sha,
            }
        )

    return TaintedValue(
        value=raw_val,
        provenance=Provenance(
            level=TaintLevel.VERIFIED_SYS,
            source=source,
            origin_sha256=origin_sha,
            promoted_by=actor_clean,
            promotion_reason=reason_clean,
            audit_trail=trail + (entry_text,),
        ),
    )


def _first_untrusted(
    obj: Any,
    path: str,
    seen: set[int],
) -> tuple[str, TaintedValue[Any]] | None:
    if obj is None or isinstance(obj, (str, bytes, int, float, bool)):
        return None
    obj_id = id(obj)
    if obj_id in seen:
        return None

    if isinstance(obj, TaintedValue):
        if not obj.is_trusted():
            return (path, obj)
        seen.add(obj_id)
        try:
            return _first_untrusted(obj.value, f"{path}.value", seen)
        finally:
            seen.discard(obj_id)

    seen.add(obj_id)
    try:
        return _walk_container_untrusted(obj, path, seen)
    finally:
        seen.discard(obj_id)


def _walk_container_untrusted(
    obj: Any,
    path: str,
    seen: set[int],
) -> tuple[str, TaintedValue[Any]] | None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            hit = _first_untrusted(k, f"{path}[key:{k!r}]", seen)
            if hit is not None:
                return hit
            hit = _first_untrusted(v, f"{path}[{k!r}]", seen)
            if hit is not None:
                return hit
        return None
    if isinstance(obj, (list, tuple, set, frozenset)):
        for idx, item in enumerate(obj):
            hit = _first_untrusted(item, f"{path}[{idx}]", seen)
            if hit is not None:
                return hit
        return None
    if is_dataclass(obj) and not isinstance(obj, type):
        for fld in fields(obj):
            hit = _first_untrusted(getattr(obj, fld.name), f"{path}.{fld.name}", seen)
            if hit is not None:
                return hit
    return None


def contains_untrusted(obj: Any) -> bool:
    """Return True if ``obj`` or any nested container/dataclass holds an unpromoted ``TaintedValue``."""
    return _first_untrusted(obj, "root", set()) is not None


def assert_no_unpromoted_taint(obj: Any, *, context: str = "operation") -> None:
    """Raise ``TaintViolationError`` if any unpromoted ``TaintedValue`` reaches ``context``."""
    hit = _first_untrusted(obj, context or "root", set())
    if hit is not None:
        path, tv = hit
        raise TaintViolationError(
            f"unpromoted tainted value blocked at {path} "
            f"(level={tv.provenance.level.value}, source={tv.provenance.source!r})"
        )


def unwrap_verified_tree(obj: Any) -> Any:
    """Recursively unwrap ``VERIFIED_SYS`` ``TaintedValue`` leaves in dicts/lists/tuples.

    Raises ``TaintViolationError`` if any unpromoted ``TaintedValue`` is encountered.
    """
    assert_no_unpromoted_taint(obj, context="unwrap_verified_tree")
    return _unwrap_verified_inner(obj)


def _unwrap_verified_inner(obj: Any) -> Any:
    if isinstance(obj, TaintedValue):
        return _unwrap_verified_inner(obj.unwrap_verified())
    if isinstance(obj, Mapping):
        return {_unwrap_verified_inner(k): _unwrap_verified_inner(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_unwrap_verified_inner(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_unwrap_verified_inner(item) for item in obj)
    return obj


__all__ = [
    "Provenance",
    "TaintLevel",
    "TaintViolationError",
    "TaintedValue",
    "assert_no_unpromoted_taint",
    "contains_untrusted",
    "join_taint",
    "promote",
    "unwrap_verified_tree",
]
