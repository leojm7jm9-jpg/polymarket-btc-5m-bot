"""30-day historical stress-test & diagnostic backtest for v0.8 strategies."""

from __future__ import annotations

import json
import math
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from poly_btc5m.calibrate import (
    EvalSample,
    _predict_gaussian,
    brier_score,
    build_window_samples,
    expected_calibration_error,
    fetch_coinbase_1m_candles,
    log_loss,
    reliability_buckets,
)
from poly_btc5m.fees import calculate_fee
from poly_btc5m.models import (
    BtcSnapshot,
    FeeSchedule,
    MarketWindow,
    OrderBook,
    PriceLevel,
    Side,
    WindowPosition,
    round_to_tick,
)
from poly_btc5m.strategies import (
    SpotFairValueActiveStrategy,
    SpotFairValueBalancedStrategy,
    SpotFairValueStrategy,
)
from poly_btc5m.strategies.base import StrategyContext, norm_cdf


def _eval_model(
    samples: list[EvalSample],
    lookback: int,
    vol_floor: float,
    z_scale: float,
) -> dict[str, Any]:
    preds = [_predict_gaussian(s, lookback, vol_floor, z_scale)[0] for s in samples]
    ys = [s.y for s in samples]
    return {
        "n": len(samples),
        "brier": round(brier_score(preds, ys), 5),
        "log_loss": round(log_loss(preds, ys), 5),
        "ece": round(expected_calibration_error(preds, ys), 5),
        "reliability": reliability_buckets(preds, ys),
    }


def _regime_breakdown(
    samples: list[EvalSample],
    vol_q1: float,
    vol_q2: float,
    vol_q3: float,
) -> dict[str, Any]:
    def _stats(subset: list[EvalSample]) -> dict[str, Any]:
        if not subset:
            return {"n": 0}
        preds = [_predict_gaussian(s, 60, 0.00018, 1.20)[0] for s in subset]
        ys = [s.y for s in subset]
        confs = [p if p >= 0.5 else (1.0 - p) for p in preds]
        hits = [y if p >= 0.5 else (1 - y) for p, y in zip(preds, ys)]
        pred_mean = sum(confs) / len(confs)
        actual_rate = sum(hits) / len(hits)
        return {
            "n": len(subset),
            "brier": round(brier_score(preds, ys), 5),
            "ece": round(expected_calibration_error(preds, ys), 5),
            "pred_mean": round(pred_mean, 4),
            "actual_rate": round(actual_rate, 4),
            "gap": round(actual_rate - pred_mean, 4),
        }

    # 1. Volatility quartiles (60m vol)
    vol_groups = {
        "Q1_quiet": [s for s in samples if s.vols[60] <= vol_q1],
        "Q2_low_mid": [s for s in samples if vol_q1 < s.vols[60] <= vol_q2],
        "Q3_high_mid": [s for s in samples if vol_q2 < s.vols[60] <= vol_q3],
        "Q4_extreme": [s for s in samples if s.vols[60] > vol_q3],
    }

    # 2. Elapsed minute
    min_groups = {f"{m*60}s": [s for s in samples if s.minute == m] for m in (1, 2, 3, 4)}

    # 3. UTC sessions
    sess_groups: dict[str, list[EvalSample]] = {"Asia_00_08": [], "Europe_08_16": [], "US_16_24": []}
    for s in samples:
        hr = datetime.fromtimestamp(s.window_start_ts, tz=timezone.utc).hour
        if hr < 8:
            sess_groups["Asia_00_08"].append(s)
        elif hr < 16:
            sess_groups["Europe_08_16"].append(s)
        else:
            sess_groups["US_16_24"].append(s)

    # 4. 60s Momentum agreement (when directional edge is clear: |z| >= 0.35)
    aligned = [
        s
        for s in samples
        if abs(s.delta_log) > 0 and ((s.delta_log > 0 and s.mom_1m_log > 0.0001) or (s.delta_log < 0 and s.mom_1m_log < -0.0001))
    ]
    contra = [
        s
        for s in samples
        if abs(s.delta_log) > 0 and ((s.delta_log > 0 and s.mom_1m_log < -0.0001) or (s.delta_log < 0 and s.mom_1m_log > 0.0001))
    ]

    return {
        "vol_quartiles": {k: _stats(v) for k, v in vol_groups.items()},
        "elapsed_minutes": {k: _stats(v) for k, v in min_groups.items()},
        "utc_sessions": {k: _stats(v) for k, v in sess_groups.items()},
        "momentum_60s": {
            "aligned": _stats(aligned),
            "contra": _stats(contra),
        },
    }


def _simulate_strategy_benchmark(
    by_window: dict[int, list[EvalSample]],
    windows_sorted: list[int],
    benchmark_name: str,
    vol_q1: float,
    vol_q2: float,
    vol_q3: float,
) -> dict[str, Any]:
    """Run actual v0.8 strategy classes over 30d windows with 1-tick slip, fees & -$25 daily kill-switch."""
    rng = random.Random(42)
    fee_sched = FeeSchedule(rate=0.05, exponent=1.0, taker_only=True)

    # Pre-generate deterministic market-maker quotes per (window, minute) so all 3 strategies see identical books
    quotes: dict[tuple[int, int], tuple[float, float]] = {}
    for w_start in windows_sorted:
        bars = by_window[w_start]
        prev_up_mid = 0.50
        for s in bars:
            if benchmark_name == "efficient_mm":
                mm_vol = max(0.00020, s.vols[15])
                mm_sigma = max(1e-6, mm_vol * math.sqrt(s.remaining_sec))
                fair_mm = norm_cdf(max(-6.0, min(6.0, s.delta_log / mm_sigma)))
                jitter = rng.uniform(-0.035, 0.035)
                mm_mid = min(0.97, max(0.03, fair_mm + jitter))
            else:
                # Lagging MM: prices from 5m vol blended 35% with previous minute quote
                mm_vol = max(0.00028, s.vols[5])
                mm_sigma = max(1e-6, mm_vol * math.sqrt(s.remaining_sec))
                fair_mm = norm_cdf(max(-6.0, min(6.0, s.delta_log / mm_sigma)))
                jitter = rng.uniform(-0.045, 0.045)
                mm_mid = min(0.97, max(0.03, 0.65 * fair_mm + 0.35 * prev_up_mid + jitter))
            prev_up_mid = mm_mid
            up_ask = round_to_tick(min(0.98, max(0.02, mm_mid + 0.01)), 0.01, mode="up")
            dn_ask = round_to_tick(min(0.98, max(0.02, (1.0 - mm_mid) + 0.01)), 0.01, mode="up")
            quotes[(w_start, s.minute)] = (up_ask, dn_ask)

    builders = {
        "spot_fv_active": SpotFairValueActiveStrategy,
        "spot_fv_balanced": SpotFairValueBalancedStrategy,
        "spot_fv": SpotFairValueStrategy,
    }

    results: dict[str, Any] = {}
    for sname, cls in builders.items():
        strat = cls()
        cash = 200.0
        peak_equity = 200.0
        max_dd = 0.0
        cur_loss_streak = 0
        max_loss_streak = 0
        daily_pnl: dict[str, float] = {}
        kill_days: set[str] = set()
        gross_win = 0.0
        gross_loss = 0.0
        total_fees = 0.0
        trades = 0
        wins = 0
        slipped_rejects = 0

        price_buckets: dict[str, list[float]] = {"0.38-0.48": [], "0.48-0.58": [], "0.58-0.68": [], "0.68+": []}
        vol_buckets: dict[str, list[float]] = {"Q1_quiet": [], "Q2_low_mid": [], "Q3_high_mid": [], "Q4_extreme": []}
        min_buckets: dict[str, list[float]] = {"60s": [], "120s": [], "180s": [], "240s": []}

        for w_start in windows_sorted:
            day_key = datetime.fromtimestamp(w_start, tz=timezone.utc).strftime("%Y-%m-%d")
            if day_key in kill_days:
                continue

            win = MarketWindow(
                slug=f"btc-updown-5m-{w_start}",
                title="BT",
                condition_id="c",
                up_token_id="u",
                down_token_id="d",
                window_start_ts=w_start,
                window_end_ts=w_start + 300,
                order_min_size=5.0,
                tick_size=0.01,
                fee_schedule=fee_sched,
            )
            pos = WindowPosition()
            bars = by_window[w_start]
            winner = Side.UP if bars[0].y == 1 else Side.DOWN
            window_fills: list[tuple[Side, float, float, EvalSample]] = []

            for s in bars:
                if daily_pnl.get(day_key, 0.0) <= -25.0:
                    kill_days.add(day_key)
                    break

                up_ask, dn_ask = quotes[(w_start, s.minute)]
                up_bid = max(0.01, round(up_ask - 0.02, 2))
                dn_bid = max(0.01, round(dn_ask - 0.02, 2))
                up_book = OrderBook("u", bids=[PriceLevel(up_bid, 100.0)], asks=[PriceLevel(up_ask, 100.0)])
                dn_book = OrderBook("d", bids=[PriceLevel(dn_bid, 100.0)], asks=[PriceLevel(dn_ask, 100.0)])

                # Use 60m vol with floor=0.00018 (exact v0.8 BtcSpotFeed behavior)
                vol = max(0.00018, min(0.00250, s.vols[60]))
                mom_60s_pct = math.exp(s.mom_1m_log) - 1.0
                btc = BtcSnapshot(
                    spot=s.spot,
                    twap_60s=s.twap_60s,
                    window_open=s.window_open,
                    realized_vol_per_sqrt_sec=vol,
                    source="bt-30d",
                    timestamp=float(w_start) + s.elapsed_sec,
                    momentum_60s_pct=mom_60s_pct,
                )
                ctx = StrategyContext(
                    now=float(w_start) + s.elapsed_sec,
                    window=win,
                    btc=btc,
                    up_book=up_book,
                    down_book=dn_book,
                    position=pos,
                    resting_orders=[],
                    available_cash=cash,
                    max_per_window_usd=10.0,
                    min_order_shares=5.0,
                )
                dec = strat.evaluate(ctx)
                for intent in dec.orders_to_place:
                    raw_ask = up_ask if intent.side == Side.UP else dn_ask
                    fill_px = min(0.99, round(raw_ask + 0.01, 2))  # +1 tick slippage
                    if fill_px > intent.price + 1e-9:
                        slipped_rejects += 1
                        strat.on_order_result(win.slug, filled=False, now=ctx.now)
                        continue
                    fee = calculate_fee(intent.shares, fill_px, is_maker=False, schedule=fee_sched)
                    cost = intent.shares * fill_px + fee
                    if cost > cash + 1e-6:
                        strat.on_order_result(win.slug, filled=False, now=ctx.now)
                        continue
                    cash -= cost
                    total_fees += fee
                    if intent.side == Side.UP:
                        pos.up_shares += intent.shares
                        pos.up_cost += intent.shares * fill_px
                    else:
                        pos.down_shares += intent.shares
                        pos.down_cost += intent.shares * fill_px
                    pos.fees_paid += fee
                    strat.on_order_result(win.slug, filled=True, now=ctx.now)
                    window_fills.append((intent.side, fill_px, intent.shares, s))

            if pos.total_shares > 0:
                payout = pos.payout_for_winner(winner)
                gross_cost = pos.up_cost + pos.down_cost
                net_pnl = payout - gross_cost - pos.fees_paid
                cash += payout
                trades += 1
                if net_pnl > 0:
                    wins += 1
                    gross_win += net_pnl
                    cur_loss_streak = 0
                else:
                    gross_loss += abs(net_pnl)
                    cur_loss_streak += 1
                    max_loss_streak = max(max_loss_streak, cur_loss_streak)

                daily_pnl[day_key] = daily_pnl.get(day_key, 0.0) + net_pnl
                if daily_pnl[day_key] <= -25.0:
                    kill_days.add(day_key)

                peak_equity = max(peak_equity, cash)
                max_dd = max(max_dd, peak_equity - cash)

                # Attribute round PnL to first fill's regime for diagnostic buckets
                _, first_px, _, first_s = window_fills[0]
                if first_px < 0.48:
                    price_buckets["0.38-0.48"].append(net_pnl)
                elif first_px < 0.58:
                    price_buckets["0.48-0.58"].append(net_pnl)
                elif first_px < 0.68:
                    price_buckets["0.58-0.68"].append(net_pnl)
                else:
                    price_buckets["0.68+"].append(net_pnl)

                if first_s.vols[60] <= vol_q1:
                    vol_buckets["Q1_quiet"].append(net_pnl)
                elif first_s.vols[60] <= vol_q2:
                    vol_buckets["Q2_low_mid"].append(net_pnl)
                elif first_s.vols[60] <= vol_q3:
                    vol_buckets["Q3_high_mid"].append(net_pnl)
                else:
                    vol_buckets["Q4_extreme"].append(net_pnl)

                min_buckets[f"{first_s.minute*60}s"].append(net_pnl)

        def _agg_bucket(vals: list[float]) -> dict[str, Any]:
            if not vals:
                return {"n": 0, "wr": 0.0, "net": 0.0}
            w_cnt = sum(1 for v in vals if v > 0)
            return {
                "n": len(vals),
                "wr": round(100.0 * w_cnt / len(vals), 1),
                "net": round(sum(vals), 2),
            }

        worst_days = sorted(daily_pnl.items(), key=lambda x: x[1])[:3]
        results[sname] = {
            "trades": trades,
            "wins": wins,
            "win_rate": round(100.0 * wins / trades, 1) if trades else 0.0,
            "net_pnl": round(cash - 200.0, 2),
            "fees": round(total_fees, 2),
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else 99.9,
            "max_drawdown": round(max_dd, 2),
            "max_loss_streak": max_loss_streak,
            "kill_switch_days": len(kill_days),
            "slipped_rejects": slipped_rejects,
            "worst_3_utc_days": [(d, round(v, 2)) for d, v in worst_days],
            "by_price": {k: _agg_bucket(v) for k, v in price_buckets.items()},
            "by_vol": {k: _agg_bucket(v) for k, v in vol_buckets.items()},
            "by_minute": {k: _agg_bucket(v) for k, v in min_buckets.items()},
        }
    return results


def main() -> None:
    data_dir = Path("data")
    candles = fetch_coinbase_1m_candles(
        days=30,
        cache_path=data_dir / "btc_usd_1m_30d_cache.json",
        refresh=False,
    )
    samples, _ = build_window_samples(candles)
    windows_sorted = sorted({s.window_start_ts for s in samples})
    by_window: dict[int, list[EvalSample]] = {}
    for s in samples:
        by_window.setdefault(s.window_start_ts, []).append(s)

    # Split: earlier unseen 16 days vs recent 14 days
    split_ts = windows_sorted[int(len(windows_sorted) * (16.0 / 30.0))]
    earlier_16d = [s for s in samples if s.window_start_ts < split_ts]
    recent_14d = [s for s in samples if s.window_start_ts >= split_ts]

    vols_sorted = sorted(s.vols[60] for s in samples)
    q1 = vols_sorted[int(len(vols_sorted) * 0.25)]
    q2 = vols_sorted[int(len(vols_sorted) * 0.50)]
    q3 = vols_sorted[int(len(vols_sorted) * 0.75)]

    report = {
        "days": 30,
        "candles_count": len(candles),
        "total_windows": len(windows_sorted),
        "vol_quartiles_cutoffs": {
            "q1": round(q1, 6),
            "q2": round(q2, 6),
            "q3": round(q3, 6),
        },
        "earlier_16d_unseen": {
            "v07_baseline": _eval_model(earlier_16d, 5, 0.00028, 1.0),
            "v08_calibrated": _eval_model(earlier_16d, 60, 0.00018, 1.20),
        },
        "recent_14d": {
            "v07_baseline": _eval_model(recent_14d, 5, 0.00028, 1.0),
            "v08_calibrated": _eval_model(recent_14d, 60, 0.00018, 1.20),
        },
        "full_30d_regime_stress": _regime_breakdown(samples, q1, q2, q3),
        "strategy_sim_efficient_mm": _simulate_strategy_benchmark(
            by_window, windows_sorted, "efficient_mm", q1, q2, q3
        ),
        "strategy_sim_lagging_mm": _simulate_strategy_benchmark(
            by_window, windows_sorted, "lagging_mm", q1, q2, q3
        ),
    }
    out_path = data_dir / "backtest_30d_report.json"
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
