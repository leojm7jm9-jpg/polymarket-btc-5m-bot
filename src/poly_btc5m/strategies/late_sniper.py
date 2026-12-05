"""Strategy 3 (v0.5): Late-Window Convergence with Spread, Divergence & Depth Guards (late_sniper)."""

from __future__ import annotations

from poly_btc5m.fees import taker_fee_per_share
from poly_btc5m.models import OrderIntent, OrderType, Side, round_to_tick
from poly_btc5m.strategies.base import BaseStrategy, StrategyContext, StrategyDecision, estimate_up_probability


class LateSniperStrategy(BaseStrategy):
    """Harvests late-window (90s-12s left) high-probability convergence when spot & TWAP agree."""

    name = "late_sniper"

    def __init__(
        self,
        max_remaining_sec: float = 110.0,
        min_remaining_sec: float = 10.0,
        min_twap_delta_pct: float = 0.0003,
        min_fair_prob: float = 0.66,
        min_ask: float = 0.60,
        max_ask: float = 0.94,
        min_net_edge: float = 0.008,
        max_net_edge: float = 0.22,
        max_spread: float = 0.05,
    ) -> None:
        self.max_remaining_sec = max_remaining_sec
        self.min_remaining_sec = min_remaining_sec
        self.min_twap_delta_pct = min_twap_delta_pct
        self.min_fair_prob = min_fair_prob
        self.min_ask = min_ask
        self.max_ask = max_ask
        self.min_net_edge = min_net_edge
        self.max_net_edge = max_net_edge
        self.max_spread = max_spread
        self._entered_windows: set[str] = set()

    def on_order_result(self, window_slug: str, filled: bool, now: float) -> None:
        if not filled:
            self._entered_windows.discard(window_slug)

    def evaluate(self, ctx: StrategyContext) -> StrategyDecision:
        remaining = ctx.window.remaining_seconds(ctx.now)
        if remaining > self.max_remaining_sec or remaining < self.min_remaining_sec:
            return StrategyDecision()

        if ctx.window.slug in self._entered_windows or ctx.position.total_spent >= 0.5:
            return StrategyDecision()

        if ctx.btc.window_open <= 0 or ctx.btc.spot <= 0 or ctx.btc.twap_60s <= 0:
            return StrategyDecision()

        spot_diff = ctx.btc.spot - ctx.btc.window_open
        twap_diff = ctx.btc.twap_60s - ctx.btc.window_open
        twap_delta_pct = abs(twap_diff) / ctx.btc.window_open

        # Require both live spot and in-window 60s TWAP to agree decisively on direction
        if spot_diff > 0 and twap_diff > 0:
            side = Side.UP
            book = ctx.up_book
        elif spot_diff < 0 and twap_diff < 0:
            side = Side.DOWN
            book = ctx.down_book
        else:
            return StrategyDecision()

        if twap_delta_pct < self.min_twap_delta_pct:
            return StrategyDecision()

        if book.spread is not None and book.spread > self.max_spread + 1e-9:
            return StrategyDecision()

        fair_up = estimate_up_probability(ctx.btc, ctx.window, ctx.now)
        fair_p = fair_up if side == Side.UP else (1.0 - fair_up)
        if fair_p < self.min_fair_prob:
            return StrategyDecision()

        best_ask = book.best_ask
        if best_ask is None or best_ask < self.min_ask - 1e-9 or best_ask > self.max_ask + 1e-9:
            return StrategyDecision()

        fee_ps = taker_fee_per_share(best_ask, ctx.window.fee_schedule)
        net_edge = fair_p - (best_ask + fee_ps)
        if net_edge < self.min_net_edge or net_edge > self.max_net_edge:
            return StrategyDecision()

        budget_left = ctx.max_per_window_usd - ctx.position.total_spent
        unit_cost = best_ask + fee_ps
        min_shares = max(ctx.min_order_shares, ctx.window.order_min_size)
        shares = round(budget_left / unit_cost, 2)
        if shares < min_shares:
            return StrategyDecision()

        filled, vwap = book.simulate_buy_depth(shares)
        if filled < min_shares or vwap <= 0.0 or vwap > self.max_ask + 1e-9:
            return StrategyDecision()

        vwap_fee = taker_fee_per_share(vwap, ctx.window.fee_schedule)
        vwap_edge = fair_p - (vwap + vwap_fee)
        if vwap_edge < self.min_net_edge or vwap_edge > self.max_net_edge:
            return StrategyDecision()

        shares = round(min(shares, filled), 2)
        if shares < min_shares:
            return StrategyDecision()

        self._entered_windows.add(ctx.window.slug)
        px = round_to_tick(
            min(self.max_ask, max(best_ask, vwap + ctx.window.tick_size)),
            ctx.window.tick_size,
            mode="up",
        )
        return StrategyDecision(
            orders_to_place=[
                OrderIntent(
                    strategy_name=self.name,
                    side=side,
                    order_type=OrderType.TAKER_IOC,
                    price=px,
                    shares=shares,
                    reason=f"late_sniper_fv={fair_p:.3f}_twap={twap_delta_pct*100:.2f}%",
                )
            ]
        )
