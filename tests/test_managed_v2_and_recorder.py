"""Tests for v0.9.8 BTC MarketSnapshotRecorder, zero-lookahead indicators & spot_fv_managed_v2."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from poly_btc5m.indicators import classify_stretch, compute_rsi_and_bb_pct_b
from poly_btc5m.models import (
    BtcSnapshot,
    FeeSchedule,
    MarketWindow,
    OrderBook,
    PriceLevel,
    Side,
    WindowPosition,
)
from poly_btc5m.recorder import MarketSnapshotRecorder
from poly_btc5m.strategies.base import StrategyContext, estimate_up_probability
from poly_btc5m.strategies.spot_fv_managed_v2 import SpotFairValueManagedV2Strategy


def _book(token_id: str, bid: float, ask: float, sz: float = 100.0) -> OrderBook:
    bk = OrderBook(
        token_id=token_id,
        bids=[PriceLevel(bid, sz)],
        asks=[PriceLevel(ask, sz)],
    )
    bk.normalize()
    return bk


def _window(now: float, remaining_sec: float) -> MarketWindow:
    end_ts = int(now + remaining_sec)
    start_ts = end_ts - 300
    return MarketWindow(
        slug="btc-updown-5m-test",
        title="BTC 5m Test",
        condition_id="cond",
        up_token_id="up_tok",
        down_token_id="dn_tok",
        window_start_ts=start_ts,
        window_end_ts=end_ts,
        fee_schedule=FeeSchedule(rate=0.05, exponent=1.0),
    )


def test_btc_indicators_zero_lookahead() -> None:
    now = 1700001030.0
    cur_min = (int(now) // 60) * 60
    closes = {cur_min - (20 - i) * 60: 95000.0 + i * 25.0 for i in range(20)}

    rsi_clean, bb_clean = compute_rsi_and_bb_pct_b(closes, now, 95520.0)
    assert rsi_clean is not None and rsi_clean > 70.0
    assert bb_clean is not None and bb_clean > 0.7

    closes_fut = dict(closes)
    closes_fut[cur_min] = 90000.0
    closes_fut[cur_min + 60] = 99000.0
    assert compute_rsi_and_bb_pct_b(closes_fut, now, 95520.0) == (rsi_clean, bb_clean)
    assert classify_stretch(Side.UP, 80.0, 0.96) == "soft"
    assert classify_stretch(Side.UP, 90.0, 1.07) == "hard"


def test_btc_market_snapshot_recorder_writes_jsonl(tmp_path: Path) -> None:
    out = tmp_path / "btc_ticks.jsonl"
    rec = MarketSnapshotRecorder(str(out), min_interval_sec=0.5)
    now = 1700001120.0
    win = _window(now, remaining_sec=180.0)
    snap = BtcSnapshot(
        spot=95100.0,
        twap_60s=95080.0,
        window_open=95000.0,
        realized_vol_per_sqrt_sec=0.0002,
        source="test",
        timestamp=now,
        rsi_14=62.5,
        bb_pct_b=0.72,
    )
    up_bk = _book("up_tok", 0.54, 0.55)
    dn_bk = _book("dn_tok", 0.44, 0.45)

    assert rec.record_tick(now, win, snap, up_bk, dn_bk) is True
    assert rec.record_tick(now + 0.1, win, snap, up_bk, dn_bk) is False  # rate-limited
    assert rec.record_tick(now + 0.6, win, snap, up_bk, dn_bk) is True
    rec.close()

    lines = out.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    row = json.loads(lines[0])
    assert row["w"]["slug"] == "btc-updown-5m-test"
    assert row["s"]["rsi_14"] == 62.5
    assert row["s"]["bb_pct_b"] == 0.72
    assert len(row["up"]["asks"]) == 1


def test_spot_fv_managed_v2_time_decay_tp_and_stretch() -> None:
    now = 1700001120.0
    pos = WindowPosition(up_shares=15.0, up_cost=8.25)  # avg = 0.55

    def _ctx(w: MarketWindow, snap: BtcSnapshot, u: OrderBook, d: OrderBook, p: WindowPosition) -> StrategyContext:
        return StrategyContext(
            now=now,
            window=w,
            btc=snap,
            up_book=u,
            down_book=d,
            position=p,
            resting_orders=[],
            available_cash=200.0,
            max_per_window_usd=10.0,
            min_order_shares=5.0,
        )

    # Mid-window (rem=180s): BTC sell fee at 0.81 is 0.05*0.81*0.19 = 0.0077 -> net_bid ~0.802 >= 0.55+0.16
    s = SpotFairValueManagedV2Strategy()
    win_180 = _window(now, remaining_sec=180.0)
    snap_mid = BtcSnapshot(
        spot=95060.0,
        twap_60s=95050.0,
        window_open=95000.0,
        realized_vol_per_sqrt_sec=0.0002,
        source="test",
        timestamp=now,
    )
    d1 = s.evaluate(_ctx(win_180, snap_mid, _book("up_tok", 0.81, 0.82), _book("dn_tok", 0.18, 0.19), pos))
    assert len(d1.orders_to_place) == 1
    assert d1.orders_to_place[0].action == "SELL"
    assert "v2_tp_mid" in d1.orders_to_place[0].reason

    # Late-window (rem=40s): strong fair_p > 0.95 -> HOLD at bid=0.89 to $1.00 zero-fee settlement
    win_40 = _window(now, remaining_sec=40.0)
    snap_late = BtcSnapshot(
        spot=95250.0,
        twap_60s=95220.0,
        window_open=95000.0,
        realized_vol_per_sqrt_sec=0.00018,
        source="test",
        timestamp=now,
    )
    assert estimate_up_probability(snap_late, win_40, now) > 0.95
    d_hold = s.evaluate(_ctx(win_40, snap_late, _book("up_tok", 0.89, 0.90), _book("dn_tok", 0.10, 0.11), pos))
    assert not d_hold.orders_to_place

    # Ultra-stretch entry block
    snap_ultra = BtcSnapshot(
        spot=95070.0,
        twap_60s=95050.0,
        window_open=95000.0,
        realized_vol_per_sqrt_sec=0.0002,
        source="test",
        timestamp=now,
        momentum_60s_pct=0.0005,
        vol_5m_per_sqrt_sec=0.0002,
        rsi_14=90.0,
        bb_pct_b=1.08,
    )
    d_blk = s.evaluate(_ctx(win_180, snap_ultra, _book("up_tok", 0.54, 0.55), _book("dn_tok", 0.44, 0.45), WindowPosition()))
    assert not d_blk.orders_to_place
