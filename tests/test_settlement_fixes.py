import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

from poly_btc5m.config import BotConfig
from poly_btc5m.models import BtcSnapshot, Fill, MarketWindow, OrderType, Side, WindowPosition
from poly_btc5m.runner import BotRunner
from poly_btc5m.storage import TradeStore


def _runner(tmp_path, name="s.db") -> BotRunner:
    cfg = BotConfig(mode="paper", bankroll_usd=200.0, strategies=["spot_fv"], db_path=str(tmp_path / name))
    r = BotRunner(cfg)
    r.resolution_poll_sec = 0.01
    r.resolution_max_wait_sec = 0.2
    return r


def _window(start: int) -> MarketWindow:
    return MarketWindow(
        slug=f"btc-updown-5m-{start}",
        title="W",
        condition_id="c",
        up_token_id="u",
        down_token_id="d",
        window_start_ts=start,
        window_end_ts=start + 300,
    )


def _snap(twap: float, open_px: float) -> BtcSnapshot:
    return BtcSnapshot(spot=twap, twap_60s=twap, window_open=open_px, realized_vol_per_sqrt_sec=0.0003, source="t")


async def test_fallback_uses_close_snapshot_not_post_close_price(tmp_path):
    r = _runner(tmp_path)
    try:
        win = _window(1700000000)
        r.store.record_window(win, 100.0)
        r.states["spot_fv"].positions[win.slug] = WindowPosition(down_shares=10.0, down_cost=5.0)
        r.gamma.fetch_resolution = AsyncMock(return_value=None)
        # Price drifted back above the open AFTER close; the close-time TWAP was below the open.
        r.btc_feed.snapshot = MagicMock(return_value=_snap(101.0, 100.0))
        await r._settle_when_ready(win, close_snapshot=_snap(99.0, 100.0))
        board = r.store.get_leaderboard()
        assert r.store.list_resolved_windows() == [(win.slug, "DOWN")]
        assert board[0].wins == 1
    finally:
        await r.close()


async def test_official_result_beats_fallback_even_if_slow(tmp_path):
    r = _runner(tmp_path)
    try:
        win = _window(1700000000)
        r.store.record_window(win, 100.0)
        r.states["spot_fv"].positions[win.slug] = WindowPosition(up_shares=10.0, up_cost=5.0)
        r.gamma.fetch_resolution = AsyncMock(side_effect=[None, None, None, Side.UP])
        await r._settle_when_ready(win, close_snapshot=_snap(99.0, 100.0))  # fallback would say DOWN
        assert r.store.list_resolved_windows() == [(win.slug, "UP")]
    finally:
        await r.close()


async def test_settlement_scheduled_once_per_window(tmp_path):
    r = _runner(tmp_path)
    r.gamma.fetch_resolution = AsyncMock(return_value=None)
    try:
        win = _window(1700000000)
        r._schedule_settlement(win)
        r._schedule_settlement(win)
        assert len(r._settlement_tasks) == 1
    finally:
        await r.close()


async def test_resume_reattaches_position_of_window_in_progress(tmp_path):
    r = _runner(tmp_path)
    try:
        start = (int(time.time()) // 300) * 300  # current, unfinished window
        win = _window(start)
        r.store.record_window(win, 95000.0)
        r.store.record_fill(
            Fill(
                fill_id="f1",
                order_id="o1",
                strategy_name="spot_fv",
                window_slug=win.slug,
                side=Side.UP,
                order_type=OrderType.TAKER_IOC,
                price=0.40,
                shares=10.0,
                fee=0.12,
                is_maker=False,
                timestamp=start + 30.0,
            )
        )
        r.gamma.fetch_resolution = AsyncMock(return_value=None)
        await r._resume_from_store()
        st = r.states["spot_fv"]
        pos = st.positions[win.slug]
        assert abs(pos.up_shares - 10.0) < 1e-9
        assert abs(st.cash_balance - (200.0 - 4.0 - 0.12)) < 1e-9
        assert abs(st.total_fees - 0.12) < 1e-9
        r.gamma.fetch_resolution.assert_not_called()  # window not over yet

        # When this re-attached window later settles, net_pnl must match cash_balance - initial_bankroll
        r.engine.settle_window(win, Side.UP, now=start + 310.0)
        assert abs(st.net_pnl - (st.cash_balance - st.initial_bankroll)) < 1e-6
        assert abs(st.net_pnl - (10.0 - 4.0 - 0.12)) < 1e-6
    finally:
        await r.close()


def test_correct_window_winner_recomputes_settlements(tmp_path):
    store = TradeStore(str(tmp_path / "c.db"))
    win = _window(1700000000)
    store.record_window(win, 95000.0)
    store.mark_window_resolved(win.slug, Side.UP, 1700000310.0)
    store.record_settlement(
        strategy_name="spot_fv",
        window_slug=win.slug,
        winner=Side.UP,
        up_shares=0.0,
        down_shares=20.0,
        gross_cost=9.0,
        fees=0.25,
        payout=0.0,
        net_pnl=-9.25,
        settled_at=1700000310.0,
    )
    assert store.correct_window_winner(win.slug, Side.DOWN) == 1
    row = store.get_leaderboard()[0]
    assert abs(row.net_pnl - (20.0 - 9.0 - 0.25)) < 1e-9
    assert store.list_resolved_windows() == [(win.slug, "DOWN")]
    store.close()
