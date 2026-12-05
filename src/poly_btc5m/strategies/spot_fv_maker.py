"""Strategy 4: Zero-Fee Passive Maker Variant of Spot Fair-Value (spot_fv_maker)."""

from __future__ import annotations

from poly_btc5m.models import OrderIntent, OrderType, Side, round_to_tick
from poly_btc5m.strategies.base import BaseStrategy, StrategyContext, StrategyDecision, estimate_up_probability


class SpotFairValueMakerStrategy(BaseStrategy):
    """Uses spot_fv direction & filters, but posts 0%-fee passive maker bids instead of paying taker fees."""

    name = "spot_fv_maker"

    def __init__(
        self,
        min_ask: float = 0.35,
        max_ask: float = 0.88,
        mid_zone_min_maker_edge: float = 0.030,
        high_zone_min_maker_edge: float = 0.020,
        mid_zone_min_delta_pct: float = 0.0008,
        cancel_edge_floor: float = 0.015,
        requote_threshold: float = 0.020,
        open_warmup_sec: float = 12.0,
        pull_quotes_sec: float = 15.0,
    ) -> None:
        self.min_ask = min_ask
        self.max_ask = max_ask
        self.mid_zone_min_maker_edge = mid_zone_min_maker_edge
        self.high_zone_min_maker_edge = high_zone_min_maker_edge
        self.mid_zone_min_delta_pct = mid_zone_min_delta_pct
        self.cancel_edge_floor = cancel_edge_floor
        self.requote_threshold = requote_threshold
        self.open_warmup_sec = open_warmup_sec
        self.pull_quotes_sec = pull_quotes_sec

    def evaluate(self, ctx: StrategyContext) -> StrategyDecision:
        elapsed = ctx.window.elapsed_seconds(ctx.now)
        remaining = ctx.window.remaining_seconds(ctx.now)
        if remaining <= self.pull_quotes_sec:
            if ctx.resting_orders:
                return StrategyDecision(cancel_sides=[Side.UP, Side.DOWN])
            return StrategyDecision()
        if elapsed < self.open_warmup_sec:
            return StrategyDecision()

        fair_up = estimate_up_probability(ctx.btc, ctx.window, ctx.now)
        fair_down = 1.0 - fair_up
        abs_delta_pct = abs(ctx.btc.delta_pct)
        tick = ctx.window.tick_size

        # Find best passive buy candidate on the favored side
        best_candidate: tuple[float, Side, float] | None = None
        for side, fair_p, book in (
            (Side.UP, fair_up, ctx.up_book),
            (Side.DOWN, fair_down, ctx.down_book),
        ):
            best_ask = book.best_ask
            if best_ask is None or best_ask < self.min_ask - 1e-9 or best_ask > self.max_ask + 1e-9:
                continue
            in_mid = best_ask <= 0.65 + 1e-9
            if in_mid and abs_delta_pct < self.mid_zone_min_delta_pct:
                continue
            req_edge = self.mid_zone_min_maker_edge if in_mid else self.high_zone_min_maker_edge
            passive_cap = round_to_tick(best_ask - tick, tick, mode="down")
            fv_cap = round_to_tick(fair_p - req_edge, tick, mode="down")
            bid_px = min(passive_cap, fv_cap)
            if bid_px < self.min_ask - tick or bid_px >= best_ask - 1e-9:
                continue
            edge = fair_p - bid_px
            if edge >= req_edge:
                if best_candidate is None or edge > best_candidate[0]:
                    best_candidate = (edge, side, bid_px)

        cancel_sides: list[Side] = []
        resting_by_side = {o.side: o for o in ctx.resting_orders}

        # Cancel stale or adverse-selection-exposed resting quotes first
        for side, existing in resting_by_side.items():
            fair_p = fair_up if side == Side.UP else fair_down
            if fair_p < existing.price + self.cancel_edge_floor:
                cancel_sides.append(side)
                continue
            if best_candidate is None or best_candidate[1] != side:
                cancel_sides.append(side)
                continue
            if abs(existing.price - best_candidate[2]) >= self.requote_threshold:
                cancel_sides.append(side)

        if best_candidate is None:
            return StrategyDecision(cancel_sides=cancel_sides)

        edge, target_side, bid_px = best_candidate
        existing_same = resting_by_side.get(target_side)
        if existing_same is not None and target_side not in cancel_sides:
            # Current quote is still valid and close enough
            return StrategyDecision(cancel_sides=cancel_sides)

        # Compute remaining budget after cancelling invalidated resting orders
        kept_pending = sum(
            o.notional for s, o in resting_by_side.items() if s not in cancel_sides
        )
        budget_left = ctx.max_per_window_usd - ctx.position.total_spent - kept_pending
        min_shares = max(ctx.min_order_shares, ctx.window.order_min_size)
        if budget_left < min_shares * bid_px:
            return StrategyDecision(cancel_sides=cancel_sides)

        clip_usd = min(budget_left, ctx.max_per_window_usd * 0.55)
        shares = max(min_shares, round(clip_usd / bid_px, 2))
        if shares * bid_px > budget_left:
            shares = round(budget_left / bid_px, 2)
        if shares < min_shares:
            return StrategyDecision(cancel_sides=cancel_sides)

        return StrategyDecision(
            cancel_sides=cancel_sides,
            orders_to_place=[
                OrderIntent(
                    strategy_name=self.name,
                    side=target_side,
                    order_type=OrderType.MAKER_LIMIT,
                    price=bid_px,
                    shares=shares,
                    reason=f"fv_maker_edge={edge:.3f}",
                )
            ],
        )
