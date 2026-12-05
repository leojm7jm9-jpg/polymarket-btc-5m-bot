from poly_btc5m.config import BotConfig
from poly_btc5m.models import MarketWindow, OrderIntent, OrderType, Side, StrategyState
from poly_btc5m.risk import RiskManager


def test_risk_caps_and_kill_switch():
    cfg = BotConfig(bankroll_usd=200.0, max_per_window_usd=10.0, daily_loss_limit_usd=25.0)
    risk = RiskManager(cfg)
    win = MarketWindow(
        slug="btc-updown-5m-1700000000",
        title="Test",
        condition_id="c1",
        up_token_id="u1",
        down_token_id="d1",
        window_start_ts=1700000000,
        window_end_ts=1700000300,
    )
    state = StrategyState(name="spot_fv", initial_bankroll=200.0, cash_balance=200.0)

    # Below 5 shares rejected
    too_small = OrderIntent("spot_fv", Side.UP, OrderType.MAKER_LIMIT, price=0.50, shares=3.0)
    assert not risk.validate_order(too_small, state, win, [], now=1700000100.0).approved

    # Over $10 window cap rejected
    too_big = OrderIntent("spot_fv", Side.UP, OrderType.MAKER_LIMIT, price=0.50, shares=25.0)
    assert not risk.validate_order(too_big, state, win, [], now=1700000100.0).approved

    # Kill-switch halts strategy once daily loss <= -25
    risk.refresh_utc_day(state, 1700000100.0)
    state.daily_realized_pnl = -25.0
    valid = OrderIntent("spot_fv", Side.UP, OrderType.MAKER_LIMIT, price=0.50, shares=10.0)
    res = risk.validate_order(valid, state, win, [], now=1700000100.0)
    assert not res.approved
    assert state.halted
