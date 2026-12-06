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


def test_paper_engine_taker_sell_execution_and_settlement(tmp_path):
    from poly_btc5m.config import BotConfig
    from poly_btc5m.models import MarketWindow, OrderBook, OrderIntent, OrderType, PriceLevel, Side, StrategyState
    from poly_btc5m.risk import RiskManager
    from poly_btc5m.sim.paper_engine import PaperExecutionEngine
    from poly_btc5m.storage import TradeStore

    db_path = tmp_path / "sell_test.db"
    store = TradeStore(str(db_path))
    cfg = BotConfig(sim_latency_ms=250.0, sim_slippage_ticks=1)
    state = StrategyState(name="spot_fv_managed", initial_bankroll=200.0, cash_balance=200.0)
    win = MarketWindow(
        slug="btc-updown-5m-1700001000",
        title="Sell Test",
        condition_id="cid",
        up_token_id="up",
        down_token_id="dn",
        window_start_ts=1700001000,
        window_end_ts=1700001300,
    )
    store.record_window(win, btc_open_price=95000.0)
    engine = PaperExecutionEngine(
        {"spot_fv_managed": state},
        RiskManager(cfg),
        store,
        taker_slippage_ticks=1,
        sim_latency_ms=250.0,
    )

    up_buy_book = OrderBook(token_id="up", bids=[PriceLevel(0.49, 50)], asks=[PriceLevel(0.50, 50)])
    dn_book = OrderBook(token_id="dn", bids=[PriceLevel(0.49, 50)], asks=[PriceLevel(0.51, 50)])
    buy_fill = engine.submit_order(
        OrderIntent("spot_fv_managed", Side.UP, OrderType.TAKER_IOC, price=0.52, shares=10.0, reason="entry"),
        win,
        up_buy_book,
        dn_book,
        now=1700001080.0,
    )
    assert buy_fill is not None
    assert buy_fill.price == 0.51  # 0.50 + 1 tick slip
    assert buy_fill.action == "BUY"

    # Slippage rejection on SELL: bid VWAP 0.85 >= limit 0.85, but -1t = 0.84 < limit 0.85
    tp_book = OrderBook(token_id="up", bids=[PriceLevel(0.85, 20)], asks=[PriceLevel(0.87, 20)])
    slipped_sell = engine.submit_order(
        OrderIntent("spot_fv_managed", Side.UP, OrderType.TAKER_IOC, price=0.85, shares=10.0, reason="tp", action="SELL"),
        win,
        tp_book,
        dn_book,
        now=1700001120.0,
    )
    assert slipped_sell is None
    assert engine.last_order_status == "UNFILLED_SLIPPED"

    # Full exit SELL succeeds at 0.85 - 1t = 0.84 even if halted
    state.halted = True
    state.halt_reason = "daily_loss_limit"
    sell_fill = engine.submit_order(
        OrderIntent("spot_fv_managed", Side.UP, OrderType.TAKER_IOC, price=0.83, shares=10.0, reason="tp", action="SELL"),
        win,
        tp_book,
        dn_book,
        now=1700001125.0,
    )
    assert sell_fill is not None
    assert sell_fill.action == "SELL"
    assert sell_fill.price == 0.84
    assert state.position_for(win.slug).up_shares == 0.0
    assert state.position_for(win.slug).sell_proceeds == 8.4

    # Settle window (DOWN wins, but we already sold UP for 8.40 -> cash must equal 200 + net_pnl)
    expected_net = round(8.4 - buy_fill.notional - buy_fill.fee - sell_fill.fee, 6)
    engine.settle_window(win, Side.DOWN, now=1700001310.0)
    assert round(state.cash_balance - 200.0, 6) == expected_net
    assert state.rounds_traded == 1
    assert state.rounds_won == 1

    # Verify correct_window_winner preserves sell_proceeds
    updated = store.correct_window_winner(win.slug, Side.UP)
    assert updated == 1
    lb = store.get_leaderboard()[0]
    assert round(lb.net_pnl, 6) == expected_net
    store.close()


def test_trade_store_legacy_migration_without_action_column(tmp_path):
    import sqlite3
    from poly_btc5m.storage import TradeStore

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE windows (slug TEXT PRIMARY KEY, title TEXT, condition_id TEXT, up_token_id TEXT, down_token_id TEXT, window_start_ts INTEGER, window_end_ts INTEGER, btc_open_price REAL, winner TEXT, resolved_at REAL);
        CREATE TABLE orders (order_id TEXT PRIMARY KEY, strategy_name TEXT NOT NULL, window_slug TEXT NOT NULL, side TEXT NOT NULL, order_type TEXT NOT NULL, price REAL NOT NULL, shares REAL NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL, reason TEXT);
        CREATE TABLE fills (fill_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, strategy_name TEXT NOT NULL, window_slug TEXT NOT NULL, side TEXT NOT NULL, order_type TEXT NOT NULL, price REAL NOT NULL, shares REAL NOT NULL, fee REAL NOT NULL, is_maker INTEGER NOT NULL, timestamp REAL NOT NULL, reason TEXT);
        CREATE TABLE settlements (id INTEGER PRIMARY KEY AUTOINCREMENT, strategy_name TEXT NOT NULL, window_slug TEXT NOT NULL, winner TEXT NOT NULL, up_shares REAL NOT NULL, down_shares REAL NOT NULL, gross_cost REAL NOT NULL, fees REAL NOT NULL, payout REAL NOT NULL, net_pnl REAL NOT NULL, settled_at REAL NOT NULL, UNIQUE(strategy_name, window_slug));
        """
    )
    conn.commit()
    conn.close()

    store = TradeStore(str(db_path))
    try:
        cols_o = {r[1] for r in store._conn.execute("PRAGMA table_info(orders)").fetchall()}
        cols_f = {r[1] for r in store._conn.execute("PRAGMA table_info(fills)").fetchall()}
        assert "action" in cols_o
        assert "action" in cols_f
    finally:
        store.close()


def test_paper_engine_compounding_does_not_truncate_above_10_usd():
    from poly_btc5m.config import BotConfig
    from poly_btc5m.models import MarketWindow, OrderBook, OrderIntent, OrderType, PriceLevel, Side, StrategyState
    from poly_btc5m.risk import RiskManager
    from poly_btc5m.sim.paper_engine import PaperExecutionEngine
    from poly_btc5m.storage import TradeStore

    cfg = BotConfig(bankroll_usd=200.0, max_per_window_usd=10.0)
    win = MarketWindow(
        slug="btc-updown-5m-1700002000",
        title="Test Compound",
        condition_id="c1",
        up_token_id="up",
        down_token_id="dn",
        window_start_ts=1700002000,
        window_end_ts=1700002300,
    )
    state = StrategyState(name="spot_fv_active_compound", initial_bankroll=200.0, cash_balance=400.0)
    store = TradeStore(":memory:")
    engine = PaperExecutionEngine({"spot_fv_active_compound": state}, RiskManager(cfg), store)
    up_book = OrderBook(token_id="up", bids=[PriceLevel(0.49, 100)], asks=[PriceLevel(0.50, 100)])
    dn_book = OrderBook(token_id="dn", bids=[PriceLevel(0.49, 100)], asks=[PriceLevel(0.51, 100)])

    # At $400 equity, spot_fv_active_compound cap is $20.00 -> 35 shares @ $0.50 (~$17.94) must NOT truncate to $10
    fill = engine.submit_order(
        OrderIntent("spot_fv_active_compound", Side.UP, OrderType.TAKER_IOC, price=0.52, shares=35.0, reason="comp"),
        win,
        up_book,
        dn_book,
        now=1700002080.0,
    )
    assert fill is not None
    assert fill.shares == 35.0
    assert fill.notional > 10.0
    store.close()
