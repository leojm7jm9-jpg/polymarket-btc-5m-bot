"""Strategy 4 (v0.4): Pure-Maker Zero-Fee Gabagool Pair-Cost Hedging (gabagool_maker)."""

from __future__ import annotations

from poly_btc5m.fees import taker_fee_per_share
from poly_btc5m.models import OrderIntent, OrderType, Side, round_to_tick
from poly_btc5m.strategies.base import BaseStrategy, StrategyContext, StrategyDecision


class GabagoolMakerStrategy(BaseStrategy):
    """Zero-fee maker-first pair hedging in choppy regimes with aggressive bail-out protection."""

    name = "gabagool_maker"

    def __init__(
        self,
        min_entry_bid: float = 0.30,
        max_entry_bid: float = 0.44,
        max_chop_delta_pct: float = 0.0015,
        target_pair_cost: float = 0.96,
        bailout_max_pair_cost: float = 1.12,
        bailout_after_sec: float = 75.0,
        bailout_remaining_sec: float = 110.0,
        emergency_taker_remaining_sec: float = 45.0,
        open_warmup_sec: float = 20.0,
        entry_cutoff_elapsed_sec: float = 150.0,
        final_cooldown_sec: float = 15.0,
    ) -> None:
        self.min_entry_bid = min_entry_bid
        self.max_entry_bid = max_entry_bid
        self.max_chop_delta_pct = max_chop_delta_pct
        self.target_pair_cost = target_pair_cost
        self.bailout_max_pair_cost = bailout_max_pair_cost
        self.bailout_after_sec = bailout_after_sec
        self.bailout_remaining_sec = bailout_remaining_sec
        self.emergency_taker_remaining_sec = emergency_taker_remaining_sec
        self.open_warmup_sec = open_warmup_sec
        self.entry_cutoff_elapsed_sec = entry_cutoff_elapsed_sec
        self.final_cooldown_sec = final_cooldown_sec
        self._leg1_filled_ts: dict[str, float] = {}

    def evaluate(self, ctx: StrategyContext) -> StrategyDecision:
        elapsed = ctx.window.elapsed_seconds(ctx.now)
        remaining = ctx.window.remaining_seconds(ctx.now)
        if remaining <= self.final_cooldown_sec:
            if ctx.resting_orders:
                return StrategyDecision(cancel_sides=[Side.UP, Side.DOWN])
            return StrategyDecision()

        pos = ctx.position
        tick = ctx.window.tick_size
        min_shares = max(ctx.min_order_shares, ctx.window.order_min_size)
        max_pair_shares = round(ctx.max_per_window_usd * 0.94, 2)
        pending_notional = sum(o.notional for o in ctx.resting_orders)
        budget_left = ctx.max_per_window_usd - pos.total_spent - pending_notional

        # Completed hedged pair -> lock profit and stay flat for remainder of window
        if min(pos.up_shares, pos.down_shares) >= min_shares:
            if ctx.resting_orders:
                return StrategyDecision(cancel_sides=[Side.UP, Side.DOWN])
            return StrategyDecision()

        # Case A: Unhedged Leg 1 filled -> hedge opposite side immediately
        if pos.up_shares > pos.down_shares + 1e-6:
            self._leg1_filled_ts.setdefault(ctx.window.slug, ctx.now)
            return self._hedge_leg(
                ctx,
                Side.DOWN,
                pos.up_shares - pos.down_shares,
                pos.avg_up_price or 0.42,
                budget_left,
                min_shares,
            )
        if pos.down_shares > pos.up_shares + 1e-6:
            self._leg1_filled_ts.setdefault(ctx.window.slug, ctx.now)
            return self._hedge_leg(
                ctx,
                Side.UP,
                pos.down_shares - pos.up_shares,
                pos.avg_down_price or 0.42,
                budget_left,
                min_shares,
            )

        # Case B: Flat -> rest a 0%-fee maker bid on the cheaper dip side ONLY during choppy regime
        if elapsed < self.open_warmup_sec or elapsed > self.entry_cutoff_elapsed_sec:
            if ctx.resting_orders:
                return StrategyDecision(cancel_sides=[Side.UP, Side.DOWN])
            return StrategyDecision()

        if abs(ctx.btc.delta_pct) > self.max_chop_delta_pct:
            # Trending market: cancel resting Leg 1 bids so we don't catch a falling knife
            if ctx.resting_orders:
                return StrategyDecision(cancel_sides=[Side.UP, Side.DOWN])
            return StrategyDecision()

        candidates: list[tuple[float, Side]] = []
        for side, book in ((Side.UP, ctx.up_book), (Side.DOWN, ctx.down_book)):
            if book.best_ask is None:
                continue
            bid_px = round_to_tick(book.best_ask - tick, tick, mode="down")
            if self.min_entry_bid <= bid_px <= self.max_entry_bid:
                candidates.append((bid_px, side))

        if not candidates:
            if ctx.resting_orders:
                return StrategyDecision(cancel_sides=[Side.UP, Side.DOWN])
            return StrategyDecision()

        candidates.sort(key=lambda x: x[0])
        bid_px, dip_side = candidates[0]
        resting_by_side = {o.side: o for o in ctx.resting_orders}

        cancel_sides: list[Side] = []
        if dip_side.opposite in resting_by_side:
            cancel_sides.append(dip_side.opposite)
        existing_same = resting_by_side.get(dip_side)
        if existing_same is not None:
            if abs(existing_same.price - bid_px) < tick * 1.5:
                return StrategyDecision(cancel_sides=cancel_sides)
            cancel_sides.append(dip_side)

        effective_budget = ctx.max_per_window_usd - pos.total_spent
        leg_budget = effective_budget * 0.45
        shares = min(max_pair_shares, max(min_shares, round(leg_budget / bid_px, 2)))
        if shares * bid_px > effective_budget or shares < min_shares:
            return StrategyDecision(cancel_sides=cancel_sides)

        return StrategyDecision(
            cancel_sides=cancel_sides,
            orders_to_place=[
                OrderIntent(
                    strategy_name=self.name,
                    side=dip_side,
                    order_type=OrderType.MAKER_LIMIT,
                    price=bid_px,
                    shares=shares,
                    reason=f"maker_dip_leg1={bid_px:.3f}",
                )
            ],
        )

    def _hedge_leg(
        self,
        ctx: StrategyContext,
        hedge_side: Side,
        needed_shares: float,
        leg1_avg: float,
        budget_left: float,
        min_shares: float,
    ) -> StrategyDecision:
        book = ctx.up_book if hedge_side == Side.UP else ctx.down_book
        tick = ctx.window.tick_size
        best_ask = book.best_ask
        shares = max(min_shares, round(needed_shares, 2))

        cancel_sides: list[Side] = []
        if any(o.side == hedge_side.opposite for o in ctx.resting_orders):
            cancel_sides.append(hedge_side.opposite)

        existing = [o for o in ctx.resting_orders if o.side == hedge_side]
        effective_budget = budget_left + sum(o.notional for o in ctx.resting_orders)
        if effective_budget < 0.5:
            return StrategyDecision(cancel_sides=cancel_sides)

        leg1_ts = self._leg1_filled_ts.get(ctx.window.slug, ctx.now)
        remaining = ctx.window.remaining_seconds(ctx.now)
        in_bailout = (ctx.now - leg1_ts) >= self.bailout_after_sec or remaining <= self.bailout_remaining_sec
        cap = self.bailout_max_pair_cost if in_bailout else self.target_pair_cost

        # If ask meets our target (or bail-out cap / emergency close) after taker fee, take immediately
        if best_ask is not None:
            fee_ps = taker_fee_per_share(best_ask, ctx.window.fee_schedule)
            projected = leg1_avg + best_ask + fee_ps
            force_emergency = remaining <= self.emergency_taker_remaining_sec and best_ask <= 0.95
            if projected <= cap or force_emergency:
                unit = best_ask + fee_ps
                take_shares = shares if shares * unit <= effective_budget else round(effective_budget / unit, 2)
                if take_shares >= min_shares:
                    if existing:
                        cancel_sides.append(hedge_side)
                    tag = "gm_bailout_take" if in_bailout else "gm_hedge_take"
                    return StrategyDecision(
                        cancel_sides=cancel_sides,
                        orders_to_place=[
                            OrderIntent(
                                strategy_name=self.name,
                                side=hedge_side,
                                order_type=OrderType.TAKER_IOC,
                                price=round_to_tick(best_ask, tick),
                                shares=take_shares,
                                reason=f"{tag}={projected:.3f}",
                            )
                        ],
                    )

        # Otherwise rest 0%-fee maker bid targeting `cap - leg1_avg` (~$0.38 profit/round at 0.96!)
        target_bid = round_to_tick(cap - leg1_avg, tick, mode="down")
        if best_ask is not None:
            target_bid = min(target_bid, round_to_tick(best_ask - tick, tick, mode="down"))
        if target_bid < 0.02 or target_bid > 0.96:
            return StrategyDecision(cancel_sides=cancel_sides)

        if existing and abs(existing[0].price - target_bid) < tick * 0.5:
            return StrategyDecision(cancel_sides=cancel_sides)

        if shares * target_bid > effective_budget:
            shares = round(effective_budget / target_bid, 2)
        if shares < min_shares:
            return StrategyDecision(cancel_sides=cancel_sides)

        if existing:
            cancel_sides.append(hedge_side)
        tag = "gm_bailout_maker" if in_bailout else "gm_hedge_maker"
        return StrategyDecision(
            cancel_sides=cancel_sides,
            orders_to_place=[
                OrderIntent(
                    strategy_name=self.name,
                    side=hedge_side,
                    order_type=OrderType.MAKER_LIMIT,
                    price=target_bid,
                    shares=shares,
                    reason=f"{tag}={leg1_avg + target_bid:.3f}",
                )
            ],
        )
