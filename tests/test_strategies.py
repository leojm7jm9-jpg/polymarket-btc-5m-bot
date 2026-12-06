from poly_btc5m.models import (
    BtcSnapshot,
    MarketWindow,
    OrderBook,
    OrderType,
    PriceLevel,
    RestingOrder,
    Side,
    WindowPosition,
)
from poly_btc5m.strategies import (
    GabagoolHedgeStrategy,
    GabagoolMakerStrategy,
    LateSniperStrategy,
    LeadLagBurstStrategy,
    MakerQuoteStrategy,
    SpotFairValueActiveStrategy,
    SpotFairValueBalancedStrategy,
    SpotFairValueMakerStrategy,
    SpotFairValueStrictStrategy,
    SpotFairValueStrategy,
)
from poly_btc5m.strategies.base import StrategyContext


def _ctx(
    btc_spot: float = 95000.0,
    btc_open: float = 95000.0,
    up_ask: float = 0.50,
    down_ask: float = 0.50,
    pos: WindowPosition | None = None,
    elapsed: float = 60.0,
    resting: list[RestingOrder] | None = None,
    binance_vel_10s: float = 0.0,
    up_bid_size: float = 50.0,
    up_ask_size: float = 50.0,
) -> StrategyContext:
    start = 1700000000
    win = MarketWindow(
        slug="btc-updown-5m-1700000000",
        title="Test",
        condition_id="c1",
        up_token_id="u1",
        down_token_id="d1",
        window_start_ts=start,
        window_end_ts=start + 300,
    )
    btc = BtcSnapshot(
        spot=btc_spot,
        twap_60s=btc_spot,
        window_open=btc_open,
        realized_vol_per_sqrt_sec=0.00035,
        source="test",
        timestamp=start + elapsed,
        binance_velocity_10s_pct=binance_vel_10s,
    )
    up_book = OrderBook(
        token_id="u1",
        bids=[PriceLevel(max(0.01, up_ask - 0.02), up_bid_size)],
        asks=[PriceLevel(up_ask, up_ask_size)],
    )
    down_book = OrderBook(
        token_id="d1",
        bids=[PriceLevel(max(0.01, down_ask - 0.02), 50)],
        asks=[PriceLevel(down_ask, 50)],
    )
    return StrategyContext(
        now=start + elapsed,
        window=win,
        btc=btc,
        up_book=up_book,
        down_book=down_book,
        position=pos or WindowPosition(),
        resting_orders=resting or [],
        available_cash=200.0,
        max_per_window_usd=10.0,
        min_order_shares=5.0,
    )


def test_spot_fv_buys_underpriced_up_when_btc_rallies():
    strat = SpotFairValueStrategy()
    # BTC +0.18% above open after 90s warmup -> realistic edge (~10% <= 14% cap)
    decision = strat.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=100.0))
    assert len(decision.orders_to_place) == 1
    assert decision.orders_to_place[0].side == Side.UP
    assert decision.orders_to_place[0].order_type == OrderType.TAKER_IOC


def test_spot_fv_warmup_midzone_filters_and_cooldown():
    strat = SpotFairValueStrategy()
    # Warmup (<90s) skipped even on rally
    d_warm = strat.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.50, elapsed=60.0))
    assert d_warm.orders_to_place == []

    # Flat delta (<0.08%) skipped even if ask=0.45 gives small edge
    d_flat = strat.evaluate(_ctx(btc_spot=95030.0, btc_open=95000.0, up_ask=0.45, down_ask=0.56, elapsed=100.0))
    assert d_flat.orders_to_place == []

    # Valid entry at elapsed=100s triggers 15s cooldown; max 2 entries per window
    d1 = strat.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=100.0))
    assert len(d1.orders_to_place) == 1
    d2 = strat.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=105.0))
    assert d2.orders_to_place == []
    d3 = strat.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=116.0))
    assert len(d3.orders_to_place) == 1
    # Third entry blocked by max_entries_per_window=2
    d4 = strat.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=140.0))
    assert d4.orders_to_place == []


def test_spot_fv_blocks_sub_035_longshots_and_overextended_asks():
    strat = SpotFairValueStrategy()
    # <0.42 ask strictly blocked
    d_low = strat.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.35, down_ask=0.66, elapsed=100.0))
    assert d_low.orders_to_place == []
    # >0.72 ask blocked (reserved for late_sniper)
    d_high = strat.evaluate(_ctx(btc_spot=95400.0, btc_open=95000.0, up_ask=0.75, down_ask=0.26, elapsed=100.0))
    assert d_high.orders_to_place == []


def test_spot_fv_divergence_spread_and_vwap_slippage_guards():
    strat = SpotFairValueStrategy()
    # 1. Suspiciously huge edge (>14% oracle divergence cap) -> rejected
    d_div = strat.evaluate(_ctx(btc_spot=95500.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=100.0))
    assert d_div.orders_to_place == []

    # 2. Wide spread (>0.05) -> rejected
    wide_ctx = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=100.0)
    wide_ctx.up_book.bids = [PriceLevel(0.42, 50)]  # spread = 0.10 > 0.05
    assert strat.evaluate(wide_ctx).orders_to_place == []

    # 3. Thin best ask (only 5 shares @ 0.52, next level @ 0.70) -> VWAP slippage wipes out edge
    thin_ctx = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=100.0)
    thin_ctx.up_book.asks = [PriceLevel(0.52, 5.0), PriceLevel(0.70, 50.0)]
    assert strat.evaluate(thin_ctx).orders_to_place == []


def test_spot_fv_strict_single_shot_and_60s_warmup():
    strat = SpotFairValueStrictStrategy()
    # Before 120s warmup -> skipped
    assert strat.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.50, elapsed=100.0)).orders_to_place == []
    # Below 0.45 ask -> skipped
    assert strat.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.42, elapsed=130.0)).orders_to_place == []
    # Valid high-conviction entry at 130s (+0.18% -> ~66% vs 0.52 ask = ~13% <= 14%) -> fires once
    d1 = strat.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, elapsed=130.0))
    assert len(d1.orders_to_place) == 1
    d2 = strat.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, elapsed=170.0))
    assert d2.orders_to_place == []


def test_gabagool_maker_chop_filter_and_zero_fee_hedge():
    strat = GabagoolMakerStrategy()
    # Choppy market (delta 0.02% <= 0.15%) with cheap UP ask=0.40 -> rests 0%-fee MAKER_LIMIT bid at 0.39
    d1 = strat.evaluate(_ctx(btc_spot=95020.0, btc_open=95000.0, up_ask=0.40, down_ask=0.61, elapsed=40.0))
    assert len(d1.orders_to_place) == 1
    assert d1.orders_to_place[0].side == Side.UP
    assert d1.orders_to_place[0].order_type == OrderType.MAKER_LIMIT
    assert d1.orders_to_place[0].price < 0.40
    assert d1.orders_to_place[0].shares <= 9.4

    # Trending market (delta +0.30% > 0.15%) cancels resting Leg 1 bid to avoid catching falling knife
    ro = RestingOrder("g1", "gabagool_maker", "btc-updown-5m-1700000000", Side.UP, 0.39, 9.4, 9.4, 1700000040.0)
    d_trend = strat.evaluate(_ctx(btc_spot=95285.0, btc_open=95000.0, up_ask=0.40, down_ask=0.61, elapsed=50.0, resting=[ro]))
    assert Side.UP in d_trend.cancel_sides
    assert d_trend.orders_to_place == []

    # After Leg 1 filled @ 0.39, posts 0%-fee Maker hedge on DOWN targeting 0.96 - 0.39 = 0.57
    pos = WindowPosition(up_shares=9.4, up_cost=3.666, fees_paid=0.0)
    d_hedge = strat.evaluate(_ctx(btc_spot=95020.0, btc_open=95000.0, up_ask=0.41, down_ask=0.60, pos=pos, elapsed=60.0))
    assert len(d_hedge.orders_to_place) == 1
    assert d_hedge.orders_to_place[0].side == Side.DOWN
    assert d_hedge.orders_to_place[0].order_type == OrderType.MAKER_LIMIT
    assert abs(d_hedge.orders_to_place[0].price - 0.57) < 1e-6

    # At <=45s remaining (elapsed=260s) and still unhedged, emergency taker closes opposite side instead of riding to $0
    d_emerg = strat.evaluate(_ctx(btc_spot=94700.0, btc_open=95000.0, up_ask=0.22, down_ask=0.79, pos=pos, elapsed=260.0))
    assert len(d_emerg.orders_to_place) == 1
    assert d_emerg.orders_to_place[0].side == Side.DOWN
    assert d_emerg.orders_to_place[0].order_type == OrderType.TAKER_IOC


def test_gabagool_enters_dip_caps_1to1_shares_and_90s_bailout():
    strat = GabagoolHedgeStrategy()
    # Cheap UP dip at 0.25 -> must cap Leg 1 shares at <= 9.4 (on $10 budget) so Leg 2 stays 1:1 affordable
    d1 = strat.evaluate(_ctx(up_ask=0.25, down_ask=0.76, elapsed=20.0))
    assert len(d1.orders_to_place) == 1
    assert d1.orders_to_place[0].side == Side.UP
    assert d1.orders_to_place[0].shares <= 9.4

    # With UP @ 0.42 held, DOWN ask drops to 0.50 -> pair cost + fee < 0.985 -> instant hedge
    pos = WindowPosition(up_shares=9.0, up_cost=3.78, fees_paid=0.11)
    d2 = strat.evaluate(_ctx(up_ask=0.52, down_ask=0.50, pos=pos, elapsed=50.0))
    assert len(d2.orders_to_place) == 1
    assert d2.orders_to_place[0].side == Side.DOWN
    assert d2.orders_to_place[0].order_type == OrderType.TAKER_IOC

    # After 90s unhedged (elapsed=120s), bail-out relaxes pair cap to 1.01 -> takes DOWN @ 0.57 (0.42+0.57+fee~1.002)
    d_bail = strat.evaluate(_ctx(up_ask=0.45, down_ask=0.57, pos=pos, elapsed=120.0))
    assert len(d_bail.orders_to_place) == 1
    assert d_bail.orders_to_place[0].side == Side.DOWN
    assert d_bail.orders_to_place[0].order_type == OrderType.TAKER_IOC
    assert "bailout_take" in d_bail.orders_to_place[0].reason

    # Once a pair is hedged (>= min_shares on both sides), do NOT reopen a new unbalanced Leg 1
    hedged = WindowPosition(up_shares=5.0, up_cost=2.25, down_shares=5.0, down_cost=2.65, fees_paid=0.06)
    d3 = strat.evaluate(_ctx(up_ask=0.40, down_ask=0.61, pos=hedged, elapsed=90.0))
    assert d3.orders_to_place == []


def test_late_sniper_timing_cushion_and_single_entry():
    strat = LateSniperStrategy()
    # Too early (100s elapsed -> 200s remaining > 65s) -> skipped
    d_early = strat.evaluate(_ctx(btc_spot=95350.0, btc_open=95000.0, up_ask=0.85, down_ask=0.16, elapsed=100.0))
    assert d_early.orders_to_place == []

    # Insufficient fair_p (~81.5% vs 0.85 ask -> negative EV) -> properly skipped
    d_neg_ev = strat.evaluate(_ctx(btc_spot=95200.0, btc_open=95000.0, up_ask=0.85, down_ask=0.16, elapsed=255.0))
    assert d_neg_ev.orders_to_place == []

    # In late window (265s elapsed -> 35s remaining), strong +0.37% cushion (~96% fair_p) & 0.85 ask -> buys UP once
    d_hit = strat.evaluate(_ctx(btc_spot=95350.0, btc_open=95000.0, up_ask=0.85, down_ask=0.16, elapsed=265.0))
    assert len(d_hit.orders_to_place) == 1
    assert d_hit.orders_to_place[0].side == Side.UP
    assert d_hit.orders_to_place[0].order_type == OrderType.TAKER_IOC

    # Second call in same window -> blocked (single entry per window)
    d_dup = strat.evaluate(_ctx(btc_spot=95350.0, btc_open=95000.0, up_ask=0.85, down_ask=0.16, elapsed=270.0))
    assert d_dup.orders_to_place == []

    # Cushion too small (< 0.12%) -> skipped on a fresh strategy
    strat2 = LateSniperStrategy()
    d_small = strat2.evaluate(_ctx(btc_spot=95050.0, btc_open=95000.0, up_ask=0.82, down_ask=0.19, elapsed=265.0))
    assert d_small.orders_to_place == []


def test_maker_quote_posts_passive_two_sided_bids():
    strat = MakerQuoteStrategy()
    decision = strat.evaluate(_ctx(up_ask=0.52, down_ask=0.52))
    assert len(decision.orders_to_place) == 2
    assert all(o.order_type == OrderType.MAKER_LIMIT for o in decision.orders_to_place)
    assert all(o.price < 0.52 for o in decision.orders_to_place)


def test_spot_fv_maker_posts_passive_bid_and_cancels_on_reversal():
    strat = SpotFairValueMakerStrategy()
    # Strong BTC rally -> posts passive 0%-fee MAKER_LIMIT strictly below up_ask=0.52
    d1 = strat.evaluate(_ctx(btc_spot=95500.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=60.0))
    assert len(d1.orders_to_place) == 1
    assert d1.orders_to_place[0].side == Side.UP
    assert d1.orders_to_place[0].order_type == OrderType.MAKER_LIMIT
    assert d1.orders_to_place[0].price < 0.52

    # If BTC reverses back below open while resting UP @ 0.51 -> cancels UP bid immediately
    ro = RestingOrder(
        order_id="r1",
        strategy_name="spot_fv_maker",
        window_slug="btc-updown-5m-1700000000",
        side=Side.UP,
        price=0.51,
        shares=10.0,
        remaining_shares=10.0,
        created_at=1700000060.0,
    )
    d2 = strat.evaluate(_ctx(btc_spot=94800.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=70.0, resting=[ro]))
    assert Side.UP in d2.cancel_sides


def test_lead_lag_burst_requires_velocity_and_book_imbalance():
    strat = LeadLagBurstStrategy()
    # Strong Binance burst (+0.10%) but balanced orderbook (imbalance 0.50 < 0.55) -> skipped
    d_bal = strat.evaluate(
        _ctx(up_ask=0.52, binance_vel_10s=0.0010, up_bid_size=50.0, up_ask_size=50.0, elapsed=40.0)
    )
    assert d_bal.orders_to_place == []

    # Strong Binance burst (+0.10%) + bid-heavy book (imbalance 0.75 >= 0.55) -> takes UP
    d_go = strat.evaluate(
        _ctx(up_ask=0.52, binance_vel_10s=0.0010, up_bid_size=150.0, up_ask_size=50.0, elapsed=40.0)
    )
    assert len(d_go.orders_to_place) == 1
    assert d_go.orders_to_place[0].side == Side.UP
    assert d_go.orders_to_place[0].order_type == OrderType.TAKER_IOC

    # Cooldown (<20s) blocks immediate second fire
    d_cd = strat.evaluate(
        _ctx(up_ask=0.52, binance_vel_10s=0.0012, up_bid_size=150.0, up_ask_size=50.0, elapsed=50.0)
    )
    assert d_cd.orders_to_place == []


def test_spot_fv_active_ab_variant_and_loosened_late_sniper():
    active = SpotFairValueActiveStrategy()
    base = SpotFairValueStrategy()

    # Warmup (<60s) skipped
    assert active.evaluate(_ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, elapsed=50.0)).orders_to_place == []

    # At elapsed=65s, active fires while conservative base (90s warmup) still skips
    c65 = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=65.0)
    assert base.evaluate(c65).orders_to_place == []
    d_act = active.evaluate(c65)
    assert len(d_act.orders_to_place) == 1

    # Active tightened to max_ask=0.65: accepts up_ask=0.60 and blocks up_ask=0.66 and up_ask=0.75
    active2 = SpotFairValueActiveStrategy()
    c60_act = _ctx(btc_spot=95220.0, btc_open=95000.0, up_ask=0.60, down_ask=0.41, elapsed=150.0)
    assert len(active2.evaluate(c60_act).orders_to_place) == 1
    c66 = _ctx(btc_spot=95270.0, btc_open=95000.0, up_ask=0.66, down_ask=0.35, elapsed=150.0)
    assert active2.evaluate(c66).orders_to_place == []
    c75 = _ctx(btc_spot=95400.0, btc_open=95000.0, up_ask=0.75, down_ask=0.26, elapsed=150.0)
    assert active2.evaluate(c75).orders_to_place == []

    # Active (kelly=0.40) sizes larger than conservative base (kelly=0.25) on identical setup
    active3 = SpotFairValueActiveStrategy()
    c_cmp = _ctx(btc_spot=95150.0, btc_open=95000.0, up_ask=0.55, down_ask=0.46, elapsed=120.0)
    o_base = base.evaluate(c_cmp).orders_to_place[0]
    o_act = active3.evaluate(c_cmp).orders_to_place[0]
    assert o_act.shares > o_base.shares

    # Balanced variant: max_ask=0.65 (rejects 0.66, accepts 0.60) and self-caps <= $8.00
    bal = SpotFairValueBalancedStrategy()
    assert bal.evaluate(c66).orders_to_place == []
    c60 = _ctx(btc_spot=95220.0, btc_open=95000.0, up_ask=0.60, down_ask=0.41, elapsed=150.0)
    d_bal = bal.evaluate(c60)
    assert len(d_bal.orders_to_place) == 1
    assert d_bal.orders_to_place[0].shares * 0.60 <= 8.00 + 1e-6

    # Unfilled order rolls back entry count & uses 3s retry cooldown instead of 15s lockout
    bal2 = SpotFairValueBalancedStrategy()
    c_retry = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=100.0)
    first_dec = bal2.evaluate(c_retry)
    assert len(first_dec.orders_to_place) == 1
    # Fat edge (>=5%) gets +2 ticks headroom capped by fair value, plus falling-knife floor
    assert first_dec.orders_to_place[0].price == 0.54
    assert first_dec.orders_to_place[0].min_exec_price == 0.50
    bal2.on_order_result(c_retry.window.slug, filled=False, now=c_retry.now)
    # 1s later blocked by 3s retry cooldown, 4s later allowed again (not burned)
    c_1s = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=101.0)
    assert bal2.evaluate(c_1s).orders_to_place == []
    c_4s = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=104.0)
    assert len(bal2.evaluate(c_4s).orders_to_place) == 1


def test_v08_momentum_alignment_and_calibrated_z_scale():
    from dataclasses import replace

    act = SpotFairValueActiveStrategy()
    bal = SpotFairValueBalancedStrategy()

    # Counter-trend 60s momentum (-0.05%) blocks UP entry on active & balanced
    base_ctx = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=100.0)
    contra_btc = replace(base_ctx.btc, momentum_60s_pct=-0.0005)
    contra_ctx = replace(base_ctx, btc=contra_btc)
    assert act.evaluate(contra_ctx).orders_to_place == []
    assert bal.evaluate(contra_ctx).orders_to_place == []

    # Aligned 60s momentum (+0.05%) allows UP entry
    aligned_btc = replace(base_ctx.btc, momentum_60s_pct=0.0005)
    aligned_ctx = replace(base_ctx, btc=aligned_btc)
    assert len(act.evaluate(aligned_ctx).orders_to_place) == 1
    assert len(bal.evaluate(aligned_ctx).orders_to_place) == 1

    # Loosened LateSniper fires at remaining=100s (elapsed=200s) with ask=0.62 and fair_prob>=0.66
    sniper = LateSniperStrategy()
    d_snip = sniper.evaluate(_ctx(btc_spot=95200.0, btc_open=95000.0, up_ask=0.62, down_ask=0.39, elapsed=200.0))
    assert len(d_snip.orders_to_place) == 1
    assert d_snip.orders_to_place[0].side == Side.UP

    # Still skips flat TWAP (<0.03%)
    sniper2 = LateSniperStrategy()
    d_flat = sniper2.evaluate(_ctx(btc_spot=95015.0, btc_open=95000.0, up_ask=0.62, down_ask=0.39, elapsed=220.0))
    assert d_flat.orders_to_place == []


def test_v092_aggressive_strategy_limit_budget_cap_and_retry_limit():
    from dataclasses import replace

    from poly_btc5m.config import BotConfig
    from poly_btc5m.models import StrategyState, WindowPosition
    from poly_btc5m.risk import RiskManager
    from poly_btc5m.strategies import build_strategies
    from poly_btc5m.strategies.spot_fv_aggressive import SpotFairValueAggressiveStrategy

    # Registry & aggressive v0.9.3 warmup (75s): 50s blocked, 80s fires
    built = build_strategies(["spot_fv_aggressive"])
    agg = built[0]
    assert isinstance(agg, SpotFairValueAggressiveStrategy)
    early_ctx = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=50.0)
    early_ctx = replace(early_ctx, btc=replace(early_ctx.btc, momentum_60s_pct=0.0004))
    assert agg.evaluate(early_ctx).orders_to_place == []
    ok_ctx = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=80.0)
    ok_ctx = replace(ok_ctx, btc=replace(ok_ctx.btc, momentum_60s_pct=0.0004))
    assert len(agg.evaluate(ok_ctx).orders_to_place) == 1

    # Entry 2 with tight remaining budget ($3.32) must size against limit_price (not best_ask)
    # so RiskManager.validate_order never rejects with window_cap_exceeded
    sf = SpotFairValueStrategy()
    cfg = BotConfig()
    risk = RiskManager(cfg)
    state = StrategyState(name="spot_fv", initial_bankroll=200.0, cash_balance=193.32)
    pos = state.position_for("btc-updown-5m-1700000000")
    pos.up_shares = 10.57
    pos.up_cost = 6.5534
    pos.fees_paid = 0.1245
    tight_ctx = _ctx(btc_spot=95200.0, btc_open=95000.0, up_ask=0.59, down_ask=0.42, elapsed=150.0)
    tight_ctx = replace(tight_ctx, position=pos)
    dec = sf.evaluate(tight_ctx)
    assert len(dec.orders_to_place) == 1
    intent = dec.orders_to_place[0]
    rdec = risk.validate_order(intent, state, tight_ctx.window, [], tight_ctx.now)
    assert rdec.approved, f"Expected approval, got {rdec.reason}"

    # Retry cap prevents infinite retry loops within a single window
    sf2 = SpotFairValueStrategy(max_attempts_per_window=3)
    for i in range(3):
        c = _ctx(btc_spot=95200.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=100.0 + i * 5.0)
        d = sf2.evaluate(c)
        assert len(d.orders_to_place) == 1
        sf2.on_order_result(c.window.slug, filled=False, now=c.now)
    c4 = _ctx(btc_spot=95200.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=120.0)
    assert sf2.evaluate(c4).orders_to_place == []


def test_v093_vol5m_storm_guard_and_sweet_spot_band():
    from dataclasses import replace

    from poly_btc5m.strategies.spot_fv_aggressive import SpotFairValueAggressiveStrategy

    ctrl = SpotFairValueStrategy()
    act = SpotFairValueActiveStrategy()
    bal = SpotFairValueBalancedStrategy()
    agg = SpotFairValueAggressiveStrategy()

    base_ctx = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=120.0)
    base_ctx = replace(base_ctx, btc=replace(base_ctx.btc, momentum_60s_pct=0.0004))

    # 1. Storm guard: vol_5m >= 0.00045 blocks all 3 guarded variants while control spot_fv still trades
    storm_ctx = replace(base_ctx, btc=replace(base_ctx.btc, vol_5m_per_sqrt_sec=0.00050))
    assert len(ctrl.evaluate(storm_ctx).orders_to_place) == 1
    for s in (act, bal, agg):
        assert s.evaluate(storm_ctx).orders_to_place == []
        assert s.last_skip_reason.startswith("vol_5m_storm(")

    # 2. Calm regime: vol_5m < 0.00045 allows all 3 guarded variants in [0.45, 0.65]
    calm_ctx = replace(base_ctx, btc=replace(base_ctx.btc, vol_5m_per_sqrt_sec=0.00035))
    for s in (
        SpotFairValueActiveStrategy(),
        SpotFairValueBalancedStrategy(),
        SpotFairValueAggressiveStrategy(),
    ):
        assert len(s.evaluate(calm_ctx).orders_to_place) == 1

    # 3. Sweet-spot price band [0.45, 0.65]: <0.45 and >0.65 blocked on guarded variants, allowed on control
    low_ctx = _ctx(btc_spot=95080.0, btc_open=95000.0, up_ask=0.42, down_ask=0.59, elapsed=120.0)
    low_ctx = replace(
        low_ctx,
        btc=replace(low_ctx.btc, momentum_60s_pct=0.0004, vol_5m_per_sqrt_sec=0.00030),
    )
    assert len(SpotFairValueStrategy().evaluate(low_ctx).orders_to_place) == 1
    assert SpotFairValueActiveStrategy().evaluate(low_ctx).orders_to_place == []
    assert SpotFairValueBalancedStrategy().evaluate(low_ctx).orders_to_place == []
    assert SpotFairValueAggressiveStrategy().evaluate(low_ctx).orders_to_place == []

    high_ctx = _ctx(btc_spot=95270.0, btc_open=95000.0, up_ask=0.66, down_ask=0.35, elapsed=150.0)
    high_ctx = replace(
        high_ctx,
        btc=replace(high_ctx.btc, momentum_60s_pct=0.0004, vol_5m_per_sqrt_sec=0.00030),
    )
    assert len(SpotFairValueStrategy().evaluate(high_ctx).orders_to_place) == 1
    assert SpotFairValueActiveStrategy().evaluate(high_ctx).orders_to_place == []
    assert SpotFairValueBalancedStrategy().evaluate(high_ctx).orders_to_place == []
    assert SpotFairValueAggressiveStrategy().evaluate(high_ctx).orders_to_place == []

    # 4. Underdog floor: min_fair_prob=0.52 blocks fair_p < 0.52 even if ask is cheap (0.45)
    underdog_ctx = _ctx(btc_spot=95050.0, btc_open=95000.0, up_ask=0.45, down_ask=0.56, elapsed=100.0)
    underdog_ctx = replace(
        underdog_ctx,
        btc=replace(
            underdog_ctx.btc,
            realized_vol_per_sqrt_sec=0.0012,
            momentum_60s_pct=0.0004,
            vol_5m_per_sqrt_sec=0.00030,
        ),
    )
    assert SpotFairValueActiveStrategy().evaluate(underdog_ctx).orders_to_place == []


def test_v094_spot_fv_managed_tp_and_ev_stop_loss():
    from dataclasses import replace

    from poly_btc5m.models import OrderBook, PriceLevel, WindowPosition
    from poly_btc5m.strategies import build_strategies
    from poly_btc5m.strategies.spot_fv_managed import SpotFairValueManagedStrategy

    built = build_strategies(["spot_fv_managed"])
    managed = built[0]
    assert isinstance(managed, SpotFairValueManagedStrategy)

    # 1. Entry parity with spot_fv_active
    entry_ctx = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=80.0)
    entry_ctx = replace(
        entry_ctx,
        btc=replace(entry_ctx.btc, momentum_60s_pct=0.0004, vol_5m_per_sqrt_sec=0.00035),
    )
    dec_entry = managed.evaluate(entry_ctx)
    assert len(dec_entry.orders_to_place) == 1
    assert dec_entry.orders_to_place[0].action == "BUY"

    # 2. Take-Profit Lock: held UP @ 0.52, bid >= 0.85 triggers SELL
    pos_up = WindowPosition(up_shares=15.0, up_cost=7.80, fees_paid=0.19)
    tp_ctx = replace(
        entry_ctx,
        now=entry_ctx.window.window_start_ts + 160.0,
        position=pos_up,
        up_book=OrderBook(
            token_id="u1",
            bids=[PriceLevel(0.86, 30.0)],
            asks=[PriceLevel(0.88, 30.0)],
        ),
    )
    dec_tp = managed.evaluate(tp_ctx)
    assert len(dec_tp.orders_to_place) == 1
    assert dec_tp.orders_to_place[0].action == "SELL"
    assert dec_tp.orders_to_place[0].side == Side.UP
    assert dec_tp.orders_to_place[0].reason.startswith("tp_lock(")

    # 3. EV Model-Flip Stop-Loss: spot flips down, fair_p <= 0.35, bid=0.40 >= fair_p + fee + 0.02 -> SELL
    managed_sl = SpotFairValueManagedStrategy()
    managed_sl._entry_ts[entry_ctx.window.slug] = entry_ctx.window.window_start_ts + 80.0
    sl_ctx = replace(
        entry_ctx,
        now=entry_ctx.window.window_start_ts + 150.0,
        btc=replace(entry_ctx.btc, spot=94800.0),
        position=pos_up,
        up_book=OrderBook(
            token_id="u1",
            bids=[PriceLevel(0.40, 30.0)],
            asks=[PriceLevel(0.42, 30.0)],
        ),
    )
    dec_sl = managed_sl.evaluate(sl_ctx)
    assert len(dec_sl.orders_to_place) == 1
    assert dec_sl.orders_to_place[0].action == "SELL"
    assert dec_sl.orders_to_place[0].reason.startswith("ev_sl(")

    # 4. Bad-EV panic bid (bid=0.20 < fair_p) must NOT stop-loss
    managed_hold = SpotFairValueManagedStrategy()
    managed_hold._entry_ts[entry_ctx.window.slug] = entry_ctx.window.window_start_ts + 80.0
    bad_ev_ctx = replace(
        sl_ctx,
        btc=replace(entry_ctx.btc, spot=94920.0),  # fair_p ~ 0.33, bid=0.20 -> hold!
        up_book=OrderBook(
            token_id="u1",
            bids=[PriceLevel(0.20, 30.0)],
            asks=[PriceLevel(0.22, 30.0)],
        ),
    )
    assert managed_hold.evaluate(bad_ev_ctx).orders_to_place == []

    # 5. No re-entry in same window after exiting
    exited_ctx = replace(entry_ctx, position=WindowPosition(sell_proceeds=8.4))
    assert managed.evaluate(exited_ctx).orders_to_place == []
    assert managed.last_skip_reason == "exited_window"


def test_v095_compounding_strategies_sizing_and_cap():
    from dataclasses import replace

    from poly_btc5m.config import BotConfig
    from poly_btc5m.models import StrategyState
    from poly_btc5m.risk import RiskManager
    from poly_btc5m.strategies import build_strategies
    from poly_btc5m.strategies.spot_fv_active import SpotFairValueActiveStrategy
    from poly_btc5m.strategies.spot_fv_active_compound import SpotFairValueActiveCompoundStrategy
    from poly_btc5m.strategies.spot_fv_balanced_compound import SpotFairValueBalancedCompoundStrategy

    bal_comp = SpotFairValueBalancedCompoundStrategy()
    act_comp = SpotFairValueActiveCompoundStrategy()
    assert bal_comp.max_window_spend_usd is None
    assert {s.name for s in build_strategies(["spot_fv_balanced_compound", "spot_fv_active_compound"])} == {
        "spot_fv_balanced_compound",
        "spot_fv_active_compound",
    }

    cfg = BotConfig()
    risk = RiskManager(cfg)
    base_ctx = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=80.0)
    base_ctx = replace(
        base_ctx,
        btc=replace(base_ctx.btc, momentum_60s_pct=0.0004, vol_5m_per_sqrt_sec=0.00035),
        available_cash=400.0,
    )

    st_fixed = StrategyState(name="spot_fv_active", initial_bankroll=200.0, cash_balance=400.0)
    st_act = StrategyState(name="spot_fv_active_compound", initial_bankroll=200.0, cash_balance=400.0)
    st_bal = StrategyState(name="spot_fv_balanced_compound", initial_bankroll=200.0, cash_balance=400.0)

    dec_fixed = SpotFairValueActiveStrategy().evaluate(
        replace(base_ctx, max_per_window_usd=risk.effective_max_per_window_usd("spot_fv_active", st_fixed))
    )
    dec_act = act_comp.evaluate(
        replace(base_ctx, max_per_window_usd=risk.effective_max_per_window_usd("spot_fv_active_compound", st_act))
    )
    dec_bal = bal_comp.evaluate(
        replace(base_ctx, max_per_window_usd=risk.effective_max_per_window_usd("spot_fv_balanced_compound", st_bal))
    )

    assert len(dec_fixed.orders_to_place) == 1
    assert len(dec_act.orders_to_place) == 1
    assert len(dec_bal.orders_to_place) == 1
    assert dec_fixed.orders_to_place[0].shares * dec_fixed.orders_to_place[0].price <= 10.5
    assert dec_act.orders_to_place[0].shares > dec_fixed.orders_to_place[0].shares
    assert dec_bal.orders_to_place[0].shares * dec_bal.orders_to_place[0].price > 10.0


def test_v096_final_60s_twap_lock_cutoff():
    from dataclasses import replace

    from poly_btc5m.strategies.spot_fv_active_compound import SpotFairValueActiveCompoundStrategy
    from poly_btc5m.strategies.spot_fv_aggressive import SpotFairValueAggressiveStrategy
    from poly_btc5m.strategies.spot_fv_balanced_compound import SpotFairValueBalancedCompoundStrategy
    from poly_btc5m.strategies.spot_fv_managed import SpotFairValueManagedStrategy

    late_ctx = _ctx(btc_spot=95170.0, btc_open=95000.0, up_ask=0.52, down_ask=0.49, elapsed=250.0)
    late_ctx = replace(
        late_ctx,
        btc=replace(late_ctx.btc, momentum_60s_pct=0.0004, vol_5m_per_sqrt_sec=0.00035),
    )

    for strat in (
        SpotFairValueActiveStrategy(),
        SpotFairValueBalancedStrategy(),
        SpotFairValueAggressiveStrategy(),
        SpotFairValueManagedStrategy(),
        SpotFairValueActiveCompoundStrategy(),
        SpotFairValueBalancedCompoundStrategy(),
    ):
        assert strat.evaluate(late_ctx).orders_to_place == []
        assert strat.last_skip_reason == "end_cooldown"

    # Control spot_fv remains untouched and still evaluates/trades in final 60s
    ctrl_ctx = _ctx(btc_spot=95085.0, btc_open=95000.0, up_ask=0.58, down_ask=0.43, elapsed=250.0)
    ctrl = SpotFairValueStrategy()
    assert len(ctrl.evaluate(ctrl_ctx).orders_to_place) == 1
