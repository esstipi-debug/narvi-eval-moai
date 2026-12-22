"""Primitivas exactas físicas y monetarias para ``src/physical/``.

Toda aritmética usa ``Decimal(prec=100)`` o micro-unidades enteras ``*_e6`` (`10^6`)
para garantizar conservación estricta ``|Δ| == 0`` y cero colapso silencioso de unidades.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_FLOOR, ROUND_HALF_EVEN, Context, Decimal, InvalidOperation

DECIMAL_PREC: int = 100
MICRO_SCALE: int = 1_000_000
_BILLION = Decimal("1000000000")
_MILLION = Decimal(MICRO_SCALE)
_ZERO = Decimal("0")


def decimal_ctx() -> Context:
    """Contexto Decimal aislado con ``prec=100`` y redondeo bancario."""
    return Context(prec=DECIMAL_PREC, rounding=ROUND_HALF_EVEN)


def to_decimal(value: Decimal | int | str | float) -> Decimal:
    """Convierte un escalar numérico finito a ``Decimal`` bajo ``prec=100``."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"valor no numérico para Decimal: {value!r}")
    ctx = decimal_ctx()
    try:
        if isinstance(value, (Decimal, int)):
            out = ctx.create_decimal(value)
        elif isinstance(value, str):
            out = ctx.create_decimal(value.strip())
        elif isinstance(value, float):
            out = ctx.create_decimal(str(value))
        else:
            raise ValueError(f"tipo no soportado para Decimal: {type(value).__name__}")
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"valor Decimal inválido: {value!r}") from exc
    if not out.is_finite():
        raise ValueError(f"valor Decimal no finito: {value!r}")
    return out


def decimal_to_e6(value: Decimal | int | str | float) -> int:
    """Convierte un valor monetario/físico a micro-unidades enteras exactas (``* 10^6``)."""
    ctx = decimal_ctx()
    dec = to_decimal(value)
    return int(ctx.multiply(dec, _MILLION).to_integral_value(rounding=ROUND_HALF_EVEN))


def e6_to_decimal(value_e6: int) -> Decimal:
    """Convierte micro-unidades enteras exactas (``*_e6``) a ``Decimal(prec=100)``."""
    if type(value_e6) is not int:
        raise TypeError(f"value_e6 debe ser int exacto, recibido {type(value_e6).__name__}")
    ctx = decimal_ctx()
    return ctx.divide(ctx.create_decimal(value_e6), _MILLION)


def _positive_decimal(value: Decimal | int | str | float, label: str) -> Decimal:
    dec = to_decimal(value)
    if dec <= _ZERO:
        raise ValueError(f"{label} debe ser > 0, recibido {value!r}")
    return dec


def _nonneg_decimal(value: Decimal | int | str | float, label: str) -> Decimal:
    dec = to_decimal(value)
    if dec < _ZERO:
        raise ValueError(f"{label} debe ser >= 0, recibido {value!r}")
    return dec


def _normalize_currency(currency: str) -> str:
    if not isinstance(currency, str):
        raise TypeError(f"moneda debe ser str, recibido {type(currency).__name__}")
    clean = currency.strip().upper()
    if len(clean) != 3 or not clean.isalpha():
        raise ValueError(f"código ISO de moneda inválido (3 letras): {currency!r}")
    return clean


def _require_exact_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} debe ser int exacto, recibido {value!r}")
    return int(value)


@dataclass(frozen=True)
class DimensionsMm:
    """Dimensiones externas ortogonales en milímetros exactos (``Decimal``)."""

    length_mm: Decimal
    width_mm: Decimal
    height_mm: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "length_mm", _positive_decimal(self.length_mm, "length_mm"))
        object.__setattr__(self, "width_mm", _positive_decimal(self.width_mm, "width_mm"))
        object.__setattr__(self, "height_mm", _positive_decimal(self.height_mm, "height_mm"))

    @property
    def volume_mm3(self) -> Decimal:
        ctx = decimal_ctx()
        return ctx.multiply(ctx.multiply(self.length_mm, self.width_mm), self.height_mm)

    @property
    def volume_cm3(self) -> Decimal:
        return decimal_ctx().divide(self.volume_mm3, Decimal("1000"))

    @property
    def volume_m3(self) -> Decimal:
        return decimal_ctx().divide(self.volume_mm3, _BILLION)

    @property
    def footprint_mm2(self) -> Decimal:
        return decimal_ctx().multiply(self.length_mm, self.width_mm)

    @property
    def footprint_m2(self) -> Decimal:
        return decimal_ctx().divide(self.footprint_mm2, _MILLION)

    @property
    def length_plus_girth_mm(self) -> Decimal:
        """Largo + perímetro transversal: ``max_dim + 2 * (mid_dim + min_dim)``."""
        ctx = decimal_ctx()
        s_min, s_mid, s_max = sorted((self.length_mm, self.width_mm, self.height_mm))
        return ctx.add(s_max, ctx.multiply(Decimal("2"), ctx.add(s_mid, s_min)))

    def to_canonical_dict(self) -> dict[str, str]:
        return {
            "length_mm": str(self.length_mm.normalize()),
            "width_mm": str(self.width_mm.normalize()),
            "height_mm": str(self.height_mm.normalize()),
        }


@dataclass(frozen=True)
class MoneyE6:
    """Monto monetario entero en micro-unidades ``*_e6`` con código ISO explícito."""

    amount_e6: int
    currency: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "amount_e6", _require_exact_int(self.amount_e6, "amount_e6"))
        object.__setattr__(self, "currency", _normalize_currency(self.currency))

    def add(self, other: MoneyE6) -> MoneyE6:
        if self.currency != other.currency:
            raise ValueError(f"incompatibilidad de moneda: {self.currency} vs {other.currency}")
        return MoneyE6(self.amount_e6 + other.amount_e6, self.currency)

    def sub(self, other: MoneyE6) -> MoneyE6:
        if self.currency != other.currency:
            raise ValueError(f"incompatibilidad de moneda: {self.currency} vs {other.currency}")
        return MoneyE6(self.amount_e6 - other.amount_e6, self.currency)


@dataclass(frozen=True)
class FxSnapshot:
    """Instantánea dual de tipo de cambio (Aduanero mensual vs. Spot financiero).

    Convención: ``1 base_currency == rate quote_currency`` (p. ej. ``1 USD = 950 CLP``).
    """

    base_currency: str
    quote_currency: str
    customs_rate: Decimal
    spot_rate: Decimal
    customs_rate_date: date | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_currency", _normalize_currency(self.base_currency))
        object.__setattr__(self, "quote_currency", _normalize_currency(self.quote_currency))
        object.__setattr__(self, "customs_rate", _positive_decimal(self.customs_rate, "customs_rate"))
        object.__setattr__(self, "spot_rate", _positive_decimal(self.spot_rate, "spot_rate"))

    def _convert_e6(self, money: MoneyE6, rate: Decimal, target_currency: str) -> MoneyE6:
        target = _normalize_currency(target_currency)
        if money.currency == target:
            return money
        ctx = decimal_ctx()
        if money.currency == self.base_currency and target == self.quote_currency:
            converted = ctx.multiply(Decimal(money.amount_e6), rate)
        elif money.currency == self.quote_currency and target == self.base_currency:
            converted = ctx.divide(Decimal(money.amount_e6), rate)
        else:
            raise ValueError(
                f"par de conversión no soportado: {money.currency} -> {target} "
                f"(FxSnapshot {self.base_currency}/{self.quote_currency})"
            )
        return MoneyE6(int(converted.to_integral_value(rounding=ROUND_HALF_EVEN)), target)

    def convert_customs_e6(self, money: MoneyE6, target_currency: str) -> MoneyE6:
        """Convierte usando el Tipo de Cambio Aduanero (CNA / Dólar Observado mensual)."""
        return self._convert_e6(money, self.customs_rate, target_currency)

    def convert_spot_e6(self, money: MoneyE6, target_currency: str) -> MoneyE6:
        """Convierte usando el tipo de cambio spot financiero."""
        return self._convert_e6(money, self.spot_rate, target_currency)


@dataclass(frozen=True)
class PhysicalFault:
    """Falla de consistencia física/geométrica en datos maestros Nivel 0."""

    code: str
    field: str
    message: str


def prorate_hamilton_e6(
    total_e6: int,
    weights: Sequence[tuple[str, Decimal]],
) -> dict[str, int]:
    """Prorrateo exacto por Resto Mayor (Hamilton) garantizando ``sum == total_e6``."""
    _require_exact_int(total_e6, "total_e6")
    if total_e6 < 0:
        raise ValueError(f"total_e6 debe ser >= 0, recibido {total_e6}")
    if not weights:
        raise ValueError("weights no puede estar vacío")

    ctx = decimal_ctx()
    seen: set[str] = set()
    cleaned: list[tuple[str, Decimal]] = []
    sum_w = _ZERO
    for key, raw_w in weights:
        if key in seen:
            raise ValueError(f"clave duplicada en weights: {key!r}")
        seen.add(key)
        w = _nonneg_decimal(raw_w, f"weight[{key}]")
        cleaned.append((key, w))
        sum_w = ctx.add(sum_w, w)

    if total_e6 == 0:
        return {key: 0 for key, _ in cleaned}
    if sum_w <= _ZERO:
        raise ValueError("la suma de pesos de prorrateo debe ser > 0 cuando total_e6 > 0")

    total_dec = Decimal(total_e6)
    floors: dict[str, int] = {}
    remainders: list[tuple[Decimal, str]] = []
    floor_sum = 0
    for key, w in cleaned:
        num = ctx.multiply(total_dec, w)
        exact = ctx.divide(num, sum_w)
        fl = int(exact.to_integral_value(rounding=ROUND_FLOOR))
        floors[key] = fl
        floor_sum += fl
        rem = ctx.subtract(num, ctx.multiply(Decimal(fl), sum_w))
        remainders.append((rem, key))

    leftover = total_e6 - floor_sum
    remainders.sort(key=lambda item: (-item[0], item[1]))
    for idx in range(leftover):
        floors[remainders[idx][1]] += 1
    return floors


def _strip_best_along_primary(
    primary_dim: Decimal,
    secondary_dim: Decimal,
    a: Decimal,
    b: Decimal,
) -> int:
    """Máximo de rectángulos ``(a, b)`` con corte guillotina a lo largo de ``primary_dim``."""
    ctx = decimal_ctx()
    n_a = int(ctx.divide(primary_dim, a).to_integral_value(rounding=ROUND_FLOOR))
    fit_b_sec = int(ctx.divide(secondary_dim, b).to_integral_value(rounding=ROUND_FLOOR))
    fit_a_sec = int(ctx.divide(secondary_dim, a).to_integral_value(rounding=ROUND_FLOOR))
    best = n_a * fit_b_sec
    for k in range(n_a + 1):
        rem_primary = ctx.subtract(primary_dim, ctx.multiply(Decimal(k), a))
        n_b_rem = int(ctx.divide(rem_primary, b).to_integral_value(rounding=ROUND_FLOOR))
        candidate = k * fit_b_sec + n_b_rem * fit_a_sec
        if candidate > best:
            best = candidate
    return best


def max_orthogonal_2d_fit(
    container_l: Decimal | int | float | str,
    container_w: Decimal | int | float | str,
    item_l: Decimal | int | float | str,
    item_w: Decimal | int | float | str,
) -> int:
    """Máximo de piezas ortogonales ``(item_l, item_w)`` en ``(container_l, container_w)``.

    Evalúa orientación uniforme, rotación 90 grados y cortes mixtos (pinwheel en tiras)
    sobre ambos ejes.
    """
    cl = _positive_decimal(container_l, "container_l")
    cw = _positive_decimal(container_w, "container_w")
    il = _positive_decimal(item_l, "item_l")
    iw = _positive_decimal(item_w, "item_w")
    return max(
        _strip_best_along_primary(cl, cw, il, iw),
        _strip_best_along_primary(cl, cw, iw, il),
        _strip_best_along_primary(cw, cl, il, iw),
        _strip_best_along_primary(cw, cl, iw, il),
    )


__all__ = [
    "DimensionsMm",
    "FxSnapshot",
    "MoneyE6",
    "PhysicalFault",
    "max_orthogonal_2d_fit",
    "prorate_hamilton_e6",
]
