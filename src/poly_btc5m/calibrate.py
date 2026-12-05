"""Walk-forward historical probability calibration and local Polymarket DB replay."""

from __future__ import annotations

import glob
import json
import math
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from poly_btc5m.strategies.base import norm_cdf

COINBASE_CANDLES_URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
BINANCE_KLINES_URL = "https://api.binance.com/api/v3/klines"
DEFAULT_VOL_PER_SQRT_SEC = 0.00035


@dataclass(frozen=True)
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class EvalSample:
    window_start_ts: int
    minute: int  # 1..4 (elapsed 60, 120, 180, 240s)
    elapsed_sec: float
    remaining_sec: float
    window_open: float
    spot: float
    twap_60s: float
    delta_log: float
    mom_1m_log: float
    vols: dict[int, float]  # lookback_min -> per-sqrt-sec log-return std
    vol_ratio: float  # vol_5m / vol_30m
    y: int  # 1 if window close >= window_open else 0


def _sigmoid(x: float) -> float:
    if x >= 35.0:
        return 1.0 - 1e-15
    if x <= -35.0:
        return 1e-15
    return 1.0 / (1.0 + math.exp(-x))


def brier_score(preds: list[float], ys: list[int]) -> float:
    if not preds:
        return 0.0
    return sum((p - y) ** 2 for p, y in zip(preds, ys)) / len(preds)


def log_loss(preds: list[float], ys: list[int]) -> float:
    if not preds:
        return 0.0
    eps = 1e-12
    total = 0.0
    for p, y in zip(preds, ys):
        pc = min(1.0 - eps, max(eps, p))
        total -= y * math.log(pc) + (1 - y) * math.log(1.0 - pc)
    return total / len(preds)


def expected_calibration_error(preds: list[float], ys: list[int], n_bins: int = 10) -> float:
    if not preds:
        return 0.0
    total = len(preds)
    ece = 0.0
    for b in range(n_bins):
        lo = b / n_bins
        hi = (b + 1) / n_bins
        idxs = [
            i
            for i, p in enumerate(preds)
            if (p >= lo and (p < hi or (b == n_bins - 1 and p <= hi)))
        ]
        if not idxs:
            continue
        mean_p = sum(preds[i] for i in idxs) / len(idxs)
        mean_y = sum(ys[i] for i in idxs) / len(idxs)
        ece += (len(idxs) / total) * abs(mean_p - mean_y)
    return ece


def reliability_buckets(preds: list[float], ys: list[int]) -> list[dict[str, Any]]:
    """Fold symmetric probabilities into confidence buckets [0.50, 1.00] for readability."""
    bins = [
        (0.50, 0.55),
        (0.55, 0.60),
        (0.60, 0.65),
        (0.65, 0.70),
        (0.70, 0.80),
        (0.80, 1.01),
    ]
    out: list[dict[str, Any]] = []
    for lo, hi in bins:
        confs: list[float] = []
        hits: list[int] = []
        for p, y in zip(preds, ys):
            conf = p if p >= 0.5 else (1.0 - p)
            hit = y if p >= 0.5 else (1 - y)
            if lo <= conf < hi:
                confs.append(conf)
                hits.append(hit)
        if confs:
            out.append(
                {
                    "range": f"{lo:.2f}-{min(1.0, hi):.2f}",
                    "n": len(confs),
                    "pred_mean": round(sum(confs) / len(confs), 4),
                    "actual_rate": round(sum(hits) / len(hits), 4),
                    "gap": round((sum(hits) / len(hits)) - (sum(confs) / len(confs)), 4),
                }
            )
    return out


def fetch_coinbase_1m_candles(
    days: int = 14,
    cache_path: Path = Path("data/btc_usd_1m_cache.json"),
    refresh: bool = False,
) -> list[Candle]:
    """Fetch and cache 1-minute BTC-USD candles from Coinbase (Binance USDT fallback)."""
    now = int(time.time())
    end_ts = (now // 60) * 60
    start_ts = end_ts - days * 86400

    if not refresh and cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                isinstance(raw, dict)
                and raw.get("days") == days
                and (now - int(raw.get("fetched_at", 0))) < 1800
                and isinstance(raw.get("candles"), list)
                and len(raw["candles"]) >= days * 1200
            ):
                return [
                    Candle(int(c[0]), float(c[1]), float(c[2]), float(c[3]), float(c[4]))
                    for c in raw["candles"]
                ]
        except Exception:
            pass

    by_ts: dict[int, Candle] = {}
    chunk_sec = 290 * 60
    with httpx.Client(headers={"User-Agent": "poly-btc5m-calibrate/0.7"}, timeout=12.0) as client:
        cur_end = end_ts
        while cur_end > start_ts:
            cur_start = max(start_ts, cur_end - chunk_sec)
            ok = False
            for attempt in range(3):
                try:
                    resp = client.get(
                        COINBASE_CANDLES_URL,
                        params={
                            "granularity": 60,
                            "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cur_start)),
                            "end": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cur_end)),
                        },
                    )
                    if resp.status_code == 429:
                        time.sleep(0.5 * (attempt + 1))
                        continue
                    resp.raise_for_status()
                    rows = resp.json()
                    for row in rows:
                        # Coinbase format: [time, low, high, open, close, volume]
                        ts = int(row[0])
                        by_ts[ts] = Candle(
                            ts=ts,
                            open=float(row[3]),
                            high=float(row[2]),
                            low=float(row[1]),
                            close=float(row[4]),
                        )
                    ok = True
                    break
                except Exception:
                    time.sleep(0.3 * (attempt + 1))
            if not ok:
                break
            cur_end = cur_start
            time.sleep(0.12)

        # Fallback to Binance if Coinbase returned too few candles
        if len(by_ts) < days * 1000:
            cur_ms = start_ts * 1000
            end_ms = end_ts * 1000
            while cur_ms < end_ms:
                try:
                    resp = client.get(
                        BINANCE_KLINES_URL,
                        params={
                            "symbol": "BTCUSDT",
                            "interval": "1m",
                            "startTime": cur_ms,
                            "limit": 1000,
                        },
                    )
                    resp.raise_for_status()
                    rows = resp.json()
                    if not rows:
                        break
                    for row in rows:
                        ts = int(row[0] // 1000)
                        by_ts[ts] = Candle(
                            ts=ts,
                            open=float(row[1]),
                            high=float(row[2]),
                            low=float(row[3]),
                            close=float(row[4]),
                        )
                    cur_ms = int(rows[-1][0]) + 60_000
                    time.sleep(0.08)
                except Exception:
                    break

    candles = [by_ts[k] for k in sorted(by_ts)]
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {
                "days": days,
                "fetched_at": now,
                "candles": [[c.ts, c.open, c.high, c.low, c.close] for c in candles],
            }
        ),
        encoding="utf-8",
    )
    return candles


def _trailing_vol_per_sqrt_sec(
    closes: list[float], idx: int, lookback_bars: int
) -> float:
    start = max(1, idx - lookback_bars + 1)
    rets: list[float] = []
    for i in range(start, idx + 1):
        p0, p1 = closes[i - 1], closes[i]
        if p0 > 0 and p1 > 0:
            rets.append(math.log(p1 / p0))
    if len(rets) < 3:
        return DEFAULT_VOL_PER_SQRT_SEC
    mean_r = sum(rets) / len(rets)
    var = sum((r - mean_r) ** 2 for r in rets) / max(1, len(rets) - 1)
    per_min_std = math.sqrt(max(1e-12, var))
    return per_min_std / math.sqrt(60.0)


def build_window_samples(
    candles: list[Candle],
    lookbacks_min: tuple[int, ...] = (5, 15, 30, 60),
) -> tuple[list[EvalSample], dict[int, Candle]]:
    """Build zero-lookahead 1m/2m/3m/4m evaluation samples across 5m aligned windows."""
    if len(candles) < 70:
        return [], {}
    by_ts = {c.ts: c for c in candles}
    closes = [c.close for c in candles]
    ts_to_idx = {c.ts: i for i, c in enumerate(candles)}

    samples: list[EvalSample] = []
    # Find all 300s-aligned window starts with complete 5 bars
    window_starts = sorted({(c.ts // 300) * 300 for c in candles})
    for w_start in window_starts:
        bars = [by_ts.get(w_start + k * 60) for k in range(5)]
        if any(b is None for b in bars):
            continue
        b0, b1, b2, b3, b4 = bars  # type: ignore[misc]
        assert b0 is not None and b4 is not None
        idx0 = ts_to_idx[w_start]
        if idx0 < max(lookbacks_min):
            continue

        window_open = b0.open
        if window_open <= 0 or b4.close <= 0:
            continue
        y = 1 if b4.close >= window_open else 0

        for m in (1, 2, 3, 4):
            bar_m = bars[m - 1]
            assert bar_m is not None
            idx_m = ts_to_idx[bar_m.ts]
            elapsed = float(m * 60)
            remaining = float(300 - m * 60)
            spot = bar_m.close
            twap_60s = bar_m.close  # 1m bar close approximates 60s TWAP of that final minute
            delta_log = math.log(spot / window_open)
            mom_1m_log = math.log(bar_m.close / bar_m.open) if bar_m.open > 0 else 0.0
            vols = {
                lb: _trailing_vol_per_sqrt_sec(closes, idx_m, lb) for lb in lookbacks_min
            }
            v5 = vols.get(5, DEFAULT_VOL_PER_SQRT_SEC)
            v30 = max(1e-6, vols.get(30, DEFAULT_VOL_PER_SQRT_SEC))
            samples.append(
                EvalSample(
                    window_start_ts=w_start,
                    minute=m,
                    elapsed_sec=elapsed,
                    remaining_sec=remaining,
                    window_open=window_open,
                    spot=spot,
                    twap_60s=twap_60s,
                    delta_log=delta_log,
                    mom_1m_log=mom_1m_log,
                    vols=vols,
                    vol_ratio=v5 / v30,
                    y=y,
                )
            )
    return samples, by_ts


def _predict_gaussian(
    sample: EvalSample,
    lookback_min: int,
    vol_floor: float,
    z_scale: float = 1.0,
) -> tuple[float, float]:
    """Return (prob_up, z_raw) using current BotRunner TWAP ramp & vol floor."""
    vol = max(vol_floor, min(0.00250, sample.vols[lookback_min]))
    sigma_t = max(1e-6, vol * math.sqrt(sample.remaining_sec))
    z_raw = max(-6.0, min(6.0, sample.delta_log / sigma_t))
    p = min(0.99, max(0.01, norm_cdf(z_raw * z_scale)))
    return p, z_raw


def _fit_symmetric_logistic(
    xs: list[tuple[float, float, float]],
    ys: list[int],
    l2: float = 2.0,
    iters: int = 25,
) -> tuple[float, float, float]:
    """Fit symmetric (zero-intercept) logistic weights [w_z, w_mom, w_vreg] via Newton-Raphson."""
    w = [1.0, 0.0, 0.0]
    for _ in range(iters):
        g = [l2 * w[0], l2 * w[1], l2 * w[2]]
        h = [
            [l2, 0.0, 0.0],
            [0.0, l2, 0.0],
            [0.0, 0.0, l2],
        ]
        for (x0, x1, x2), y in zip(xs, ys):
            logit = w[0] * x0 + w[1] * x1 + w[2] * x2
            p = _sigmoid(logit)
            err = p - y
            wt = max(1e-6, p * (1.0 - p))
            feats = (x0, x1, x2)
            for j in range(3):
                g[j] += err * feats[j]
                for k in range(3):
                    h[j][k] += wt * feats[j] * feats[k]

        # Solve 3x3 linear system H * step = g via Gaussian elimination
        aug = [h[i][:] + [g[i]] for i in range(3)]
        for col in range(3):
            piv = max(range(col, 3), key=lambda r: abs(aug[r][col]))
            aug[col], aug[piv] = aug[piv], aug[col]
            if abs(aug[col][col]) < 1e-12:
                continue
            for r in range(col + 1, 3):
                factor = aug[r][col] / aug[col][col]
                for c in range(col, 4):
                    aug[r][c] -= factor * aug[col][c]
        step = [0.0, 0.0, 0.0]
        for i in range(2, -1, -1):
            if abs(aug[i][i]) < 1e-12:
                continue
            s = aug[i][3] - sum(aug[i][j] * step[j] for j in range(i + 1, 3))
            step[i] = s / aug[i][i]
        w = [w[i] - step[i] for i in range(3)]
        if sum(abs(s) for s in step) < 1e-6:
            break
    return (w[0], w[1], w[2])


def replay_local_polymarket_dbs(
    data_dir: Path,
    by_ts: dict[int, Candle],
    best_lb: int,
    best_floor: float,
    best_scale: float,
) -> dict[str, Any]:
    """Cross-check Coinbase 1m outcomes vs Gamma winners & replay directional fills."""
    db_files = sorted(
        p for p in glob.glob(str(data_dir / "v*.db")) if not p.endswith(".bak")
    )
    unique_winners: dict[str, tuple[int, str]] = {}
    fills_list: list[dict[str, Any]] = []

    for db in db_files:
        conn = sqlite3.connect(f"file:{Path(db).resolve().as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            for w in conn.execute(
                "SELECT slug, window_start_ts, winner FROM windows WHERE winner IS NOT NULL"
            ).fetchall():
                unique_winners[str(w["slug"])] = (int(w["window_start_ts"]), str(w["winner"]))

            for f in conn.execute(
                """
                SELECT f.strategy_name, f.window_slug, f.side, f.price, f.shares, f.fee,
                       f.timestamp, w.window_start_ts, w.winner, s.net_pnl
                FROM fills f
                JOIN windows w ON w.slug = f.window_slug
                JOIN settlements s ON s.window_slug = f.window_slug AND s.strategy_name = f.strategy_name
                WHERE f.strategy_name LIKE 'spot_fv%'
                """
            ).fetchall():
                fills_list.append(dict(f))
        finally:
            conn.close()

    # 1. Outcome agreement between Coinbase 1m candles and official Gamma winner
    overlap = 0
    agree = 0
    for _slug, (w_start, winner) in unique_winners.items():
        b0 = by_ts.get(w_start)
        b4 = by_ts.get(w_start + 240)
        if b0 is None or b4 is None:
            continue
        overlap += 1
        cb_win = "UP" if b4.close >= b0.open else "DOWN"
        if cb_win == winner:
            agree += 1

    # 2. Replay directional fills matched to candle features
    matched = 0
    mom_agree_wins = mom_agree_n = 0
    mom_agree_pnl = 0.0
    mom_disagree_wins = mom_disagree_n = 0
    mom_disagree_pnl = 0.0
    cal_confirm_wins = cal_confirm_n = 0
    cal_confirm_pnl = 0.0
    cal_reject_wins = cal_reject_n = 0
    cal_reject_pnl = 0.0

    closes_sorted = sorted(by_ts.items())
    ts_list = [k for k, _ in closes_sorted]
    close_list = [c.close for _, c in closes_sorted]
    ts_idx = {ts: i for i, ts in enumerate(ts_list)}

    for f in fills_list:
        w_start = int(f["window_start_ts"])
        bar_ts = (int(f["timestamp"]) // 60) * 60
        b0 = by_ts.get(w_start)
        bm = by_ts.get(bar_ts)
        if b0 is None or bm is None or bar_ts not in ts_idx:
            continue
        matched += 1
        side = str(f["side"])
        won = side == str(f["winner"])
        # Approximate single-fill PnL net of 1-tick uniform slippage stress
        shares = float(f["shares"])
        price = float(f["price"])
        fee = float(f["fee"])
        fill_net = (shares if won else 0.0) - shares * price - fee

        mom = (bm.close - bm.open) if bm.open > 0 else 0.0
        same_mom = (side == "UP" and mom >= 0) or (side == "DOWN" and mom <= 0)
        if same_mom:
            mom_agree_n += 1
            mom_agree_wins += int(won)
            mom_agree_pnl += fill_net
        else:
            mom_disagree_n += 1
            mom_disagree_wins += int(won)
            mom_disagree_pnl += fill_net

        # Check calibrated probability confirmation
        idx_m = ts_idx[bar_ts]
        vol = max(best_floor, _trailing_vol_per_sqrt_sec(close_list, idx_m, best_lb))
        rem = max(30.0, float(w_start + 300 - f["timestamp"]))
        sigma_t = max(1e-6, vol * math.sqrt(rem))
        z = math.log(bm.close / b0.open) / sigma_t if b0.open > 0 and bm.close > 0 else 0.0
        p_up = norm_cdf(max(-6.0, min(6.0, z)) * best_scale)
        p_side = p_up if side == "UP" else (1.0 - p_up)
        if p_side > price + 0.025:
            cal_confirm_n += 1
            cal_confirm_wins += int(won)
            cal_confirm_pnl += fill_net
        else:
            cal_reject_n += 1
            cal_reject_wins += int(won)
            cal_reject_pnl += fill_net

    return {
        "unique_polymarket_windows": len(unique_winners),
        "coinbase_overlap_windows": overlap,
        "coinbase_gamma_agreement_pct": round(100.0 * agree / overlap, 2) if overlap else None,
        "matched_spot_fv_fills": matched,
        "mom_agree": {
            "n": mom_agree_n,
            "wins": mom_agree_wins,
            "win_rate": round(100.0 * mom_agree_wins / mom_agree_n, 1) if mom_agree_n else 0.0,
            "net_pnl": round(mom_agree_pnl, 2),
        },
        "mom_disagree": {
            "n": mom_disagree_n,
            "wins": mom_disagree_wins,
            "win_rate": round(100.0 * mom_disagree_wins / mom_disagree_n, 1) if mom_disagree_n else 0.0,
            "net_pnl": round(mom_disagree_pnl, 2),
        },
        "calibrated_confirmed": {
            "n": cal_confirm_n,
            "wins": cal_confirm_wins,
            "win_rate": round(100.0 * cal_confirm_wins / cal_confirm_n, 1) if cal_confirm_n else 0.0,
            "net_pnl": round(cal_confirm_pnl, 2),
        },
        "calibrated_rejected": {
            "n": cal_reject_n,
            "wins": cal_reject_wins,
            "win_rate": round(100.0 * cal_reject_wins / cal_reject_n, 1) if cal_reject_n else 0.0,
            "net_pnl": round(cal_reject_pnl, 2),
        },
    }


def run_calibration(
    days: int = 14,
    data_dir: Path = Path("data"),
    refresh: bool = False,
) -> dict[str, Any]:
    """Run chronological walk-forward calibration on Coinbase 1m candles + local DB replay."""
    candles = fetch_coinbase_1m_candles(
        days=days,
        cache_path=data_dir / "btc_usd_1m_cache.json",
        refresh=refresh,
    )
    samples, by_ts = build_window_samples(candles)
    if len(samples) < 200:
        raise RuntimeError(f"Insufficient 5m samples built ({len(samples)})")

    windows_sorted = sorted({s.window_start_ts for s in samples})
    split_idx = int(len(windows_sorted) * 0.70)
    split_ts = windows_sorted[split_idx]
    train = [s for s in samples if s.window_start_ts < split_ts]
    test = [s for s in samples if s.window_start_ts >= split_ts]

    y_test = [s.y for s in test]
    y_train = [s.y for s in train]

    # Model 0: Current v0.7 baseline (5m vol, floor=0.00028, scale=1.0)
    m0_test_preds = [_predict_gaussian(s, 5, 0.00028, 1.0)[0] for s in test]

    # Model 1: Grid-calibrated (lookback, vol_floor, z_scale) on Train 70%
    best_train_ll = float("inf")
    best_params = (5, 0.00028, 1.0)
    for lb in (5, 15, 30, 60):
        for floor in (0.00018, 0.00022, 0.00026, 0.00028, 0.00032, 0.00036):
            for scale in (0.75, 0.85, 0.95, 1.0, 1.05, 1.15, 1.25):
                preds = [_predict_gaussian(s, lb, floor, scale)[0] for s in train]
                ll = log_loss(preds, y_train)
                if ll < best_train_ll:
                    best_train_ll = ll
                    best_params = (lb, floor, scale)

    best_lb, best_floor, best_scale = best_params
    m1_test_preds = [_predict_gaussian(s, best_lb, best_floor, best_scale)[0] for s in test]

    # Model 2: Symmetric L2 Logistic on Train 70% -> [z_best, mom_1m_z, z_best * (vol_ratio - 1)]
    def _features(sample: EvalSample) -> tuple[float, float, float]:
        _, z = _predict_gaussian(sample, best_lb, best_floor, 1.0)
        vol = max(best_floor, sample.vols[best_lb])
        mom_z = max(-4.0, min(4.0, sample.mom_1m_log / (vol * math.sqrt(60.0))))
        vreg = z * max(-1.0, min(1.5, sample.vol_ratio - 1.0))
        return (z, mom_z, vreg)

    train_x = [_features(s) for s in train]
    w_z, w_mom, w_vreg = _fit_symmetric_logistic(train_x, y_train, l2=5.0)

    def _pred_m2(sample: EvalSample) -> float:
        x0, x1, x2 = _features(sample)
        return _sigmoid(w_z * x0 + w_mom * x1 + w_vreg * x2)

    m2_test_preds = [_pred_m2(s) for s in test]

    replay = replay_local_polymarket_dbs(
        data_dir=data_dir,
        by_ts=by_ts,
        best_lb=best_lb,
        best_floor=best_floor,
        best_scale=best_scale,
    )

    report = {
        "days": days,
        "candles_count": len(candles),
        "total_windows": len(windows_sorted),
        "train_windows": split_idx,
        "oos_test_windows": len(windows_sorted) - split_idx,
        "oos_test_samples": len(test),
        "model_0_baseline": {
            "params": {"lookback_min": 5, "vol_floor": 0.00028, "z_scale": 1.0},
            "oos_brier": round(brier_score(m0_test_preds, y_test), 5),
            "oos_log_loss": round(log_loss(m0_test_preds, y_test), 5),
            "oos_ece": round(expected_calibration_error(m0_test_preds, y_test), 5),
            "reliability": reliability_buckets(m0_test_preds, y_test),
        },
        "model_1_calibrated": {
            "params": {"lookback_min": best_lb, "vol_floor": best_floor, "z_scale": best_scale},
            "oos_brier": round(brier_score(m1_test_preds, y_test), 5),
            "oos_log_loss": round(log_loss(m1_test_preds, y_test), 5),
            "oos_ece": round(expected_calibration_error(m1_test_preds, y_test), 5),
            "reliability": reliability_buckets(m1_test_preds, y_test),
        },
        "model_2_logistic": {
            "weights": {"w_z": round(w_z, 4), "w_mom_1m": round(w_mom, 4), "w_vol_regime": round(w_vreg, 4)},
            "oos_brier": round(brier_score(m2_test_preds, y_test), 5),
            "oos_log_loss": round(log_loss(m2_test_preds, y_test), 5),
            "oos_ece": round(expected_calibration_error(m2_test_preds, y_test), 5),
        },
        "local_polymarket_replay": replay,
    }
    (data_dir / "calibration_report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return report
