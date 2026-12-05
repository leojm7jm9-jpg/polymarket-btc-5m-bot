"""Risk management and order validation guardrails."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from poly_btc5m.config import BotConfig
from poly_btc5m.fees import calculate_fee
from poly_btc5m.models import (
    MarketWindow,
    OrderIntent,
    OrderType,
    RestingOrder,
    StrategyState,
    round_to_tick,
)


@dataclass(frozen=True)
class RiskDecision:
    """Result of validating an OrderIntent against bankroll and exposure limits."""

    approved: bool
    reason: str
    sanitized_intent: OrderIntent | None = None


class RiskManager:
    """Enforces bankroll, per-window exposure, daily loss kill-switch, and tick/size rules."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config

    def refresh_utc_day(self, state: StrategyState, now: float) -> None:
        """Reset daily loss tracking when UTC date rolls over."""
        day = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
        if state.daily_utc_day != day:
            state.daily_utc_day = day
            state.daily_realized_pnl = 0.0
            if state.halted and "daily_loss_limit" in state.halt_reason:
                state.halted = False
                state.halt_reason = ""

    def check_kill_switch(self, state: StrategyState, now: float) -> bool:
        """Trigger halt if daily realized PnL hits -daily_loss_limit_usd."""
        self.refresh_utc_day(state, now)
        if state.daily_realized_pnl <= -abs(self.config.daily_loss_limit_usd):
            state.halted = True
            state.halt_reason = (
                f"daily_loss_limit ({state.daily_realized_pnl:.2f} <= -{self.config.daily_loss_limit_usd:.2f})"
            )
            return True
        return state.halted

    def validate_order(
        self,
        intent: OrderIntent,
        state: StrategyState,
        window: MarketWindow,
        resting_orders: list[RestingOrder],
        now: float,
    ) -> RiskDecision:
        """Validate and normalize an OrderIntent against all guardrails."""
        if self.check_kill_switch(state, now):
            return RiskDecision(approved=False, reason=f"halted: {state.halt_reason}")

        price = round_to_tick(intent.price, window.tick_size, mode="nearest")
        min_shares = max(self.config.min_order_shares, window.order_min_size)
        shares = round(intent.shares, 2)
        if shares < min_shares:
            return RiskDecision(
                approved=False,
                reason=f"below_min_shares ({shares} < {min_shares})",
            )

        is_maker = intent.order_type == OrderType.MAKER_LIMIT
        est_fee = calculate_fee(shares, price, is_maker=is_maker, schedule=window.fee_schedule)
        new_cash_needed = shares * price + est_fee

        # Reserve cash already committed to open resting orders
        pending_notional = sum(o.notional for o in resting_orders)
        available_cash = state.cash_balance - pending_notional
        if new_cash_needed > available_cash + 1e-6:
            return RiskDecision(
                approved=False,
                reason=f"insufficient_cash (need {new_cash_needed:.2f}, avail {available_cash:.2f})",
            )

        pos = state.position_for(window.slug)
        window_committed = pos.total_spent + pending_notional + new_cash_needed
        if window_committed > self.config.max_per_window_usd + 1e-6:
            return RiskDecision(
                approved=False,
                reason=(
                    f"window_cap_exceeded ({window_committed:.2f} > "
                    f"{self.config.max_per_window_usd:.2f})"
                ),
            )

        sanitized = OrderIntent(
            strategy_name=intent.strategy_name,
            side=intent.side,
            order_type=intent.order_type,
            price=price,
            shares=shares,
            reason=intent.reason,
            min_exec_price=intent.min_exec_price,
        )
        return RiskDecision(approved=True, reason="ok", sanitized_intent=sanitized)
