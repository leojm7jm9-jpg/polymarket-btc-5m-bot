"""Tests for BTC 5m ShockEventCollector, 7-shock taxonomy, horizons & settlement binding."""

from __future__ import annotations

from pathlib import Path

from poly_btc5m.models import BtcSnapshot, MarketWindow, OrderBook, PriceLevel, Side
from poly_btc5m.shocks import (
    ShockEventCollector,
    compute_shock_report,
    format_shock_markdown,
    load_shock_jsonl,
)


def _book(token_id: str, bid: float, ask: float, sz: float = 100.0) -> OrderBook:
    bk = OrderBook(token_id=token_id, bids=[PriceLevel(bid, sz)], asks=[PriceLevel(ask, sz)])
    bk.normalize()
    return bk


def _snap(
    ts: float,
    spot: float,
    w_open: float = 95000.0,
    twap: float = 95000.0,
    bn_v10: float = 0.0,
    m60: float = 0.0,
    vol5m: float = 0.0002,
    vol60m: float = 0.0002,
) -> BtcSnapshot:
    return BtcSnapshot(
        spot=spot,
        twap_60s=twap,
        window_open=w_open,
        realized_vol_per_sqrt_sec=vol60m,
        source="test",
        timestamp=ts,
        binance_velocity_10s_pct=bn_v10,
        momentum_60s_pct=m60,
        vol_5m_per_sqrt_sec=vol5m,
    )


def test_btc_shock_collector_detects_tracks_horizons_and_resolves(tmp_path: Path) -> None:
    out = tmp_path / "shock_events.jsonl"
    col = ShockEventCollector(out, cooldown_sec=20.0, persist=True)
    t0 = 1700001000.0
    win = MarketWindow(
        slug="btc-updown-5m-test",
        title="BTC 5m",
        condition_id="c",
        up_token_id="u",
        down_token_id="d",
        window_start_ts=int(t0),
        window_end_ts=int(t0 + 300),
    )

    s1 = col.on_tick(
        t0 + 30.0,
        win,
        _snap(t0 + 30.0, 95150.0, bn_v10=0.0012, vol5m=0.00048),
        _book("u", 0.55, 0.63, sz=5.0),
        _book("d", 0.37, 0.45, sz=5.0),
        exchange_spread_bps=18.0,
    )
    types = {x["type"] for x in s1}
    assert {"FLASH_PUMP", "VOL_STORM_SPIKE", "BOOK_LIQUIDITY_SHOCK", "VENUE_DIVERGENCE"} <= types

    # Cooldown deduplication + 5s horizon update
    s2 = col.on_tick(
        t0 + 35.0,
        win,
        _snap(t0 + 35.0, 95220.0, bn_v10=0.0013, vol5m=0.00048),
        _book("u", 0.60, 0.68, sz=5.0),
        _book("d", 0.32, 0.40, sz=5.0),
        exchange_spread_bps=18.0,
    )
    assert s2 == []

    # Whipsaw + TWAP divergence
    s3 = col.on_tick(
        t0 + 220.0,
        win,
        _snap(t0 + 220.0, 94900.0, twap=95050.0, bn_v10=-0.0012),
        _book("u", 0.35, 0.37),
        _book("d", 0.63, 0.65),
    )
    types3 = {x["type"] for x in s3}
    assert "FLASH_DUMP" in types3
    assert "WHIPSAW_REVERSAL" in types3
    assert "TWAP_SPOT_DIVERGENCE" in types3

    flushed = col.on_window_resolved(win.slug, Side.UP, strategy_pnls={"spot_fv": 3.50})
    assert flushed == len(s1) + len(s3)
    col.close()

    rows = load_shock_jsonl(out)
    assert len(rows) == flushed
    rep = compute_shock_report(rows)
    assert rep["total_events"] == flushed
    md = format_shock_markdown(rep)
    assert "FLASH_PUMP" in md
    assert "spot_fv" in md
