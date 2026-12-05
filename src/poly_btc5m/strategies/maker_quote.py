"""Strategy 3: Zero-Fee Passive Maker Quoting around Spot-Derived Fair Value."""

from __future__ import annotations

from poly_btc5m.models import OrderIntent, OrderType, Side, round_to_tick
from poly_btc5m.strategies.base import BaseStrategy, StrategyContext, StrategyDecision, estimate_up_probability


class MakerQuoteStrategy(BaseStrategy):
    """Quotes passive 0%-fee maker bids on UP and DOWN with inventory skew."""

    name = "maker_quote"

    def __init__(
        self,
        half_spread: float = 0.025,
        requote_threshold: float = 0.015,
        inventory_skew_factor: float = 0.002,
        pull_quotes_sec: float = 25.0,
    ) -> None:
        self.half_spread = half_spread
        self.requote_threshold = requote_threshold
        self.inventory_skew_factor = inventory_skew_factor
        self.pull_quotes_sec = pull_quotes_sec

    def evaluate(self, ctx: StrategyContext) -> StrategyDecision:
        remaining = ctx.window.remaining_seconds(ctx.now)
        if remaining <= self.pull_quotes_sec:
            if ctx.resting_orders:
                return StrategyDecision(cancel_sides=[Side.UP, Side.DOWN])
            return StrategyDecision()

        fair_up = estimate_up_probability(ctx.btc, ctx.window, ctx.now)
        fair_down = 1.0 - fair_up
        tick = ctx.window.tick_size
        min_shares = max(ctx.min_order_shares, ctx.window.order_min_size)

        # Skew bids down on heavy inventory side to encourage balanced pair accumulation
        net_up_inv = ctx.position.up_shares - ctx.position.down_shares
        skew = max(-0.04, min(0.04, net_up_inv * self.inventory_skew_factor))

        desired: dict[Side, float] = {}
        for side, fv, side_skew, book in (
            (Side.UP, fair_up, -skew, ctx.up_book),
            (Side.DOWN, fair_down, skew, ctx.down_book),
        ):
            raw_bid = fv - self.half_spread + side_skew
            bid = round_to_tick(raw_bid, tick, mode="down")
            # Strictly stay passive: at least 1 tick below best_ask so we never pay taker fees
            if book.best_ask is not None:
                max_passive = round_to_tick(book.best_ask - tick, tick, mode="down")
                bid = min(bid, max_passive)
            if 0.05 <= bid <= 0.92:
                desired[side] = bid

        orders_to_place: list[OrderIntent] = []
        cancel_sides: list[Side] = []

        # Allocate remaining budget cleanly across sides without double-committing cash
        spent_plus_kept = ctx.position.total_spent
        resting_by_side = {o.side: o for o in ctx.resting_orders}

        for side in (Side.UP, Side.DOWN):
            existing = resting_by_side.get(side)
            target_bid = desired.get(side)
            if target_bid is None:
                if existing is not None:
                    cancel_sides.append(side)
                continue
            if existing is not None and abs(existing.price - target_bid) < self.requote_threshold:
                spent_plus_kept += existing.notional
                continue
            if existing is not None:
                cancel_sides.append(side)

        budget_left = ctx.max_per_window_usd - spent_plus_kept
        for side in (Side.UP, Side.DOWN):
            target_bid = desired.get(side)
            if target_bid is None:
                continue
            existing = resting_by_side.get(side)
            if existing is not None and side not in cancel_sides:
                continue
            if budget_left < min_shares * target_bid:
                continue
            # Aim for ~5 shares or split remaining budget evenly
            clip_usd = min(budget_left, max(min_shares * target_bid, ctx.max_per_window_usd * 0.45))
            shares = max(min_shares, round(clip_usd / target_bid, 2))
            if shares * target_bid > budget_left:
                shares = round(budget_left / target_bid, 2)
            if shares < min_shares:
                continue
            budget_left -= shares * target_bid
            orders_to_place.append(
                OrderIntent(
                    strategy_name=self.name,
                    side=side,
                    order_type=OrderType.MAKER_LIMIT,
                    price=target_bid,
                    shares=shares,
                    reason=f"maker_fv={fair_up if side == Side.UP else fair_down:.3f}",
                )
            )

        return StrategyDecision(orders_to_place=orders_to_place, cancel_sides=cancel_sides)
