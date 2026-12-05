from poly_btc5m.config import BotConfig
from poly_btc5m.fees import calculate_fee
from poly_btc5m.models import (
    FeeSchedule,
    MarketWindow,
    OrderBook,
    OrderIntent,
    OrderType,
    PriceLevel,
    Side,
    StrategyState,
)
from poly_btc5m.risk import RiskManager
from poly_btc5m.sim.paper_engine import PaperExecutionEngine
from poly_btc5m.storage import TradeStore


def _make_window() -> MarketWindow:
    return MarketWindow(
        slug="btc-updown-5m-1700000000",
        title="BTC 5m Test",
        condition_id="cond1",
        up_token_id="up1",
        down_token_id="down1",
        window_start_ts=1700000000,
        window_end_ts=1700000300,
        order_min_size=5.0,
        tick_size=0.01,
        fee_schedule=FeeSchedule(rate=0.05, exponent=1.0, taker_only=True),
    )


def test_paper_taker_depth_and_settlement():
    cfg = BotConfig(bankroll_usd=200.0, max_per_window_usd=10.0, daily_loss_limit_usd=25.0)
    store = TradeStore(":memory:")
    risk = RiskManager(cfg)
    state = StrategyState(name="spot_fv", initial_bankroll=200.0, cash_balance=200.0)
    engine = PaperExecutionEngine({"spot_fv": state}, risk, store)
    win = _make_window()

    up_book = OrderBook(
        token_id="up1",
        bids=[PriceLevel(0.49, 20)],
        asks=[PriceLevel(0.50, 5), PriceLevel(0.52, 10)],
    )
    down_book = OrderBook(token_id="down1", bids=[PriceLevel(0.48, 20)], asks=[PriceLevel(0.50, 20)])

    intent = OrderIntent(
        strategy_name="spot_fv",
        side=Side.UP,
        order_type=OrderType.TAKER_IOC,
        price=0.52,
        shares=10.0,
    )
    fill = engine.submit_order(intent, win, up_book, down_book, now=1700000100.0)
    assert fill is not None
    # 5 @ 0.50 + 5 @ 0.52 = VWAP 0.51
    assert abs(fill.price - 0.51) < 1e-9
    assert not fill.is_maker
    assert fill.fee > 0

    engine.settle_window(win, Side.UP, now=1700000305.0)
    assert state.rounds_traded == 1
    assert state.rounds_won == 1
    # Payout 10.0 - 5.10 cost - fee
    assert abs(state.cash_balance - (200.0 + 10.0 - 5.10 - fill.fee)) < 1e-6
    store.close()


def test_paper_maker_requires_trade_through_or_ask_cross():
    cfg = BotConfig(bankroll_usd=200.0, max_per_window_usd=10.0, daily_loss_limit_usd=25.0)
    store = TradeStore(":memory:")
    risk = RiskManager(cfg)
    state = StrategyState(name="maker_quote", initial_bankroll=200.0, cash_balance=200.0)
    engine = PaperExecutionEngine({"maker_quote": state}, risk, store)
    win = _make_window()

    up_book = OrderBook(token_id="up1", bids=[PriceLevel(0.46, 20)], asks=[PriceLevel(0.50, 20)])
    down_book = OrderBook(token_id="down1", bids=[PriceLevel(0.46, 20)], asks=[PriceLevel(0.52, 20)])

    # Crossing ask should be rejected for MAKER_LIMIT
    crossing = OrderIntent("maker_quote", Side.UP, OrderType.MAKER_LIMIT, price=0.50, shares=5.0)
    assert engine.submit_order(crossing, win, up_book, down_book, now=1700000100.0) is None

    # Passive bid at 0.48 rests open
    passive = OrderIntent("maker_quote", Side.UP, OrderType.MAKER_LIMIT, price=0.48, shares=5.0)
    resting = engine.submit_order(passive, win, up_book, down_book, now=1700000100.0)
    assert resting is not None

    # Trade above limit price does NOT fill
    fills = engine.process_maker_fills(win, up_book, down_book, [(0.49, "SELL", 1700000105.0)], [], now=1700000105.0)
    assert fills == []

    # BUY trade printing AT limit price does NOT fill a resting BUY bid (taker lifted an ask)
    fills = engine.process_maker_fills(win, up_book, down_book, [(0.48, "BUY", 1700000105.5)], [], now=1700000105.5)
    assert fills == []

    # SELL trade hitting 0.48 fills with 0 fee
    fills = engine.process_maker_fills(win, up_book, down_book, [(0.48, "SELL", 1700000106.0)], [], now=1700000106.0)
    assert len(fills) == 1
    assert fills[0].fee == 0.0
    assert fills[0].is_maker

    # Strict trade-through (< limit) fills even on a BUY print
    resting2 = engine.submit_order(passive, win, up_book, down_book, now=1700000110.0)
    assert resting2 is not None
    fills2 = engine.process_maker_fills(win, up_book, down_book, [(0.47, "BUY", 1700000111.0)], [], now=1700000111.0)
    assert len(fills2) == 1
    assert fills2[0].fee == 0.0
    store.close()


def test_paper_taker_1tick_slippage_and_limit_rejection():
    cfg = BotConfig(bankroll_usd=200.0, max_per_window_usd=10.0, daily_loss_limit_usd=25.0)
    store = TradeStore(":memory:")
    risk = RiskManager(cfg)
    state = StrategyState(name="spot_fv", initial_bankroll=200.0, cash_balance=200.0)
    engine = PaperExecutionEngine(
        {"spot_fv": state},
        risk,
        store,
        taker_slippage_ticks=1,
        sim_latency_ms=250.0,
    )
    win = _make_window()
    up_book = OrderBook(
        token_id="up1",
        bids=[PriceLevel(0.49, 20)],
        asks=[PriceLevel(0.50, 20)],
    )
    down_book = OrderBook(
        token_id="down1",
        bids=[PriceLevel(0.48, 20)],
        asks=[PriceLevel(0.50, 20)],
    )

    # Case 1: intent price 0.51 accommodates 0.50 + 1 tick = 0.51
    intent_ok = OrderIntent(
        strategy_name="spot_fv",
        side=Side.UP,
        order_type=OrderType.TAKER_IOC,
        price=0.51,
        shares=10.0,
        reason="fv_edge=0.050",
    )
    fill = engine.submit_order(intent_ok, win, up_book, down_book, now=1700000100.0)
    assert fill is not None
    assert abs(fill.price - 0.51) < 1e-9
    expected_fee = calculate_fee(10.0, 0.51, is_maker=False, schedule=win.fee_schedule)
    assert abs(fill.fee - expected_fee) < 1e-9
    assert "|sim=250ms+1t" in fill.reason

    # Case 2: intent price 0.50 rejects when 1-tick slippage pushes fill to 0.51 > 0.50
    intent_slipped = OrderIntent(
        strategy_name="spot_fv",
        side=Side.DOWN,
        order_type=OrderType.TAKER_IOC,
        price=0.50,
        shares=10.0,
        reason="fv_edge=0.040",
    )
    assert engine.submit_order(intent_slipped, win, up_book, down_book, now=1700000105.0) is None

    # Case 3: Full $10 budget order trims shares cleanly when +1 tick would exceed $10 cap
    state2 = StrategyState(name="spot_fv_active", initial_bankroll=200.0, cash_balance=200.0)
    engine2 = PaperExecutionEngine(
        {"spot_fv_active": state2},
        risk,
        store,
        taker_slippage_ticks=1,
        sim_latency_ms=250.0,
    )
    intent_full = OrderIntent(
        strategy_name="spot_fv_active",
        side=Side.UP,
        order_type=OrderType.TAKER_IOC,
        price=0.51,
        shares=19.0,  # 19.0 * (0.51 + fee) ~= $9.93 <= $10 cap
        reason="full_cap",
    )
    fill_full = engine2.submit_order(intent_full, win, up_book, down_book, now=1700000110.0)
    assert fill_full is not None
    assert state2.position_for(win.slug).total_spent <= 10.0 + 1e-6

    # Case 4: Falling-knife guard cancels when post-latency best_ask drops below min_exec_price
    state3 = StrategyState(name="spot_fv_active", initial_bankroll=200.0, cash_balance=200.0)
    engine3 = PaperExecutionEngine(
        {"spot_fv_active": state3},
        risk,
        store,
        taker_slippage_ticks=1,
        sim_latency_ms=250.0,
    )
    knife_book = OrderBook(
        token_id="up1",
        bids=[PriceLevel(0.33, 20)],
        asks=[PriceLevel(0.35, 20)],
    )
    intent_knife = OrderIntent(
        strategy_name="spot_fv_active",
        side=Side.UP,
        order_type=OrderType.TAKER_IOC,
        price=0.42,
        shares=10.0,
        reason="knife_test",
        min_exec_price=0.38,
    )
    assert engine3.submit_order(intent_knife, win, knife_book, down_book, now=1700000115.0) is None
    assert engine3.last_order_status == "CANCELLED_FALLING_KNIFE"
    assert any("Falling knife skipped" in ev for ev in engine3.recent_events)

    # Case 5: Risk-rejected order must reset last_order_status (never inherit CANCELLED_FALLING_KNIFE)
    overcap_intent = OrderIntent(
        strategy_name="spot_fv_active",
        side=Side.UP,
        order_type=OrderType.TAKER_IOC,
        price=0.60,
        shares=25.0,  # $15 > $10 cap
        reason="overcap",
    )
    assert engine3.submit_order(overcap_intent, win, up_book, down_book, now=1700000116.0) is None
    assert engine3.last_order_status is not None
    assert engine3.last_order_status.startswith("RISK_REJECTED:")
    store.close()
