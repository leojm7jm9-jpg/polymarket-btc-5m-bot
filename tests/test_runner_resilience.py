from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx

from poly_btc5m.config import BotConfig
from poly_btc5m.models import Fill, MarketWindow, OrderType, Side
from poly_btc5m.runner import BotRunner


async def test_resume_from_store_settles_interrupted_window_and_hydrates_state(tmp_path):
    db_path = str(tmp_path / "resume_test.db")
    cfg = BotConfig(
        mode="paper",
        bankroll_usd=200.0,
        strategies=["spot_fv", "gabagool_hedge"],
        db_path=db_path,
    )
    runner = BotRunner(cfg)

    w_done = MarketWindow(
        slug="btc-updown-5m-1700000000",
        title="W1",
        condition_id="c1",
        up_token_id="u1",
        down_token_id="d1",
        window_start_ts=1700000000,
        window_end_ts=1700000300,
    )
    w_interrupted = MarketWindow(
        slug="btc-updown-5m-1700000300",
        title="W2",
        condition_id="c2",
        up_token_id="u2",
        down_token_id="d2",
        window_start_ts=1700000300,
        window_end_ts=1700000600,
    )
    runner.store.record_window(w_done, 95000.0)
    runner.store.mark_window_resolved(w_done.slug, Side.UP, 1700000305.0)
    runner.store.record_settlement(
        strategy_name="spot_fv",
        window_slug=w_done.slug,
        winner=Side.UP,
        up_shares=10.0,
        down_shares=0.0,
        gross_cost=4.0,
        fees=0.10,
        payout=10.0,
        net_pnl=5.90,
        settled_at=1700000305.0,
    )

    runner.store.record_window(w_interrupted, 95100.0)
    runner.store.record_fill(
        Fill(
            fill_id="f_int",
            order_id="o_int",
            strategy_name="spot_fv",
            window_slug=w_interrupted.slug,
            side=Side.DOWN,
            order_type=OrderType.TAKER_IOC,
            price=0.50,
            shares=10.0,
            fee=0.125,
            is_maker=False,
            timestamp=1700000400.0,
        )
    )

    runner.gamma.fetch_resolution = AsyncMock(return_value=Side.DOWN)
    try:
        await runner._resume_from_store()
        st = runner.states["spot_fv"]
        # W1 net +5.90; W2 payout 10 - cost 5.0 - fee 0.125 = +4.875 => total net +10.775
        assert st.rounds_traded == 2
        assert st.rounds_won == 2
        assert abs(st.cash_balance - 210.775) < 1e-6
        assert abs(st.net_pnl - 10.775) < 1e-6
        assert st.daily_utc_day == datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
    finally:
        await runner.close()


async def test_runner_survives_network_errors_without_crashing(tmp_path):
    cfg = BotConfig(
        mode="paper",
        bankroll_usd=200.0,
        strategies=["spot_fv"],
        db_path=str(tmp_path / "net_err.db"),
        loop_interval_sec=0.2,
    )
    runner = BotRunner(cfg)
    runner.btc_feed.start = AsyncMock()
    runner.btc_feed.close = AsyncMock()
    runner.clob_feed.close = AsyncMock()
    runner.gamma.close = AsyncMock()
    runner.gamma.fetch_current_window = AsyncMock(side_effect=httpx.ConnectError("wifi dropped"))

    await runner.run(use_tui=False, duration_seconds=0.5)
    assert any("[NET]" in ev for ev in runner.engine.recent_events)
