"""Scale-invariant intraday exposure censoring recovery (Candidate #2).

Implements the pre-registered ``Scale-Inv CV^2-EB`` estimator specified in
``2026-11-30-candidato2-censura-exposicion-cv2-preregistro.md``:
- Estimates normalized diurnal sales shares strictly from clean days.
- Shrinks empirical open-hour demand rates via dimensionless ``CV^2 = var / mu^2``,
  preserving exact scale invariance under unit rescaling (unlike discrete Poisson Fano).
- Fails closed (identifiability gate) when stockout telemetry is absent, clean-day
  history is insufficient (``n_clean_days < min_clean_days``), or the day is clean.
- Exposes an intra-SKU log-log elasticity attenuation diagnostic comparing raw sales
  versus exposure-adjusted demand rates.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

import numpy as np

DEFAULT_MIN_CLEAN_DAYS = 10
DEFAULT_MIN_EXPOSURE = 0.05
_TAU_MIN = 0.15
_TAU_MAX = 5.0
_CV2_FLOOR = 0.05


@dataclass(frozen=True)
class ExposureRecoveryResult:
    """Single-day intraday censored demand recovery outcome."""

    recovered_demand: float
    observed_sales: float
    open_exposure: float
    tau_shrinkage: float
    gate_active: bool
    reason: str


@dataclass(frozen=True)
class ElasticityAttenuationDiagnostic:
    """Intra-SKU log-log discount elasticity under raw vs exposure-adjusted demand."""

    raw_elasticity: float
    exposure_adjusted_elasticity: float
    attenuation_pct: float
    n_obs: int


def estimate_diurnal_profile(clean_hourly_sales: np.ndarray) -> np.ndarray:
    """Estimate normalized diurnal sales weights from clean (non-stockout) hourly rows."""
    arr = np.asarray(clean_hourly_sales, dtype=float)
    if arr.ndim != 2 or arr.shape[0] == 0 or arr.shape[1] == 0:
        raise ValueError("clean_hourly_sales must be a non-empty 2D array (n_days, n_hours)")
    if np.any(arr < 0.0):
        raise ValueError("clean_hourly_sales cannot contain negative sales")

    mean_profile = arr.mean(axis=0)
    total = float(mean_profile.sum())
    if total <= 1e-12:
        return np.full(arr.shape[1], 1.0 / arr.shape[1], dtype=float)
    return mean_profile / total


def compute_open_exposure(
    *,
    diurnal_profile: Sequence[float] | np.ndarray | None = None,
    hourly_stockout_flags: Sequence[float] | np.ndarray | None = None,
    depletion_hour: int | None = None,
    stockout_fraction: float | None = None,
) -> tuple[float, bool]:
    """Resolve effective in-stock diurnal exposure ``W_open in [0, 1]`` and telemetry presence."""
    if depletion_hour is not None and diurnal_profile is not None:
        w = np.asarray(diurnal_profile, dtype=float)
        if w.ndim != 1 or len(w) == 0:
            raise ValueError("diurnal_profile must be a non-empty 1D array")
        w_sum = float(w.sum())
        w_norm = w / w_sum if w_sum > 0.0 else np.full_like(w, 1.0 / len(w))
        if depletion_hour >= len(w_norm):
            return 1.0, True
        if depletion_hour < 0:
            return 0.0, True
        hours = np.arange(len(w_norm))
        # Midpoint continuity correction (0.5) on the discrete depletion hour itself.
        weights = np.where(hours < depletion_hour, 1.0, np.where(hours == depletion_hour, 0.5, 0.0))
        return float(np.clip(np.dot(weights, w_norm), 0.0, 1.0)), True

    if hourly_stockout_flags is not None and diurnal_profile is not None:
        flags = np.asarray(hourly_stockout_flags, dtype=float)
        w = np.asarray(diurnal_profile, dtype=float)
        if flags.shape != w.shape or w.ndim != 1 or len(w) == 0:
            raise ValueError("hourly_stockout_flags and diurnal_profile must match in 1D shape")
        w_sum = float(w.sum())
        w_norm = w / w_sum if w_sum > 0.0 else np.full_like(w, 1.0 / len(w))
        in_stock = np.clip(1.0 - flags, 0.0, 1.0)
        return float(np.clip(np.dot(in_stock, w_norm), 0.0, 1.0)), True

    if stockout_fraction is not None:
        if not math.isfinite(stockout_fraction):
            raise ValueError("stockout_fraction must be finite")
        f = float(np.clip(stockout_fraction, 0.0, 1.0))
        return 1.0 - f, True

    return 1.0, False


def recover_intraday_batch(
    observed_sales: np.ndarray | Sequence[float],
    clean_mean: np.ndarray | Sequence[float],
    clean_var: np.ndarray | Sequence[float],
    n_clean_days: np.ndarray | Sequence[int],
    open_exposure: np.ndarray | Sequence[float],
    *,
    min_clean_days: int = DEFAULT_MIN_CLEAN_DAYS,
    w_min: float = DEFAULT_MIN_EXPOSURE,
) -> np.ndarray:
    """Vectorized Scale-Invariant ``CV^2-EB`` latent demand recovery.

    Matches scalar ``recover_intraday_demand`` identically (< 1e-15). When ``n_clean_days``
    is below ``min_clean_days`` or ``open_exposure >= 1 - 1e-9``, the identifiability gate
    stays ``OFF`` and returns ``observed_sales`` unmodified.
    """
    y = np.asarray(observed_sales, dtype=float)
    mu = np.asarray(clean_mean, dtype=float)
    var = np.asarray(clean_var, dtype=float)
    nc = np.asarray(n_clean_days, dtype=int)
    w_open = np.clip(np.asarray(open_exposure, dtype=float), 0.0, 1.0)

    cv2 = var / np.maximum(mu**2, 1e-12)
    tau_0 = np.clip(1.0 / np.maximum(cv2, _CV2_FLOOR), _TAU_MIN, _TAU_MAX)

    raw_rate = (y + tau_0 * mu) / np.maximum(w_open + tau_0, 1e-12)
    # Smooth zero-exposure stabilization: avoids noise blowup if virtually no in-stock diurnal mass remains.
    if w_min > 0.0:
        blend = np.clip(w_open / w_min, 0.0, 1.0)
        rate_est = np.where(w_open < w_min, blend * raw_rate + (1.0 - blend) * mu, raw_rate)
    else:
        rate_est = raw_rate

    recovered = y + (1.0 - w_open) * np.maximum(0.0, rate_est)
    active = (nc >= min_clean_days) & (mu > 0.0) & (w_open < 1.0 - 1e-9)
    return np.where(active, recovered, y)


def recover_intraday_demand(
    observed_sales: float,
    *,
    clean_mean: float,
    clean_var: float,
    n_clean_days: int,
    hourly_stockout_flags: Sequence[float] | np.ndarray | None = None,
    diurnal_profile: Sequence[float] | np.ndarray | None = None,
    depletion_hour: int | None = None,
    stockout_fraction: float | None = None,
    min_clean_days: int = DEFAULT_MIN_CLEAN_DAYS,
    w_min: float = DEFAULT_MIN_EXPOSURE,
) -> ExposureRecoveryResult:
    """Recover single-day latent demand via Scale-Invariant ``CV^2-EB`` with identifiability gate."""
    if observed_sales < 0.0 or clean_mean < 0.0 or clean_var < 0.0:
        raise ValueError("observed_sales, clean_mean, and clean_var must be >= 0")

    w_open, has_telemetry = compute_open_exposure(
        diurnal_profile=diurnal_profile,
        hourly_stockout_flags=hourly_stockout_flags,
        depletion_hour=depletion_hour,
        stockout_fraction=stockout_fraction,
    )

    if not has_telemetry:
        return ExposureRecoveryResult(float(observed_sales), float(observed_sales), 1.0, 0.0, False, "no_telemetry")
    if n_clean_days < min_clean_days:
        return ExposureRecoveryResult(float(observed_sales), float(observed_sales), w_open, 0.0, False, "insufficient_clean_history")
    if clean_mean <= 0.0:
        return ExposureRecoveryResult(float(observed_sales), float(observed_sales), w_open, 0.0, False, "zero_clean_mean")
    if w_open >= 1.0 - 1e-9:
        return ExposureRecoveryResult(float(observed_sales), float(observed_sales), 1.0, 0.0, False, "clean_day")

    cv2 = clean_var / max(clean_mean**2, 1e-12)
    tau_0 = float(np.clip(1.0 / max(cv2, _CV2_FLOOR), _TAU_MIN, _TAU_MAX))
    rec = float(
        recover_intraday_batch(
            np.array([observed_sales]),
            np.array([clean_mean]),
            np.array([clean_var]),
            np.array([n_clean_days]),
            np.array([w_open]),
            min_clean_days=min_clean_days,
            w_min=w_min,
        )[0]
    )
    return ExposureRecoveryResult(rec, float(observed_sales), w_open, tau_0, True, "recovered")


def diagnose_stockout_elasticity_bias(
    discounts: Sequence[float] | np.ndarray,
    observed_sales: Sequence[float] | np.ndarray,
    open_exposure: Sequence[float] | np.ndarray,
    group_ids: Sequence[object] | np.ndarray,
    *,
    min_exposure: float = 0.20,
) -> ElasticityAttenuationDiagnostic:
    """Measure intra-SKU log-log discount elasticity attenuation caused by partial stockouts."""
    disc = np.asarray(discounts, dtype=float)
    sales = np.asarray(observed_sales, dtype=float)
    exp = np.asarray(open_exposure, dtype=float)
    gids = np.asarray(group_ids)

    mask = (sales > 0.0) & (disc > 0.0) & (disc <= 1.0) & (exp > min_exposure)
    if int(mask.sum()) < 3:
        raise ValueError("need at least 3 valid positive observations to compute elasticity bias")

    lx = np.log(disc[mask])
    ly_raw = np.log(sales[mask])
    ly_adj = np.log(sales[mask] / exp[mask])
    g_sub = gids[mask]

    # Within-group demeaning removes cross-SKU base-price/velocity confounding.
    uniq, inv = np.unique(g_sub, return_inverse=True)
    cnt = np.bincount(inv).astype(float)
    xm = lx - (np.bincount(inv, weights=lx) / cnt)[inv]
    ym_raw = ly_raw - (np.bincount(inv, weights=ly_raw) / cnt)[inv]
    ym_adj = ly_adj - (np.bincount(inv, weights=ly_adj) / cnt)[inv]

    sxx = float(np.dot(xm, xm))
    if sxx <= 1e-12:
        return ElasticityAttenuationDiagnostic(0.0, 0.0, 0.0, int(mask.sum()))

    e_raw = float(np.dot(xm, ym_raw) / sxx)
    e_adj = float(np.dot(xm, ym_adj) / sxx)
    atten = ((abs(e_adj) - abs(e_raw)) / abs(e_adj) * 100.0) if abs(e_adj) > 1e-12 else 0.0
    return ElasticityAttenuationDiagnostic(e_raw, e_adj, atten, int(mask.sum()))
