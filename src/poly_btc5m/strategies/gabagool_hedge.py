"""Strategy 2 (v0.3): Gabagool Strict 1:1 Pair-Cost Hedging with 90s Bail-Out."""

from __future__ import annotations

from poly_btc5m.fees import taker_fee_per_share
from poly_btc5m.models import OrderIntent, OrderType, Side, round_to_tick
from poly_btc5m.strategies.base import BaseStrategy, StrategyContext, StrategyDecision


class GabagoolHedgeStrategy(BaseStrategy):
    """Accumulates cheap Leg 1 capped to guarantee 1:1 Leg 2 affordability, plus 90s bail-out."""

    name = "gabagool_hedge"

    def __init__(
        self,
        min_entry_ask: float = 0.22,
        entry_ask_threshold: float = 0.46,
        max_pair_cost: float = 0.985,
        bailout_max_pair_cost: float = 1.01,
        bailout_after_sec: float = 90.0,
        bailout_remaining_sec: float = 120.0,
        entry_cutoff_elapsed_sec: float = 190.0,
        final_cooldown_sec: float = 15.0,
        max_pairs_per_window: int = 1,
    ) -> None:
        self.min_entry_ask = min_entry_ask
        self.entry_ask_threshold = entry_ask_threshold
        self.max_pair_cost = max_pair_cost
        self.bailout_max_pair_cost = bailout_max_pair_cost
        self.bailout_after_sec = bailout_after_sec
        self.bailout_remaining_sec = bailout_remaining_sec
        self.entry_cutoff_elapsed_sec = entry_cutoff_elapsed_sec
        self.final_cooldown_sec = final_cooldown_sec
        self.max_pairs_per_window = max_pairs_per_window
        self._leg1_entry_ts: dict[str, float] = {}

    def evaluate(self, ctx: StrategyContext) -> StrategyDecision:
        remaining = ctx.window.remaining_seconds(ctx.now)
        elapsed = ctx.window.elapsed_seconds(ctx.now)
        if remaining <= self.final_cooldown_sec:
            if ctx.resting_orders:
                return StrategyDecision(cancel_sides=[Side.UP, Side.DOWN])
            return StrategyDecision()

        pos = ctx.position
        min_shares = max(ctx.min_order_shares, ctx.window.order_min_size)
        pending_notional = sum(o.notional for o in ctx.resting_orders)
        budget_left = ctx.max_per_window_usd - pos.total_spent - pending_notional
        # Strict 1:1 ceiling: on a $10 window cap, <= 9.4 shares ensures Leg 2 is always affordable
        max_pair_shares = round(ctx.max_per_window_usd * 0.94, 2)

        up_ask = ctx.up_book.best_ask
        down_ask = ctx.down_book.best_ask

        # Case A: Instant two-sided arbitrage if both asks combined + fees <= max_pair_cost
        if (
            pos.up_shares < 1e-9
            and pos.down_shares < 1e-9
            and up_ask is not None
            and down_ask is not None
        ):
            total_ask_cost = (
                up_ask
                + down_ask
                + taker_fee_per_share(up_ask, ctx.window.fee_schedule)
                + taker_fee_per_share(down_ask, ctx.window.fee_schedule)
            )
            if total_ask_cost <= self.max_pair_cost and budget_left >= min_shares * total_ask_cost:
                shares = min(max_pair_shares, max(min_shares, round((budget_left * 0.9) / total_ask_cost, 2)))
                if shares >= min_shares:
                    return StrategyDecision(
                        orders_to_place=[
                            OrderIntent(
                                strategy_name=self.name,
                                side=Side.UP,
                                order_type=OrderType.TAKER_IOC,
                                price=round_to_tick(up_ask, ctx.window.tick_size),
                                shares=shares,
                                reason=f"instant_arb_pair={total_ask_cost:.3f}",
                            ),
                            OrderIntent(
                                strategy_name=self.name,
                                side=Side.DOWN,
                                order_type=OrderType.TAKER_IOC,
                                price=round_to_tick(down_ask, ctx.window.tick_size),
                                shares=shares,
                                reason=f"instant_arb_pair={total_ask_cost:.3f}",
                            ),
                        ]
                    )

        # Case B: Unhedged leg exists -> hedge opposite side (with 90s bail-out safety valve)
        if pos.up_shares > pos.down_shares + 1e-6:
            return self._hedge_leg(
                ctx, Side.DOWN, pos.up_shares - pos.down_shares, pos.avg_up_price or 0.5, budget_left, min_shares
            )
        if pos.down_shares > pos.up_shares + 1e-6:
            return self._hedge_leg(
                ctx, Side.UP, pos.down_shares - pos.up_shares, pos.avg_down_price or 0.5, budget_left, min_shares
            )

        # Case C: Flat or already balanced -> never reopen once target pair count is locked
        paired = min(pos.up_shares, pos.down_shares)
        if paired >= min_shares and self.max_pairs_per_window <= 1:
            return StrategyDecision()
        if budget_left < min_shares * 1.05 or max_pair_shares < min_shares:
            return StrategyDecision()

        if elapsed <= self.entry_cutoff_elapsed_sec and pos.total_spent < ctx.max_per_window_usd * 0.45:
            leg_budget = min(budget_left * 0.45, ctx.max_per_window_usd * 0.45)
            dips: list[tuple[float, Side]] = []
            if up_ask is not None and self.min_entry_ask <= up_ask <= self.entry_ask_threshold:
                dips.append((up_ask, Side.UP))
            if down_ask is not None and self.min_entry_ask <= down_ask <= self.entry_ask_threshold:
                dips.append((down_ask, Side.DOWN))

            if dips:
                dips.sort(key=lambda x: x[0])
                best_px, dip_side = dips[0]
                fee_ps = taker_fee_per_share(best_px, ctx.window.fee_schedule)
                unit = best_px + fee_ps
                raw_shares = round(leg_budget / unit, 2)
                shares = min(max_pair_shares, max(min_shares, raw_shares))
                if shares * unit <= budget_left and shares >= min_shares:
                    self._leg1_entry_ts.setdefault(ctx.window.slug, ctx.now)
                    return StrategyDecision(
                        orders_to_place=[
                            OrderIntent(
                                strategy_name=self.name,
                                side=dip_side,
                                order_type=OrderType.TAKER_IOC,
                                price=round_to_tick(best_px, ctx.window.tick_size),
                                shares=shares,
                                reason=f"dip_leg1_ask={best_px:.3f}",
                            )
                        ]
                    )

        return StrategyDecision()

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
        best_ask = book.best_ask
        shares = max(min_shares, round(needed_shares, 2))
        if shares <= 0:
            return StrategyDecision()

        # Reclaim resting notional on this side because we cancel before replacing
        existing = [o for o in ctx.resting_orders if o.side == hedge_side]
        effective_budget = budget_left + sum(o.notional for o in existing)
        if effective_budget < 0.5:
            return StrategyDecision()

        leg1_ts = self._leg1_entry_ts.get(ctx.window.slug, float(ctx.window.window_start_ts))
        remaining = ctx.window.remaining_seconds(ctx.now)
        in_bailout = (ctx.now - leg1_ts) >= self.bailout_after_sec or remaining <= self.bailout_remaining_sec
        target_pair_cap = self.bailout_max_pair_cost if in_bailout else self.max_pair_cost

        # Take immediately if ask locks target pair cost (or bail-out scratch) after taker fee
        if best_ask is not None:
            fee_ps = taker_fee_per_share(best_ask, ctx.window.fee_schedule)
            projected_pair = leg1_avg + best_ask + fee_ps
            if projected_pair <= target_pair_cap:
                unit = best_ask + fee_ps
                take_shares = shares if shares * unit <= effective_budget else round(effective_budget / unit, 2)
                if take_shares >= min_shares:
                    tag = "bailout_take" if in_bailout else "hedge_take"
                    return StrategyDecision(
                        cancel_sides=[hedge_side] if existing else [],
                        orders_to_place=[
                            OrderIntent(
                                strategy_name=self.name,
                                side=hedge_side,
                                order_type=OrderType.TAKER_IOC,
                                price=round_to_tick(best_ask, ctx.window.tick_size),
                                shares=take_shares,
                                reason=f"{tag}_pair={projected_pair:.3f}",
                            )
                        ],
                    )

        # Otherwise rest a 0%-fee maker bid capped at target pair cost minus leg1 average
        target_bid = round_to_tick(target_pair_cap - leg1_avg, ctx.window.tick_size, mode="down")
        if best_ask is not None:
            target_bid = min(
                target_bid,
                round_to_tick(best_ask - ctx.window.tick_size, ctx.window.tick_size, mode="down"),
            )
        if target_bid < 0.02 or target_bid > 0.96:
            return StrategyDecision()

        if existing and abs(existing[0].price - target_bid) < ctx.window.tick_size * 0.5:
            return StrategyDecision()

        if shares * target_bid > effective_budget:
            shares = round(effective_budget / target_bid, 2)
        if shares < min_shares:
            return StrategyDecision()

        tag = "bailout_maker" if in_bailout else "hedge_maker"
        return StrategyDecision(
            cancel_sides=[hedge_side] if existing else [],
            orders_to_place=[
                OrderIntent(
                    strategy_name=self.name,
                    side=hedge_side,
                    order_type=OrderType.MAKER_LIMIT,
                    price=target_bid,
                    shares=shares,
                    reason=f"{tag}_target={leg1_avg + target_bid:.3f}",
                )
            ],
        )
