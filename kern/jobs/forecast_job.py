"""Demand-forecasting agent job: a demand-history CSV -> forecastability-aware forecasts.

The data-prep + deck + guided-options half of the forecast tool. Reads a long-format demand
history (sku, period, quantity) with pandas directly (deliberately *not* via jobs/intake.py,
which the parallel loop owns), then for each SKU:

  1. cleans the series (missing -> 0, negatives floored),
  2. segments it by forecastability (Syntetos-Boylan ADI x CV^2 -> smooth / erratic /
     intermittent / lumpy) via ``src.forecastability``,
  3. auto-selects the matching method (AutoETS/TSB via StatsForecast when installed,
     else SES/Croston) and backtests it on a holdout,
  4. quantifies **Forecast Value-Add** vs a naive baseline (MASE < 1 == beats naive),

and emits a protected ``GuidedOutcome`` with **ranked forecasting-policy options**
(auto-per-segment / global SES / review-the-lumpy) so the tool offers *choices to act*.

Mirrors jobs/whatif_job.py (prepare/sniff) and jobs/returns_job.py (guided options) style.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from pathlib import Path

import pandas as pd

from jobs import forecast_cycle
from jobs.forecast_cycle import CycleMemory, mean_finite
from jobs.quantity_audit import DEFAULT_NEGATIVE_THRESHOLD, FLOW, QuantityAudit, audit_quantities
from nosilo_core.guided import GuidedOutcome, Residual, recommend, verify_guided
from src.causal_forecasting import CausalForecastResult, fit_causal_forecast
from src.columns import pick_column as _pick_column
from src.csv_io import read_client_csv
from src.decision_options import Objective, Scenario, decide
from src.deliverable import DataSource, Deliverable, Finding, Kpi
from src.export import write_summary_csv
from src.forecast_metrics import (
    BIAS_VERDICTS,
    TRACKING_SIGNAL_BAND,
    bias_verdict,
    compute_metrics,
    tracking_signal_from_errors,
)
from src.forecastability import segment
from src.forecasting import forecast_demand
from src.outliers import OutlierReport, scan_outliers
from src.seasonality import detect_season_length
from src.state.store import StateStore

_COVARIATE_CANDIDATES = (
    "promo", "promotion", "promotions", "is_promo", "price", "unit_price",
    "discount", "event", "events", "holiday", "marketing", "ad_spend", "temperature"
)


class ForecastPayload(dict):
    """A dictionary mapping SKU name -> list of historical demand quantities.

    Carries optional exogenous covariates and future covariate estimates per SKU.
    Because it inherits from dict, it maintains 100% backward compatibility with all
    consumers expecting a plain dict[str, list[float]].
    """

    def __init__(
        self,
        series_by_name: dict[str, list[float]],
        covariates_by_sku: dict[str, dict[str, list[float]]] | None = None,
        future_covariates_by_sku: dict[str, dict[str, float]] | None = None,
        quantity_audit: QuantityAudit | None = None,
    ):
        super().__init__(series_by_name)
        self.covariates_by_sku: dict[str, dict[str, list[float]]] = covariates_by_sku or {}
        self.future_covariates_by_sku: dict[str, dict[str, float]] = future_covariates_by_sku or {}
        self.quantity_audit: QuantityAudit | None = quantity_audit

_PRODUCT_COLS = ("sku", "product_id", "product", "item", "SKU", "Product", "material")
_QTY_COLS = ("demand", "quantity", "qty", "units", "sales", "Demand", "Quantity", "value")
_PERIOD_COLS = ("period", "date", "week", "month", "Period", "Date", "t")


@dataclass(frozen=True)
class SkuForecast:
    """One SKU's forecastability class, chosen method, next-period forecast and value-add."""

    name: str
    quadrant: str
    adi: float
    cv2: float
    method: str
    forecast: float
    mae: float
    mape: float
    mase: float
    fva: float            # 1 - MASE; > 0 means the method beats the naive baseline
    beats_naive: bool
    n_periods: int
    #: Periodos del ciclo detectado en ESTA serie; 1 = sin estacion, naive lag-1.
    #: Viaja al reporte porque un MASE no se puede auditar sin saber contra que
    #: naive se escalo.
    season_length: int = 1
    #: `scaled` (MASE/RMSSE son numeros reales) | `exact` (el naive es perfecto
    #: aca, asi que NO ganarle es un veredicto, no un hueco) | `unavailable` (no
    #: hubo benchmark medible: ningun veredicto). Las tres dan MASE infinito en
    #: dos casos, y decir "no pudimos validar" cuando la verdad es "el naive ya
    #: gana" es otra afirmacion, y la equivocada.
    benchmark_state: str = "unavailable"
    #: Periodos marcados como excepcionales (promocion, pedido grande, liquidacion,
    #: error de tipeo). Se REPORTAN, nunca se limpian a espaldas del llamador: una
    #: serie corregida en silencio es un pronostico que nadie puede auditar.
    n_outliers: int = 0
    outlier_periods: tuple[int, ...] = ()
    #: Signed forecast error over the fitted history, **`fitted - actual`**: positive means
    #: the method runs HIGH. The sign is this repo's own (`forecast_metrics.bias`,
    #: `verify.backtest`, `outliers.py`), and it is stated because the field once carried
    #: the opposite sign while claiming this one. MAPE says how wrong, this says in which
    #: direction, which is the half a planner acts on (Vandeput 2021, sec 2.2) and the half
    #: the job used to discard.
    bias: float = float("nan")
    #: Tracking signal de la historia: error acumulado / MAD acumulada, y su veredicto
    #: contra :data:`TRACKING_SIGNAL_BAND` (``in_band`` | ``over`` | ``under`` |
    #: ``undefined``). ``bias`` dice cuanto y para que lado; esto dice si el signo se
    #: SOSTUVO periodo a periodo. La diferencia es la accion: un error grande y
    #: compensado se cubre con buffer (``sigma_e``), un error sostenido se arregla
    #: reajustando el metodo -- ningun z-factor corrige un error de nivel.
    tracking_signal: float = float("nan")
    bias_verdict: str = "undefined"
    #: Sobre cuantos errores one-step se calculo ese TS. Sin este numero el veredicto
    #: no es auditable: con n errores, |TS| <= n, asi que "in_band" sobre 4 errores no
    #: dice "sin sesgo", dice "la banda era inalcanzable". 0 = no se publico veredicto
    #: (demanda intermitente: los residuos por periodo miden la intermitencia, no el sesgo).
    tracking_signal_periods: int = 0
    #: Dispersion of the forecast, and which one it is (see ForecastResult.sigma_source):
    #: forecast_error | demand_std_fallback | unavailable. Safety stock cannot be sized
    #: from a point, so shipping the point alone was never enough.
    error_std: float = float("nan")
    sigma_source: str = "unavailable"
    #: 80% band around the point (P10 floored at zero: negative demand is not a scenario).
    #: ``None`` when no dispersion was estimable - never a fabricated zero-width band.
    p10: float | None = None
    p90: float | None = None
    #: This SKU's MAPE in the previous frozen cycle, and the change since (negative
    #: = the forecast improved). ``None`` when the SKU was not in that cycle - a
    #: new SKU has no track record, and calling that 0.0 would invent one.
    previous_mape: float | None = None
    mape_change_vs_previous: float | None = None
    causal_result: CausalForecastResult | None = None
    causal_accepted: bool = False
    delta_aic: float | None = None
    #: Por que el ajuste causal NO corrio sobre las covariables de este SKU, en las
    #: palabras del motor (una covariable de otro largo que la serie, menos de seis
    #: periodos). Vacio cuando corrio -- adoptado o rechazado -- o cuando no hubo
    #: covariables. No es un rechazo: el rechazo es una medicion (``delta_aic`` dice
    #: por cuanto) y una falla no midio nada, asi que el SKU sale con el univariado,
    #: ``delta_aic`` queda en ``None`` y el motivo viaja aca.
    causal_failure: str = ""


@dataclass(frozen=True)
class ForecastJobReport:
    """Portfolio forecast: per-SKU results (hardest-first), the mix and the policy options."""

    skus: tuple[SkuForecast, ...]
    mix: dict
    hardest: tuple[str, float]
    n_skus: int
    n_beating_naive: int
    mean_mase: float
    #: Portfolio-level accuracy: mean MAPE and mean SIGNED bias over the SKUs that
    #: could be backtested. MASE alone answers "better than naive?"; a planner is
    #: also asked "how far off, and in which direction" - that is these two.
    mean_mape: float
    mean_bias: float
    outcome: GuidedOutcome
    summary: str
    #: Cycle memory (see jobs/forecast_cycle.py). Flat scalars, and ``None`` on the
    #: first run rather than zeros - "no previous cycle" and "no change since the
    #: previous cycle" are different statements and must not print the same.
    cycle_id: str | None = None
    previous_cycle_id: str | None = None
    previous_mean_mape: float | None = None
    previous_mean_bias: float | None = None
    mean_mape_vs_previous: float | None = None
    mean_bias_vs_previous: float | None = None
    #: WHY there is no previous cycle, when there is none, in four words: "first
    #: cycle", "previous cycle unreadable", "no store: cycle memory off". Empty
    #: when one was read. A bare ``None`` on the five fields above prints all
    #: three the same, and only one of them is the client's fault to fix.
    no_baseline_reason: str = ""
    cycle_comparison: str = ""
    #: SKUs cuyo pronostico esta SESGADO (|TS| fuera de banda) sobre los residuos one-step
    #: de la historia -- no sobre el holdout: con 3 errores no hay veredicto posible. Se
    #: cuenta aparte de ``n_beating_naive``: un metodo puede ganarle al naive Y estar
    #: sesgado (le gana porque el naive esta peor, no porque el nivel este bien).
    n_biased: int = 0
    n_causal_accepted: int = 0
    causal_covariates: tuple[str, ...] = ()
    #: La tolerancia con la que corrio el gate causal. El deck la imprime de aca: un
    #: literal se queda en el default aunque ``run`` haya recibido otra.
    aic_tolerance: float = 2.0
    quantity_audit: QuantityAudit | None = None


def _aic_gate(aic_tolerance: float) -> str:
    """The causal gate as the summary and the deck both print it: one writer, so the two
    cannot drift apart again (the deck used to print a literal -2.0)."""
    return f"ΔAIC <= -{aic_tolerance:g}"


def prepare_records(df: pd.DataFrame, params: dict | None = None) -> ForecastPayload:
    """Sniff demand columns and optional exogenous covariates, building per-SKU series.

    Required columns: product and quantity (raises ValueError listing any missing). A period
    column, when present, orders each SKU's series. Missing demand -> 0; negatives floored.
    Exogenous covariates (promo, price, events) are extracted into ForecastPayload.
    """
    params = params or {}
    product_col = _pick_column(df, params.get("product_col"), _PRODUCT_COLS)
    qty_col = _pick_column(df, params.get("qty_col"), _QTY_COLS)
    if product_col is None or qty_col is None:
        missing = [n for n, c in (("product", product_col), ("quantity", qty_col)) if c is None]
        cols = list(df.columns)[:10]
        raise ValueError(
            f"could not find {', '.join(missing)}; pass them in params (columns seen: {cols})"
        )
    period_col = _pick_column(df, params.get("period_col"), _PERIOD_COLS)

    covar_param = params.get("covariate_cols") or params.get("covariates")
    if covar_param:
        covar_cols = [str(c) for c in covar_param if str(c) in df.columns]
    else:
        known_non_covars = {product_col, qty_col}
        if period_col:
            known_non_covars.add(period_col)
        covar_cols = [
            c for c in df.columns
            if c not in known_non_covars
            and (
                str(c).lower() in _COVARIATE_CANDIDATES
                or any(cand in str(c).lower() for cand in ("promo", "discount", "event", "holiday", "price", "marketing"))
            )
        ]

    cols = [product_col, qty_col] + ([period_col] if period_col else []) + covar_cols
    q_audit = audit_quantities(
        df,
        quantity_col=qty_col,
        product_col=product_col,
        kind=FLOW,
        threshold=float(params.get("negative_quantity_threshold", DEFAULT_NEGATIVE_THRESHOLD)),
    )
    work = df[cols].copy()
    work[qty_col] = pd.to_numeric(work[qty_col], errors="coerce").fillna(0.0).clip(lower=0.0)
    for c in covar_cols:
        work[c] = pd.to_numeric(work[c], errors="coerce").fillna(0.0)

    series_by_name: dict[str, list[float]] = {}
    covariates_by_sku: dict[str, dict[str, list[float]]] = {}
    future_covariates_by_sku: dict[str, dict[str, float]] = {}

    fut_param = params.get("future_covariates") or {}

    for product, group in work.groupby(product_col, sort=False):
        if period_col:
            group = group.sort_values(period_col)
        sku_name = str(product)
        series_by_name[sku_name] = [float(v) for v in group[qty_col].tolist()]

        if covar_cols:
            covars: dict[str, list[float]] = {}
            futs: dict[str, float] = {}
            for c in covar_cols:
                vals = [float(v) for v in group[c].tolist()]
                covars[c] = vals
                if isinstance(fut_param, dict) and sku_name in fut_param and isinstance(fut_param[sku_name], dict) and c in fut_param[sku_name]:
                    futs[c] = float(fut_param[sku_name][c])
                elif isinstance(fut_param, dict) and c in fut_param:
                    futs[c] = float(fut_param[c])
                else:
                    if any(w in c.lower() for w in ("promo", "event", "holiday", "discount")):
                        futs[c] = 0.0
                    else:
                        futs[c] = float(vals[-1]) if vals else 0.0
            covariates_by_sku[sku_name] = covars
            future_covariates_by_sku[sku_name] = futs

    if not series_by_name:
        raise ValueError("no demand series found in the data")
    return ForecastPayload(series_by_name, covariates_by_sku, future_covariates_by_sku, quantity_audit=q_audit)


def prepare(data_path: str, params: dict | None = None) -> dict[str, list[float]]:
    """Read a demand-history CSV and build the cleaned per-SKU series."""
    return prepare_records(read_client_csv(data_path), params)


def _backtest(series: list[float], method: str, *, holdout_fraction: float, min_periods: int):
    """Hold out the tail, fit on the head, and score the flat forecast (None if too short).

    El naive de referencia sale de la serie, no de una constante: si repite cada m
    periodos, MASE y RMSSE se escalan contra el naive ESTACIONAL. Contra un lag-1,
    un pronostico plano sobre una serie que alterna alto/bajo parece excelente --
    el benchmark esta oscilando de punta a punta todos los periodos, y el FVA que
    sale de ahi es un elogio prestado.
    """
    n = len(series)
    if n < min_periods:
        return None
    h = min(max(1, round(n * holdout_fraction)), n - 2)
    if h < 1:
        return None
    train = series[:-h]
    test = series[-h:]
    fc = forecast_demand(train, method=method).forecast
    return compute_metrics(
        test, [fc] * h, train=train, season_length=detect_season_length(train)
    )


def _policy_outcome(
    *, base_summary: str, beating_share: float, regular_share: float, lumpy_share: float,
    n_unvalidated: int = 0, n_skus: int = 0,
    n_biased: int = 0, biased_names: tuple[str, ...] = (),
) -> GuidedOutcome:
    """Rank three forecasting policies (accuracy vs ops simplicity vs manual effort).

    ``n_unvalidated`` is the count of SKUs too short to backtest (MASE=inf) - too
    little history to know whether the chosen method actually beats naive. Instead
    of silently shipping the same confident label as a well-backed forecast, this
    states the gap as a residual (never a bare/empty risk) and dampens confidence
    proportionally to how much of the portfolio could not be validated.

    ``n_biased`` es otra cosa y por eso NO toca la confianza: el sesgo se MIDIO (el
    tracking signal salio de la banda), asi que no es un hueco de datos sino un
    resultado incomodo. Va como residual porque cambia lo que hay que hacer -- esos
    SKUs no se arreglan con mas buffer -- y la confianza del entregable no es el
    lugar donde se castiga una mala noticia bien medida.
    """
    scenarios = [
        Scenario(
            "auto_per_segment",
            "Adopt the SBC-recommended method per SKU (AutoETS for regular, TSB for intermittent when available)",
            {"accuracy": beating_share, "ops_simplicity": 0.5, "manual_effort": 0.15},
            action="apply per-segment auto method selection",
            tradeoffs="best accuracy; one-time setup of per-segment automation",
        ),
        Scenario(
            "global_ses",
            "Run a single smoothing model across every SKU (SES / AutoETS)",
            {"accuracy": regular_share, "ops_simplicity": 1.0, "manual_effort": 0.0},
            action="apply one global smoothing model",
            tradeoffs="simplest to operate; over-forecasts intermittent/lumpy demand",
        ),
        Scenario(
            "review_lumpy",
            "Auto-forecast the forecastable SKUs; route lumpy demand to planner review",
            {"accuracy": min(1.0, beating_share + 0.1), "ops_simplicity": 0.5, "manual_effort": lumpy_share},
            action="auto for smooth/erratic/intermittent; manual review for lumpy",
            tradeoffs="captures the hardest SKUs with human judgement; adds review effort",
        ),
    ]
    objectives = [
        Objective("accuracy", weight=3.0, maximize=True),
        Objective("ops_simplicity", weight=1.0, maximize=True),
        Objective("manual_effort", weight=0.5),  # cost-like -> minimized
    ]
    confidence = 0.8
    residuals: list[Residual] = []
    if n_unvalidated > 0:
        unvalidated_share = n_unvalidated / n_skus if n_skus else 0.0
        confidence = round(confidence * (1.0 - 0.5 * unvalidated_share), 2)
        residuals.append(Residual(
            description=f"{n_unvalidated} of {n_skus} SKU(s) had too little demand history to "
                        "backtest - their forecast accuracy (MASE) could not be validated.",
            risk_if_skipped="the chosen method for these SKUs is unverified; a poor fit could go "
                            "unnoticed until a stockout or an excess-stock event exposes it.",
        ))
    if n_biased > 0:
        named = ", ".join(biased_names[:3]) + ("..." if len(biased_names) > 3 else "")
        residuals.append(Residual(
            description=f"{n_biased} SKU(s) carry a biased forecast (|tracking signal| > "
                        f"{TRACKING_SIGNAL_BAND:g}): {named}. Their one-step errors point the same "
                        "way period after period, so the LEVEL is wrong, not just noisy.",
            risk_if_skipped="safety stock sized on a biased forecast inherits a directional error - "
                            "an over-forecast piles up excess, an under-forecast runs dry, and a "
                            "larger z-factor corrects neither. Re-fit the method before locking the plan.",
        ))
    return decide(base_summary, scenarios, objectives, confidence=confidence,
                  residuals=residuals or None)


#: z(0.90): half-width of an 80% band (P10-P90) under a normal error.
_Z80 = 1.2815515655446004


def _dispersion(fc) -> float | None:
    """The sigma the band is drawn with, or ``None`` when none was estimable.

    Reuses ``ForecastResult.sigma_source`` instead of re-deciding: the engine and the
    band must never disagree about which dispersion is in play.
    """
    if fc.sigma_source == "forecast_error_oos":
        return float(fc.error_std_oos)
    if fc.sigma_source == "forecast_error":
        return float(fc.error_std)
    if fc.sigma_source == "demand_std_fallback":
        return float(fc.demand_std)
    return None


def _benchmark_state(metrics) -> str:
    """`scaled` | `exact` | `unavailable` -- que pudo decir el naive de referencia."""
    if metrics is None or metrics.naive_obs <= 0:
        return "unavailable"
    if metrics.naive_mae == 0.0 or metrics.naive_rmse == 0.0:
        return "exact"
    return "scaled" if math.isfinite(metrics.mase) else "unavailable"


def _sku_forecast(
    f, series: list[float], memory: CycleMemory,
    *, holdout_fraction: float, min_periods: int,
    covariates: dict[str, list[float]] | None = None,
    future_covariates: dict[str, float] | None = None,
    aic_tolerance: float = 2.0,
) -> SkuForecast:
    """One SKU's row: point, band, backtest, and last cycle's error beside today's."""
    _m = detect_season_length(series)
    try:
        _outliers = scan_outliers(series, season_length=_m)
    except ValueError:
        _outliers = OutlierReport(cleaned=tuple(series), flagged=(), n_flagged=0)
    fc = forecast_demand(series, method=f.recommended_method)
    point = float(fc.forecast)
    chosen_method = f.recommended_method
    causal_res: CausalForecastResult | None = None
    causal_accepted = False
    delta_aic: float | None = None
    causal_failure = ""

    # Sin piso de periodos aca: la regla de seis vive en el motor, y su negativa
    # viaja como cualquier otra falla de datos. Una copia local la callaba.
    if covariates:
        fut = dict(future_covariates or {})
        for cname, cvals in covariates.items():
            if cname not in fut:
                fut[cname] = float(cvals[-1]) if cvals else 0.0
        try:
            causal_res = fit_causal_forecast(
                y=series,
                covariates=covariates,
                future_covariates=fut,
                aic_tolerance=aic_tolerance,
            )
        except ValueError as exc:
            # ValueError es como el motor rechaza DATOS que no puede ajustar (una
            # covariable de otro largo que la serie, menos de seis periodos, un valor
            # no numerico; numpy deriva LinAlgError de ValueError). El SKU sigue con el
            # univariado y lo DICE. Cualquier otra excepcion es un defecto del codigo
            # y levanta: el ``except Exception: pass`` de antes la escondia detras del
            # univariado. Sin mensaje, el tipo: un motivo vacio se lee "no hubo falla".
            causal_failure = str(exc).strip() or type(exc).__name__
        else:
            delta_aic = causal_res.delta_aic
            if causal_res.verdict == "causal_accepted":
                causal_accepted = True
                point = float(causal_res.forecast)
                chosen_method = causal_res.method
    sigma = _dispersion(fc)
    metrics = _backtest(
        series, f.recommended_method,
        holdout_fraction=holdout_fraction, min_periods=min_periods,
    )
    if metrics is not None and math.isfinite(metrics.mase):
        mase, mape, mae = metrics.mase, metrics.mape, metrics.mae
        fva, beats = 1.0 - mase, mase < 1.0
    else:
        mase, mape, mae = float("inf"), float("inf"), float("nan")
        fva, beats = 0.0, False
    was = None if memory.previous is None else memory.previous.mape_by_sku.get(f.name)
    # El tracking signal se lee de la MISMA serie que ``bias``: los errores one-step
    # que el motor ya guarda en ``ForecastResult.errors``. Se probo antes contra el
    # holdout del backtest y no sirve para veredicto: con h errores, |TS| <= h
    # siempre, asi que con el 25% de una serie de 12 periodos (h=3) la banda +-6 es
    # inalcanzable y "in_band" habria sido una tranquilidad fabricada.
    #
    # Demanda intermitente: el TS NO se publica. Los residuos por periodo de
    # Croston/TSB son estructuralmente de un solo signo (cada periodo sin demanda
    # aporta un error chico positivo, cada ocurrencia uno grande negativo), asi que
    # el cociente mide la intermitencia, no el sesgo, y marcaria a todos los SKU
    # lentos como "corre bajo".
    ts = float("nan") if fc.is_intermittent else tracking_signal_from_errors(fc.errors)
    verdict = (
        "undefined"
        if fc.is_intermittent
        else bias_verdict(ts, n_errors=len(fc.errors))
    )
    return SkuForecast(
        name=f.name, quadrant=f.quadrant, adi=f.adi, cv2=f.cv2, method=chosen_method,
        season_length=_m,
        benchmark_state=_benchmark_state(metrics),
        n_outliers=_outliers.n_flagged,
        outlier_periods=_outliers.flagged,
        forecast=point, mae=mae, mape=mape, mase=mase, fva=fva, beats_naive=beats,
        n_periods=f.n_periods,
        bias=float(fc.bias), error_std=float(fc.error_std), sigma_source=fc.sigma_source,
        tracking_signal=ts, bias_verdict=verdict,
        tracking_signal_periods=(0 if fc.is_intermittent else len(fc.errors)),
        p10=(max(0.0, point - _Z80 * sigma) if sigma is not None else None),
        p90=(point + _Z80 * sigma if sigma is not None else None),
        previous_mape=was,
        mape_change_vs_previous=(
            None if was is None or not math.isfinite(mape) else mape - was
        ),
        causal_result=causal_res,
        causal_accepted=causal_accepted,
        delta_aic=delta_aic,
        causal_failure=causal_failure,
    )


def _policy_and_summary(seg, skus: list[SkuForecast]) -> tuple[GuidedOutcome, str]:
    """The ranked-policy outcome plus the one-line summary that names the winner."""
    n = len(skus)
    n_beating = sum(1 for s in skus if s.beats_naive)
    # Un SKU cuyo naive es EXACTO no es un SKU sin validar: es un veredicto ("nada
    # puede ganarle a repetir el ciclo anterior"). Contarlo como hueco de datos le
    # bajaba la confianza al entregable por una medicion que SI se hizo.
    n_validated = sum(1 for s in skus if s.benchmark_state in ("scaled", "exact"))
    biased = tuple(s.name for s in skus if s.bias_verdict in ("over", "under"))
    base_summary = (
        f"{n} SKUs segmented (smooth {seg.mix['smooth']}, erratic {seg.mix['erratic']}, "
        f"intermittent {seg.mix['intermittent']}, lumpy {seg.mix['lumpy']}); "
        f"{n_beating}/{n} beat the naive baseline."
    )
    outcome = _policy_outcome(
        base_summary=base_summary,
        beating_share=(n_beating / n if n else 0.0),
        regular_share=((seg.mix["smooth"] + seg.mix["erratic"]) / n if n else 0.0),
        lumpy_share=(seg.mix["lumpy"] / n if n else 0.0),
        n_unvalidated=n - n_validated,
        n_skus=n,
        n_biased=len(biased),
        biased_names=biased,
    )
    biased_txt = f" {len(biased)} of {n} carry a biased forecast (|TS| > {TRACKING_SIGNAL_BAND:g})." if biased else ""
    return outcome, (
        f"{base_summary}{biased_txt} Recommended policy: {recommend(outcome.options).label}."
    )


def _read_memory(store: StateStore | None) -> CycleMemory:
    """The previous frozen cycle, or the written-down reason there is none."""
    return forecast_cycle.NO_STORE_MEMORY if store is None else forecast_cycle.read_previous(store)


def _freeze(
    store: StateStore | None, cycle_id: str | None, skus: list[SkuForecast]
) -> forecast_cycle.FrozenCycle:
    """Write this cycle down, or say -- in the deliverable -- that nobody asked to."""
    if store is None:
        return forecast_cycle.NO_STORE_FREEZE
    return forecast_cycle.freeze(store, cycle_id or forecast_cycle.now_cycle_id(), skus)


def run(
    series_by_name: dict[str, list[float]],
    *,
    holdout_fraction: float = 0.25,
    min_backtest_periods: int = 4,
    store: StateStore | None = None,
    cycle_id: str | None = None,
    covariates_by_sku: dict[str, dict[str, list[float]]] | None = None,
    future_covariates_by_sku: dict[str, dict[str, float]] | None = None,
    aic_tolerance: float = 2.0,
) -> ForecastJobReport:
    """Segment, auto-forecast + backtest each SKU, and present ranked forecasting policies.

    Carries the cycle memory too, and it is OPT-IN. With a ``store``, the
    previous frozen cycle is read BEFORE anything is written (read after the
    write and "previous" would be today) and this cycle is frozen on the way out
    so the next run has a baseline. WITHOUT one, this run neither reads nor
    freezes anything and the report says so in words (``no_baseline_reason``,
    ``cycle_comparison``) -- never a zero and never a mute ``None``.

    ``store=None`` used to resolve to ``default_store()``, the shared unnamed
    partition. That made every caller who never named a client share one cycle
    memory, so two datasets in one process compared against each other; see
    ``forecast_cycle.NO_STORE_MEMORY``. Pass ``store=store_for(client_id)`` for
    one client's memory, ``store=default_store()`` to opt into the shared
    partition on purpose, and ``cycle_id`` to keep a run deterministic.
    """
    memory = _read_memory(store)
    seg = segment(series_by_name)
    covars_map = covariates_by_sku or getattr(series_by_name, "covariates_by_sku", {})
    fut_covars_map = future_covariates_by_sku or getattr(series_by_name, "future_covariates_by_sku", {})

    skus = [
        _sku_forecast(
            f, series_by_name[f.name], memory,
            holdout_fraction=holdout_fraction, min_periods=min_backtest_periods,
            covariates=covars_map.get(f.name),
            future_covariates=fut_covars_map.get(f.name),
            aic_tolerance=aic_tolerance,
        )
        for f in seg.items
    ]

    finite_mases = [s.mase for s in skus if math.isfinite(s.mase)]
    mean_mape = mean_finite(s.mape for s in skus)
    mean_bias = mean_finite(s.bias for s in skus)
    outcome, summary = _policy_and_summary(seg, skus)
    q_audit = getattr(series_by_name, "quantity_audit", None)
    if q_audit is not None and q_audit.disclosure():
        outcome = replace(
            outcome,
            residuals=[
                *outcome.residuals,
                Residual(
                    description=q_audit.disclosure(),
                    risk_if_skipped=(
                        "Negative demand rows were clipped to zero rather than interpreted "
                        "as returns; verify the source sign convention before locking buffers."
                    ),
                ),
            ],
        )
    n_causal = sum(1 for s in skus if s.causal_accepted)
    if n_causal > 0:
        summary += f" {n_causal} SKU(s) adopted causal multivariate forecast ({_aic_gate(aic_tolerance)})."
    failed = tuple(s.name for s in skus if s.causal_failure)
    if failed:
        named = ", ".join(failed[:3]) + ("..." if len(failed) > 3 else "")
        summary += (
            f" {len(failed)} SKU(s) carried covariates the causal fit could not use and keep "
            f"the univariate forecast: {named}."
        )
    frozen = _freeze(store, cycle_id, skus)

    all_covar_names = tuple(sorted({
        cname for s in skus if s.causal_result and s.causal_result.covariates_retained
        for cname in s.causal_result.covariates_retained
    }))

    return ForecastJobReport(
        skus=tuple(skus),
        mix=seg.mix,
        hardest=seg.hardest,
        n_skus=len(skus),
        n_beating_naive=sum(1 for s in skus if s.beats_naive),
        mean_mase=(sum(finite_mases) / len(finite_mases) if finite_mases else float("inf")),
        mean_mape=mean_mape,
        mean_bias=mean_bias,
        n_biased=sum(1 for s in skus if s.bias_verdict in ("over", "under")),
        outcome=outcome,
        summary=summary,
        n_causal_accepted=n_causal,
        causal_covariates=all_covar_names,
        aic_tolerance=aic_tolerance,
        quantity_audit=q_audit,
        **forecast_cycle.compare(memory, mean_mape, mean_bias, frozen),
    )


def verify(report: ForecastJobReport) -> list[str]:
    """QA gate: the options outcome honours the never-unprotected contract + finite forecasts."""
    issues = list(verify_guided(report.outcome))
    if report.quantity_audit is not None:
        issues.extend(report.quantity_audit.issues())
    if report.n_skus <= 0:
        issues.append("no SKUs to forecast")
    if not all(math.isfinite(s.forecast) for s in report.skus):
        issues.append("a forecast is not finite")
    # A read previous cycle that produced no delta would print a baseline the
    # client cannot act on; an empty comparison line would silently drop the
    # "better or worse" half of the deliverable.
    if report.previous_cycle_id is not None and report.mean_mape_vs_previous is None:
        issues.append("a previous cycle was read but no comparison was computed")
    if not report.cycle_comparison.strip():
        issues.append("the cycle comparison is empty")
    # No previous cycle is three different statements (first one on record, one
    # that would not load, no store given at all) and only one of them is the
    # client's to act on. A mute None for all three is the failure this field exists
    # to prevent, so the gate is on the reason being said, not just on the None.
    if report.previous_cycle_id is None and not report.no_baseline_reason.strip():
        issues.append("there is no previous cycle and the report does not say why")
    # El veredicto de sesgo y el numero que lo sostiene tienen que poder auditarse
    # juntos: un SKU que dice "over" con un TS en banda (o "in_band" con un NaN) es
    # una superficie que afirma algo que su propia medicion no respalda.
    for s in report.skus:
        if s.bias_verdict not in BIAS_VERDICTS:
            issues.append(f"{s.name}: unknown bias verdict {s.bias_verdict!r}")
        elif s.tracking_signal_periods <= 0:
            # Sin errores medidos no se puede afirmar NADA: ni "en banda" ni un
            # numero que lo insinue. Es la misma regla que la negativa del motor.
            if s.bias_verdict != "undefined" or math.isfinite(s.tracking_signal):
                issues.append(
                    f"{s.name}: bias verdict {s.bias_verdict!r} with no measured error "
                    "series - it must be 'undefined' with no tracking signal"
                )
        elif s.bias_verdict != bias_verdict(s.tracking_signal, n_errors=s.tracking_signal_periods):
            issues.append(
                f"{s.name}: bias verdict {s.bias_verdict!r} does not match "
                f"tracking signal {s.tracking_signal:g} over {s.tracking_signal_periods} error(s)"
            )
    return issues


def _fmt(x: float) -> object:
    """Round for the operational CSV, leaving non-finite values blank-friendly."""
    return round(x, 4) if math.isfinite(x) else ""


def _pct(x: float | None) -> str:
    """A rate as a percentage for the deck, or "n/a" when there is nothing to show."""
    return f"{x * 100:.1f}%" if x is not None and math.isfinite(x) else "n/a"


def _delta_pp(x: float | None, no_baseline_reason: str = "first cycle") -> str:
    """A change in a rate, in percentage points, signed. Never a bare 0.0 stand-in
    for "unknown": a missing delta says WHICH kind of missing it is, in words.

    ``no_baseline_reason`` comes from the report rather than being assumed here:
    "first cycle" is a claim about the store's contents, and a run given no store
    never looked at one."""
    if x is None:
        return f"n/a ({no_baseline_reason or 'no previous cycle'})"
    return f"{x * 100:+.1f} pp" if math.isfinite(x) else "n/a"


def write_operational(report: ForecastJobReport, out_dir: str | Path, client: str = "Client") -> dict[str, Path]:
    """The machine-readable deliverable: one row per SKU with its class, method and value-add."""
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "name": s.name,
            "quadrant": s.quadrant,
            "adi": _fmt(s.adi),
            "cv2": round(s.cv2, 4),
            "method": s.method,
            "forecast": round(s.forecast, 2),
            "p10": "" if s.p10 is None else round(s.p10, 2),
            "p90": "" if s.p90 is None else round(s.p90, 2),
            "sigma": _fmt(s.error_std),
            "sigma_source": s.sigma_source,
            "bias": _fmt(s.bias),
            # El TS y su veredicto viajan juntos al CSV por la misma razon que
            # sigma y sigma_source: un numero sin la regla que lo interpreta obliga
            # al cliente a re-derivar contra que banda se lo comparo.
            "tracking_signal": _fmt(s.tracking_signal),
            "bias_verdict": s.bias_verdict,
            "tracking_signal_periods": s.tracking_signal_periods,
            "mape": _fmt(s.mape),
            "previous_mape": "" if s.previous_mape is None else round(s.previous_mape, 4),
            "mape_change_vs_previous": (
                "" if s.mape_change_vs_previous is None else round(s.mape_change_vs_previous, 4)
            ),
            "mase": _fmt(s.mase),
            "fva": round(s.fva, 4),
            "beats_naive": s.beats_naive,
            "causal_accepted": s.causal_accepted,
            "delta_aic": round(s.delta_aic, 2) if s.delta_aic is not None else "",
            "causal_failure": s.causal_failure,
            "n_periods": s.n_periods,
        }
        for s in report.skus
    ]
    return {"csv": write_summary_csv(rows, d / "forecast_register.csv")}


def build_deck(
    report: ForecastJobReport,
    *,
    client: str = "Client",
    prepared: str = "",
    citations: tuple[str, ...] = (),
    confidence: float = 0.8,
) -> Deliverable:
    """Compose the forecast study: which SKUs are forecastable, by what method, and the value-add."""
    mix = report.mix
    n = report.n_skus
    beat_pct = (report.n_beating_naive / n * 100) if n else 0.0
    hard_name, _ = report.hardest
    mean_mase_txt = f"{report.mean_mase:.2f}" if math.isfinite(report.mean_mase) else "n/a"

    summary = (
        f"Forecast study across {n} SKU(s): {mix['smooth']} smooth / {mix['erratic']} erratic / "
        f"{mix['intermittent']} intermittent / {mix['lumpy']} lumpy. {report.n_beating_naive}/{n} "
        f"({beat_pct:.0f}%) beat the naive baseline (mean MASE {mean_mase_txt})."
    )

    findings = [
        Finding(
            "Forecastability mix (Syntetos-Boylan)",
            f"smooth {mix['smooth']}, erratic {mix['erratic']}, intermittent {mix['intermittent']}, "
            f"lumpy {mix['lumpy']} - timing (ADI) x size variability (CV^2) sets the method per SKU.",
            impact="regular SKUs take SES; intermittent/lumpy take Croston - one global model misfits both",
        ),
        Finding(
            "Forecast value-add vs naive",
            f"{report.n_beating_naive}/{n} SKU(s) beat the naive baseline on a holdout backtest "
            f"(mean MASE {mean_mase_txt}); MASE < 1 means the chosen method adds value.",
            impact="adopt the method only where it beats naive; elsewhere naive is the honest default",
        ),
    ]
    if report.n_causal_accepted > 0:
        findings.append(Finding(
            f"Causal Multivariate Forecast ({report.n_causal_accepted} SKU(s) accepted)",
            f"{report.n_causal_accepted} of {n} SKU(s) met strict AIC gating "
            f"({_aic_gate(report.aic_tolerance)}) with "
            f"exogenous covariates ({', '.join(report.causal_covariates)}). Causal models replace "
            "the univariate baseline with verified explanatory power.",
            impact="forward promotional and pricing schedules directly uplift the demand projection",
        ))
    failed = [s for s in report.skus if s.causal_failure]
    if failed:
        listed = "; ".join(f"{s.name}: {s.causal_failure}" for s in failed[:4]) + (
            "..." if len(failed) > 4 else ""
        )
        findings.append(Finding(
            f"Causal forecast not evaluated ({len(failed)} SKU(s))",
            f"{len(failed)} of {n} SKU(s) carried exogenous covariates the causal fit could not "
            f"use - {listed}. They keep the univariate forecast. This is not a rejection: the "
            "covariates never reached the AIC gate, so nothing says whether they would have helped.",
            impact="each reason says what to fix in the data; re-run before planning on promotional "
                   "or pricing uplift for these SKUs",
        ))
    biased = [s for s in report.skus if s.bias_verdict in ("over", "under")]
    if biased:
        listed = ", ".join(
            f"{s.name} TS {s.tracking_signal:+.1f} ({'runs high' if s.bias_verdict == 'over' else 'runs low'})"
            for s in biased[:4]
        ) + ("..." if len(biased) > 4 else "")
        findings.append(Finding(
            "Forecast bias (tracking signal)",
            f"{len(biased)}/{n} SKU(s) outside the +/-{TRACKING_SIGNAL_BAND:g} band: {listed}. "
            "Their one-step errors point the same way period after period - the LEVEL is wrong, "
            "not just noisy.",
            impact="an over-forecast piles up excess and an under-forecast runs dry; the remedy is "
                   "re-fitting the method, not a bigger buffer (a larger z does not correct a level error)",
        ))
    worse = sorted(
        (s for s in report.skus if (s.mape_change_vs_previous or 0.0) > 0.0),
        key=lambda s: s.mape_change_vs_previous, reverse=True,
    )[:3]
    degraded = (
        " SKUs that got worse: "
        + ", ".join(f"{s.name} {_pct(s.previous_mape)} -> {_pct(s.mape)}" for s in worse)
        + "."
    ) if worse else ""
    findings.append(Finding(
        "Forecast accuracy vs the previous cycle",
        f"{report.cycle_comparison}{degraded}",
        impact="a MAPE with no frozen baseline cannot be managed - the delta is what says "
               "whether the plan is getting better or worse",
    ))

    hardest_skus = [s for s in report.skus if s.quadrant == "lumpy"][:3]
    if hardest_skus:
        names = ", ".join(s.name for s in hardest_skus)
        findings.append(Finding(
            "Hardest SKUs (lumpy) need a human in the loop",
            f"{names} are lumpy (irregular timing AND variable size) - statistical methods are weakest here.",
            impact="route lumpy SKUs to planner review or a service-level buffer, not a point forecast",
        ))
    else:
        findings.append(Finding(
            f"Hardest SKU to forecast: {hard_name}",
            "no lumpy SKUs; the hardest series still carries the most timing/size irregularity.",
            impact="watch this SKU's accuracy; it sets the floor on planning confidence",
        ))

    opts = report.outcome.options
    findings.append(Finding(
        "Recommended forecasting policy (choose one)",
        "; ".join(
            f"{i + 1}. {o.label}{' [recommended]' if o.recommended else ''} - {o.tradeoffs}"
            for i, o in enumerate(opts)
        ),
        impact="pick a policy; the recommended one is the best accuracy/effort balance",
    ))

    kpis = (
        Kpi("SKUs forecast", f"{n}", rationale="Series segmented and backtested"),
        Kpi("Beat naive", f"{report.n_beating_naive}/{n} ({beat_pct:.0f}%)", target="maximize",
            rationale="SKUs where the chosen method beats a naive baseline (MASE < 1)"),
        Kpi("Mean MASE", mean_mase_txt, target="minimize",
            rationale="Mean scaled error across backtested SKUs (< 1 is better than naive)"),
        Kpi("Mean MAPE", _pct(report.mean_mape), target="minimize",
            rationale="Mean absolute percentage error across backtested SKUs"),
        Kpi("Biased SKUs (|TS| > 6)", f"{report.n_biased}/{n}", target="minimize",
            rationale="SKUs whose one-step errors are consistently signed (tracking signal out of band)"),
        Kpi("MAPE vs previous cycle",
            _delta_pp(report.mean_mape_vs_previous, report.no_baseline_reason), target="minimize",
            rationale="Change in mean MAPE since the previous frozen cycle (negative = improving)"),
        Kpi("Intermittent + lumpy", f"{mix['intermittent'] + mix['lumpy']}", target="minimize",
            rationale="SKUs needing Croston / human review rather than smoothing"),
        Kpi("Hardest SKU", hard_name, rationale="Most irregular timing x size (lowest forecastability)"),
    )

    data_sources: tuple[DataSource, ...] = (
        DataSource("Demand history (sku / period / quantity)", "ERP / sales history", "weekly"),
        DataSource("Forecastability cut-offs (ADI 1.32 / CV^2 0.49)", "Syntetos-Boylan (2005)", "fixed"),
    )
    residual_txt = (
        "forecasts assume the history is representative; confirm promotions, new-product "
        "introductions and seasonality with the planner before locking the plan."
    )
    disc = report.quantity_audit.disclosure() if report.quantity_audit is not None else ""
    if disc:
        data_sources = data_sources + (DataSource("Negative quantities", disc, "per run"),)
        residual_txt = f"{residual_txt} {disc}"

    recommendations = [
        "Adopt the recommended forecasting policy as the default; re-segment quarterly as demand shifts.",
        "Use sigma_e (forecast-error std), not raw demand std, to size safety stock downstream.",
        "Hand lumpy SKUs to planner review or a service-level policy instead of a point forecast.",
    ]

    return Deliverable(
        title="Demand Forecasting & Forecastability",
        client=client,
        summary=summary,
        findings=tuple(findings),
        kpis=kpis,
        data_sources=data_sources,
        recommendations=tuple(recommendations),
        options=tuple(report.outcome.options),   # ranked policies -> the deck's "Options to act"
        citations=tuple(citations),
        confidence=confidence,
        residual=residual_txt,
        prepared=prepared,
    )
