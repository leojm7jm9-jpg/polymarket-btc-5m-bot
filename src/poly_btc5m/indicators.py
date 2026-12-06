"""Zero-lookahead technical regime indicators (1m Wilder RSI-14 and 15m Bollinger %B)."""

from __future__ import annotations

import math
from typing import Literal

from poly_btc5m.models import Side


def compute_rsi_and_bb_pct_b(
    closes_1m: dict[int, float],
    now: float,
    live_spot: float,
    *,
    rsi_period: int = 14,
    bb_period: int = 15,
    bb_std: float = 2.0,
    max_gap_sec: int = 180,
    max_history_bars: int = 45,
) -> tuple[float | None, float | None]:
    """Compute causal 1m Wilder RSI(14) and 15m Bollinger %B using only past closed 1m bars + live_spot."""
    if live_spot <= 0.0:
        return None, None

    cur_min = (int(now) // 60) * 60
    past = sorted((k, float(px)) for k, px in closes_1m.items() if k < cur_min and px > 0.0)
    if not past:
        return None, None

    if (cur_min - past[-1][0]) > max_gap_sec:
        return None, None

    contiguous_rev: list[float] = [past[-1][1]]
    prev_ts = past[-1][0]
    for ts, px in reversed(past[:-1]):
        if len(contiguous_rev) >= max_history_bars:
            break
        if (prev_ts - ts) > max_gap_sec:
            break
        contiguous_rev.append(px)
        prev_ts = ts

    series = list(reversed(contiguous_rev))
    series.append(float(live_spot))

    rsi: float | None = None
    if len(series) >= rsi_period + 1:
        diffs = [series[i] - series[i - 1] for i in range(1, len(series))]
        avg_gain = sum(max(d, 0.0) for d in diffs[:rsi_period]) / rsi_period
        avg_loss = sum(max(-d, 0.0) for d in diffs[:rsi_period]) / rsi_period
        for d in diffs[rsi_period:]:
            avg_gain = (avg_gain * (rsi_period - 1) + max(d, 0.0)) / rsi_period
            avg_loss = (avg_loss * (rsi_period - 1) + max(-d, 0.0)) / rsi_period
        if avg_loss <= 1e-12:
            rsi = 100.0 if avg_gain > 1e-12 else 50.0
        else:
            rs = avg_gain / avg_loss
            rsi = 100.0 - 100.0 / (1.0 + rs)

    pct_b: float | None = None
    if len(series) >= bb_period:
        win = series[-bb_period:]
        sma = sum(win) / bb_period
        var = sum((x - sma) ** 2 for x in win) / bb_period
        std = math.sqrt(max(var, 0.0))
        bw = 2.0 * bb_std * std
        if bw <= sma * 1e-5:
            pct_b = 0.5
        else:
            pct_b = (float(live_spot) - (sma - bb_std * std)) / bw

    return rsi, pct_b


def classify_stretch(
    side: Side,
    rsi: float | None,
    bb_pct_b: float | None,
    *,
    rsi_hi: float = 78.0,
    bb_hi: float = 0.95,
    ultra_rsi_hi: float = 88.0,
    ultra_bb_hi: float = 1.05,
) -> Literal["none", "soft", "hard"]:
    """Classify dual-confirmed extreme stretch in the direction of `side`."""
    if rsi is None or bb_pct_b is None:
        return "none"

    rsi_lo = 100.0 - rsi_hi
    bb_lo = 1.0 - bb_hi
    ultra_rsi_lo = 100.0 - ultra_rsi_hi
    ultra_bb_lo = 1.0 - ultra_bb_hi

    if side == Side.UP:
        if rsi > ultra_rsi_hi and bb_pct_b > ultra_bb_hi:
            return "hard"
        if rsi > rsi_hi and bb_pct_b > bb_hi:
            return "soft"
        return "none"

    if rsi < ultra_rsi_lo and bb_pct_b < ultra_bb_lo:
        return "hard"
    if rsi < rsi_lo and bb_pct_b < bb_lo:
        return "soft"
    return "none"
