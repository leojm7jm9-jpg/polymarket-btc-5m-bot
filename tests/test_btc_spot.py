import asyncio

from poly_btc5m.feeds.btc_spot import BASIS_EMA_ALPHA, COINBASE_STALE_SEC, BtcSpotFeed


def test_basis_ema_and_stale_fallback():
    feed = BtcSpotFeed()
    try:
        t0 = 1700000000.0
        # Coinbase primary tick + Binance tick within fresh window updates basis EMA
        feed._on_coinbase_tick(55800.0, t0)
        feed._on_binance_tick(55900.0, t0 + 0.5)
        assert abs(feed._basis_offset - 100.0) < 1e-9

        # New Coinbase tick updates EMA once against latest Binance price (diff=80 -> 99.0)
        feed._on_coinbase_tick(55820.0, t0 + 1.0)
        expected_ema = (1.0 - BASIS_EMA_ALPHA) * 100.0 + BASIS_EMA_ALPHA * 80.0
        assert abs(feed._basis_offset - expected_ema) < 1e-9

        # While Coinbase is fresh, Binance tick does NOT overwrite spot price
        snap_fresh = feed.snapshot(1700000000)
        assert snap_fresh is not None
        assert snap_fresh.spot == 55820.0
        assert snap_fresh.source == "coinbase-ws"

        # Once Coinbase becomes stale (> COINBASE_STALE_SEC), Binance fallback adjusts by basis_offset
        stale_ts = t0 + 1.0 + COINBASE_STALE_SEC + 2.0
        feed._on_binance_tick(55950.0, stale_ts, source="binance-ws-adj")
        snap_fb = feed.snapshot(1700000000)
        assert snap_fb is not None
        assert snap_fb.source == "binance-ws-adj"
        assert abs(snap_fb.spot - (55950.0 - expected_ema)) < 1e-9
        assert abs(snap_fb.basis_offset - expected_ema) < 1e-9
    finally:
        asyncio.run(feed.close())


def test_binance_10s_velocity():
    feed = BtcSpotFeed()
    try:
        t0 = 1700000000.0
        feed._on_coinbase_tick(55000.0, t0)
        feed._on_binance_tick(55000.0, t0)
        feed._on_binance_tick(55055.0, t0 + 5.0)
        vel = feed._compute_binance_velocity(now=t0 + 5.5, lookback_sec=10.0)
        assert abs(vel - 0.001) < 1e-6
    finally:
        asyncio.run(feed.close())


def test_in_window_twap_excludes_previous_window_ticks():
    feed = BtcSpotFeed()
    try:
        win_start = 1700000100
        # Tick from previous window (20s before win_start) at wildly different price
        feed._on_coinbase_tick(50000.0, win_start - 20.0)
        # Ticks inside current window at 55000
        feed._on_coinbase_tick(55000.0, win_start + 5.0)
        feed._on_coinbase_tick(55020.0, win_start + 10.0)
        twap = feed._compute_twap(now=win_start + 15.0, horizon_sec=60.0, min_ts=float(win_start))
        assert abs(twap - 55010.0) < 1e-6
    finally:
        asyncio.run(feed.close())


def test_three_exchange_usd_median_ignores_single_outlier():
    feed = BtcSpotFeed()
    try:
        t0 = 1700000000.0
        feed._on_usd_tick("coinbase", 51750.0, t0, source_label="coinbase-ws")
        feed._on_usd_tick("kraken", 51760.0, t0 + 0.1, source_label="kraken-ws")
        # Bitstamp prints a crazy outlier spike at 52500 -> median of [51750, 51760, 52500] = 51760
        feed._on_usd_tick("bitstamp", 52500.0, t0 + 0.2, source_label="bitstamp-ws")
        snap = feed.snapshot(1700000000)
        assert snap is not None
        assert snap.source == "usd-median(3)"
        assert abs(snap.spot - 51760.0) < 1e-9
    finally:
        asyncio.run(feed.close())


def test_60m_vol_floor_and_momentum_60s():
    feed = BtcSpotFeed()
    try:
        t0 = 1700000100 - (1700000100 % 300)
        # Feed 25 flat 1-minute closes -> realized vol clamps to MIN_VOL_PER_SQRT_SEC (0.00026)
        for i in range(25):
            feed._minute_closes[t0 + i * 60] = 52000.0 + (i % 2) * 0.5
        vol = feed._compute_realized_vol()
        assert abs(vol - 0.00026) < 1e-9

        # Sudden 5m second-level volatility spike overrides calm 60m vol via max(vol_5m, vol_60m)
        for j in range(20):
            feed._second_samples.append((t0 + j, 52000.0 + (80.0 if j % 2 else -80.0)))
        vol_spike = feed._compute_realized_vol()
        assert vol_spike > 0.001

        # Live ticks in [w_start - 60, w_start] anchor window_open to 60s TWAP instead of spot
        w_next = t0 + 300
        for s in range(12):
            feed._record_tick(51900.0, float(w_next - 55 + s * 4))
        feed._record_tick(52050.0, float(w_next + 1))
        assert abs(feed._window_opens[w_next] - 51900.0) < 1e-6

        # Feed live ticks rising +0.10% over 30s -> _compute_momentum_60s positive
        feed._ticks.clear()
        feed._record_tick(52000.0, float(w_next + 10))
        feed._record_tick(52052.0, float(w_next + 40))
        mom = feed._compute_momentum_60s(float(w_next + 40))
        assert abs(mom - 0.001) < 1e-6
    finally:
        asyncio.run(feed.close())
