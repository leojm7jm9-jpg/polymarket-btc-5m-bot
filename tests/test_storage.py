from poly_btc5m.models import Fill, MarketWindow, OrderType, Side
from poly_btc5m.storage import TradeStore


def test_sqlite_store_leaderboard_and_csv(tmp_path):
    db_file = tmp_path / "trades.db"
    csv_file = tmp_path / "fills.csv"
    store = TradeStore(str(db_file))
    win = MarketWindow(
        slug="btc-updown-5m-1700000000",
        title="Test",
        condition_id="c1",
        up_token_id="u1",
        down_token_id="d1",
        window_start_ts=1700000000,
        window_end_ts=1700000300,
    )
    store.record_window(win, btc_open_price=95000.0)
    store.record_fill(
        Fill(
            fill_id="f1",
            order_id="o1",
            strategy_name="maker_quote",
            window_slug=win.slug,
            side=Side.UP,
            order_type=OrderType.MAKER_LIMIT,
            price=0.45,
            shares=10.0,
            fee=0.0,
            is_maker=True,
            timestamp=1700000100.0,
        )
    )
    store.record_settlement(
        strategy_name="maker_quote",
        window_slug=win.slug,
        winner=Side.UP,
        up_shares=10.0,
        down_shares=0.0,
        gross_cost=4.50,
        fees=0.0,
        payout=10.0,
        net_pnl=5.50,
        settled_at=1700000305.0,
    )
    board = store.get_leaderboard()
    assert len(board) == 1
    assert board[0].strategy_name == "maker_quote"
    assert abs(board[0].net_pnl - 5.50) < 1e-9
    assert board[0].maker_fills == 1

    exported = store.export_csv(str(csv_file))
    assert exported == 1
    assert csv_file.exists()
    store.close()


def test_load_strategy_history_and_unsettled_windows(tmp_path):
    store = TradeStore(str(tmp_path / "resume.db"))
    # Window 1: settled on 2023-11-14 (UTC)
    w1 = MarketWindow(
        slug="btc-updown-5m-1700000000",
        title="W1",
        condition_id="c1",
        up_token_id="u1",
        down_token_id="d1",
        window_start_ts=1700000000,
        window_end_ts=1700000300,
    )
    # Window 2: finished on 2023-11-15 (UTC) but NOT settled yet
    w2 = MarketWindow(
        slug="btc-updown-5m-1700090000",
        title="W2",
        condition_id="c2",
        up_token_id="u2",
        down_token_id="d2",
        window_start_ts=1700090000,
        window_end_ts=1700090300,
    )
    store.record_window(w1, 95000.0)
    store.record_window(w2, 95100.0)
    store.mark_window_resolved(w1.slug, Side.UP, 1700000310.0)

    store.record_fill(
        Fill(
            fill_id="f1",
            order_id="o1",
            strategy_name="spot_fv",
            window_slug=w1.slug,
            side=Side.UP,
            order_type=OrderType.TAKER_IOC,
            price=0.40,
            shares=10.0,
            fee=0.12,
            is_maker=False,
            timestamp=1700000100.0,
        )
    )
    store.record_settlement(
        strategy_name="spot_fv",
        window_slug=w1.slug,
        winner=Side.UP,
        up_shares=10.0,
        down_shares=0.0,
        gross_cost=4.0,
        fees=0.12,
        payout=10.0,
        net_pnl=5.88,
        settled_at=1700000310.0,  # 2023-11-14 UTC
    )
    store.record_fill(
        Fill(
            fill_id="f2",
            order_id="o2",
            strategy_name="spot_fv",
            window_slug=w2.slug,
            side=Side.DOWN,
            order_type=OrderType.TAKER_IOC,
            price=0.50,
            shares=8.0,
            fee=0.10,
            is_maker=False,
            timestamp=1700090100.0,
        )
    )

    hist_same_day = store.load_strategy_history("spot_fv", "2023-11-14")
    assert hist_same_day["rounds"] == 1
    assert hist_same_day["wins"] == 1
    assert abs(hist_same_day["net_pnl"] - 5.88) < 1e-9
    assert abs(hist_same_day["daily_realized_pnl"] - 5.88) < 1e-9
    assert hist_same_day["taker_fills"] == 2

    hist_next_day = store.load_strategy_history("spot_fv", "2023-11-15")
    assert abs(hist_next_day["net_pnl"] - 5.88) < 1e-9
    assert hist_next_day["daily_realized_pnl"] == 0.0

    unsettled = store.get_unsettled_window_positions(cutoff_ts=1700090500)
    assert len(unsettled) == 1
    assert unsettled[0]["slug"] == w2.slug
    assert abs(unsettled[0]["positions"]["spot_fv"]["down_shares"] - 8.0) < 1e-9
    store.close()


def test_leaderboard_profit_factor_and_max_drawdown(tmp_path):
    store = TradeStore(str(tmp_path / "pf.db"))
    # Equity curve: +10 -> +6 (-4) -> +4 (-6) -> +12 (+8) => Peak=10, Trough=4 => MaxDD=6.0
    # Wins = 10 + 8 = 18, Losses = 4 + 2 = 6 => PF = 18 / 6 = 3.0
    pnls = [10.0, -4.0, -2.0, 8.0]
    for idx, net in enumerate(pnls):
        slug = f"btc-updown-5m-{1700000000 + idx * 300}"
        cost = 5.0
        payout = cost + net
        store.record_settlement(
            strategy_name="spot_fv",
            window_slug=slug,
            winner=Side.UP,
            up_shares=10.0,
            down_shares=0.0,
            gross_cost=cost,
            fees=0.0,
            payout=payout,
            net_pnl=net,
            settled_at=1700000300.0 + idx * 300,
        )
    row = store.get_leaderboard()[0]
    assert abs(row.profit_factor - 3.0) < 1e-9
    assert abs(row.max_drawdown - 6.0) < 1e-9
    assert abs(row.avg_win - 9.0) < 1e-9
    assert abs(row.avg_loss - (-3.0)) < 1e-9
    store.close()
