"""Tests for zero-lookahead historical calibration and walk-forward evaluation."""

from __future__ import annotations

import math

from poly_btc5m.calibrate import (
    Candle,
    _fit_symmetric_logistic,
    brier_score,
    build_window_samples,
    expected_calibration_error,
    log_loss,
)


def test_build_window_samples_and_symmetric_logistic() -> None:
    # Build 120 deterministic 1m candles (24 five-minute windows) with realistic up/down oscillation
    base_ts = 1796000100 - (1796000100 % 300)
    candles: list[Candle] = []
    price = 95000.0
    for i in range(120):
        ts = base_ts + i * 60
        step = 18.0 * math.sin(i * 0.45) + 6.0 * math.cos(i * 0.17)
        nxt = price + step
        candles.append(
            Candle(
                ts=ts,
                open=price,
                high=max(price, nxt) + 5.0,
                low=min(price, nxt) - 5.0,
                close=nxt,
            )
        )
        price = nxt

    samples, by_ts = build_window_samples(candles)
    assert len(samples) > 0
    assert len(by_ts) == 120
    assert all(s.minute in (1, 2, 3, 4) for s in samples)

    # Fit symmetric logistic on synthetic separable features
    xs = [(1.2, 0.5, 0.1), (-1.2, -0.5, -0.1), (0.8, 0.2, 0.0), (-0.8, -0.2, 0.0)]
    ys = [1, 0, 1, 0]
    w_z, w_mom, _ = _fit_symmetric_logistic(xs, ys, l2=1.0)
    assert w_z > 0
    assert w_mom >= 0

    preds = [0.8, 0.2, 0.7, 0.3]
    assert 0.0 < brier_score(preds, ys) < 0.25
    assert 0.0 < log_loss(preds, ys) < 0.5
    assert abs(expected_calibration_error(preds, ys) - 0.25) < 1e-9
