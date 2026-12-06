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


def test_compounding_risk_caps_equity_invariance_and_scaled_kill_switch():
    from poly_btc5m.models import Fill

    cfg = BotConfig(bankroll_usd=200.0, max_per_window_usd=10.0, daily_loss_limit_usd=25.0)
    risk = RiskManager(cfg)
    st_fixed = StrategyState(name="spot_fv", initial_bankroll=200.0, cash_balance=400.0)
    st_bal = StrategyState(name="spot_fv_balanced_compound", initial_bankroll=200.0, cash_balance=100.0)
    st_act = StrategyState(name="spot_fv_active_compound", initial_bankroll=200.0, cash_balance=80.0)

    assert risk.effective_max_per_window_usd("spot_fv", st_fixed) == 10.0

    # spot_fv_balanced_compound: 4% clamped [$5, $20]
    assert risk.effective_max_per_window_usd("spot_fv_balanced_compound", st_bal) == 5.0
    st_bal.cash_balance = 200.0
    assert risk.effective_max_per_window_usd("spot_fv_balanced_compound", st_bal) == 8.0
    st_bal.cash_balance = 300.0
    assert risk.effective_max_per_window_usd("spot_fv_balanced_compound", st_bal) == 12.0
    st_bal.cash_balance = 600.0
    assert risk.effective_max_per_window_usd("spot_fv_balanced_compound", st_bal) == 20.0

    # spot_fv_active_compound: 5% clamped [$5, $25]
    assert risk.effective_max_per_window_usd("spot_fv_active_compound", st_act) == 5.0
    st_act.cash_balance = 200.0
    assert risk.effective_max_per_window_usd("spot_fv_active_compound", st_act) == 10.0
    st_act.cash_balance = 300.0
    assert risk.effective_max_per_window_usd("spot_fv_active_compound", st_act) == 15.0
    st_act.cash_balance = 600.0
    assert risk.effective_max_per_window_usd("spot_fv_active_compound", st_act) == 25.0

    # Scaled daily loss limit: at $300 -> 1.5x -> $37.50
    now = 1700000100.0
    st_act.cash_balance = 300.0
    st_act.daily_realized_pnl = -26.0
    assert not risk.check_kill_switch(st_act, now)
    st_act.daily_realized_pnl = -37.50
    assert risk.check_kill_switch(st_act, now)

    # current_equity invariance across mid-window buy and sell
    st_eq = StrategyState(name="spot_fv_active_compound", initial_bankroll=200.0, cash_balance=300.0)
    buy_fill = Fill(
        fill_id="f1",
        order_id="o1",
        strategy_name="spot_fv_active_compound",
        window_slug="btc-updown-5m-1",
        side=Side.UP,
        order_type=OrderType.TAKER_IOC,
        price=0.50,
        shares=20.0,
        fee=0.25,
        is_maker=False,
        timestamp=now,
        action="BUY",
    )
    st_eq.cash_balance -= buy_fill.total_cash_out
    st_eq.position_for("btc-updown-5m-1").apply_fill(buy_fill)
    assert abs(st_eq.current_equity - 300.0) < 1e-6

    sell_fill = Fill(
        fill_id="f2",
        order_id="o2",
        strategy_name="spot_fv_active_compound",
        window_slug="btc-updown-5m-1",
        side=Side.UP,
        order_type=OrderType.TAKER_IOC,
        price=0.80,
        shares=20.0,
        fee=0.16,
        is_maker=False,
        timestamp=now + 10.0,
        action="SELL",
    )
    st_eq.cash_balance += sell_fill.notional - sell_fill.fee
    st_eq.position_for("btc-updown-5m-1").apply_fill(sell_fill)
    assert abs(st_eq.current_equity - 300.0) < 1e-6
