"""Tests for Candidate #2: scale-invariant CV^2-EB intraday exposure recovery."""

from __future__ import annotations

import numpy as np
import pytest

from src.intraday_censoring import (
    compute_open_exposure,
    diagnose_stockout_elasticity_bias,
    estimate_diurnal_profile,
    recover_intraday_batch,
    recover_intraday_demand,
)


def test_diurnal_profile_and_exposure_computation() -> None:
    clean = np.array([[0.0, 2.0, 4.0, 4.0], [0.0, 2.0, 4.0, 4.0]])
    w = estimate_diurnal_profile(clean)
    assert pytest.approx(float(w.sum()), abs=1e-12) == 1.0
    assert pytest.approx(w.tolist(), abs=1e-12) == [0.0, 0.2, 0.4, 0.4]

    # Binary flags: hour 2 & 3 OOS -> remaining exposure = w[0] + w[1] = 0.2
    w_open, ok = compute_open_exposure(diurnal_profile=w, hourly_stockout_flags=[0, 0, 1, 1])
    assert ok and pytest.approx(w_open, abs=1e-12) == 0.2

    # Endogenous depletion during hour 2 -> credit w[0] + w[1] + 0.5 * w[2] = 0.4
    w_mid, ok_m = compute_open_exposure(diurnal_profile=w, depletion_hour=2)
    assert ok_m and pytest.approx(w_mid, abs=1e-12) == 0.4


def test_s3_identifiability_gate_fails_closed() -> None:
    # No telemetry -> gate OFF
    r0 = recover_intraday_demand(3.0, clean_mean=2.0, clean_var=1.5, n_clean_days=20)
    assert not r0.gate_active and r0.recovered_demand == 3.0 and r0.reason == "no_telemetry"

    # Clean day -> gate OFF
    r1 = recover_intraday_demand(
        3.0, clean_mean=2.0, clean_var=1.5, n_clean_days=20, stockout_fraction=0.0
    )
    assert not r1.gate_active and r1.recovered_demand == 3.0 and r1.reason == "clean_day"

    # Insufficient clean history -> gate OFF
    r2 = recover_intraday_demand(
        1.0, clean_mean=2.0, clean_var=1.5, n_clean_days=5, stockout_fraction=0.5
    )
    assert not r2.gate_active and r2.recovered_demand == 1.0


def test_recovers_partial_day_even_when_raw_exceeds_clean_mean() -> None:
    # Endogenous censoring paradox: observed=3.0 > clean_mean=2.0, half day closed -> must recover > 3.0!
    res = recover_intraday_demand(
        3.0, clean_mean=2.0, clean_var=4.0, n_clean_days=30, stockout_fraction=0.5
    )
    assert res.gate_active
    assert res.recovered_demand > 3.0


def test_s2_exact_scale_invariance_and_scalar_batch_parity() -> None:
    rng = np.random.default_rng(123)
    n = 500
    y = rng.uniform(0.0, 25.0, size=n)
    mu = rng.uniform(0.1, 20.0, size=n)
    var = mu**2 * rng.uniform(0.2, 4.0, size=n)
    nc = rng.integers(0, 30, size=n)
    w_open = rng.uniform(0.0, 1.0, size=n)

    batch_1 = recover_intraday_batch(y, mu, var, nc, w_open)
    scalars_1 = np.array(
        [
            recover_intraday_demand(
                float(y[i]),
                clean_mean=float(mu[i]),
                clean_var=float(var[i]),
                n_clean_days=int(nc[i]),
                stockout_fraction=1.0 - float(w_open[i]),
            ).recovered_demand
            for i in range(n)
        ]
    )
    assert float(np.max(np.abs(batch_1 - scalars_1))) < 1e-14

    scale = 1000.0
    batch_k = recover_intraday_batch(y * scale, mu * scale, var * (scale**2), nc, w_open)
    assert float(np.max(np.abs(batch_k / scale - batch_1))) < 1e-12


def test_elasticity_attenuation_diagnostic_recovers_true_slope() -> None:
    # Two SKUs: demand ~ disc^-2.0, but high-discount days suffer partial stockout reducing observed sales.
    disc = np.array([1.0, 0.8, 0.7, 1.0, 0.8, 0.7])
    w_open = np.array([1.0, 0.7, 0.5, 1.0, 0.7, 0.5])
    true_rate = np.concatenate([2.0 * (disc[:3] ** -2.0), 5.0 * (disc[3:] ** -2.0)])
    obs_sales = true_rate * w_open
    gids = np.array([0, 0, 0, 1, 1, 1])

    diag = diagnose_stockout_elasticity_bias(disc, obs_sales, w_open, gids)
    assert diag.exposure_adjusted_elasticity == pytest.approx(-2.0, abs=1e-12)
    assert abs(diag.raw_elasticity) < abs(diag.exposure_adjusted_elasticity)
    assert diag.attenuation_pct > 20.0


def test_input_validation_and_boundary_branches() -> None:
    with pytest.raises(ValueError, match="non-empty 2D"):
        estimate_diurnal_profile(np.array([1.0, 2.0]))
    with pytest.raises(ValueError, match="negative sales"):
        estimate_diurnal_profile(np.array([[1.0, -0.1]]))
    uniform = estimate_diurnal_profile(np.zeros((2, 4)))
    assert uniform.tolist() == pytest.approx([0.25, 0.25, 0.25, 0.25], abs=1e-12)

    with pytest.raises(ValueError, match="non-empty 1D"):
        compute_open_exposure(diurnal_profile=[], depletion_hour=1)
    assert compute_open_exposure(diurnal_profile=[0.5, 0.5], depletion_hour=5) == (1.0, True)
    assert compute_open_exposure(diurnal_profile=[0.5, 0.5], depletion_hour=-1) == (0.0, True)
    with pytest.raises(ValueError, match="must match in 1D shape"):
        compute_open_exposure(diurnal_profile=[0.5, 0.5], hourly_stockout_flags=[1.0])
    with pytest.raises(ValueError, match="must be finite"):
        compute_open_exposure(stockout_fraction=float("nan"))

    with pytest.raises(ValueError, match="must be >= 0"):
        recover_intraday_demand(-1.0, clean_mean=1.0, clean_var=1.0, n_clean_days=20, stockout_fraction=0.2)
    zero_mu = recover_intraday_demand(2.0, clean_mean=0.0, clean_var=0.0, n_clean_days=20, stockout_fraction=0.5)
    assert not zero_mu.gate_active and zero_mu.reason == "zero_clean_mean" and zero_mu.recovered_demand == 2.0

    no_stabilize = recover_intraday_batch([1.0], [2.0], [1.0], [20], [0.02], w_min=0.0)
    assert float(no_stabilize[0]) > 1.0

    with pytest.raises(ValueError, match="at least 3 valid"):
        diagnose_stockout_elasticity_bias([1.0, 0.8], [5.0, 6.0], [1.0, 1.0], [0, 0])
    flat_disc = diagnose_stockout_elasticity_bias(
        [1.0, 1.0, 1.0, 0.8, 0.8, 0.8], [2.0, 2.0, 2.0, 3.0, 3.0, 3.0], [1.0] * 6, [0, 0, 0, 1, 1, 1]
    )
    assert flat_disc.n_obs == 6 and flat_disc.raw_elasticity == 0.0 and flat_disc.attenuation_pct == 0.0

