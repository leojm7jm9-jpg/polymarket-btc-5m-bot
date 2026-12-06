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

    def is_compounding(self, strategy_name: str) -> bool:
        return strategy_name in self.config.compounding_rules

    def effective_max_per_window_usd(self, strategy_name: str, state: StrategyState) -> float:
        rule = self.config.compounding_rules.get(strategy_name)
        if rule is None:
            return self.config.max_per_window_usd
        scaled = state.current_equity * rule.equity_pct
        return round(min(rule.max_window_usd, max(rule.min_window_usd, scaled)), 2)

    def _risk_scale(self, state: StrategyState) -> float:
        rule = self.config.compounding_rules.get(state.name)
        if rule is None:
            return 1.0
        ref_cap = max(1.0, state.initial_bankroll * rule.equity_pct)
        eff_cap = self.effective_max_per_window_usd(state.name, state)
        return max(0.5, eff_cap / ref_cap)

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
        """Trigger halt if daily realized PnL hits -daily_loss_limit_usd (scaled for compounding)."""
        self.refresh_utc_day(state, now)
        hard_limit = abs(self.config.daily_loss_limit_usd) * self._risk_scale(state)
        if state.daily_realized_pnl <= -hard_limit:
            state.halted = True
            state.halt_reason = (
                f"daily_loss_limit ({state.daily_realized_pnl:.2f} <= -{hard_limit:.2f})"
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
        if intent.action == "SELL":
            pos = state.position_for(window.slug)
            held = pos.up_shares if intent.side.value == "UP" else pos.down_shares
            if held <= 1e-9:
                return RiskDecision(approved=False, reason="no_position_to_sell")

            price = round_to_tick(intent.price, window.tick_size, mode="nearest")
            shares = round(min(intent.shares, held), 2)
            if shares < 0.01:
                return RiskDecision(approved=False, reason=f"below_min_sell_shares ({shares})")

            min_shares = max(self.config.min_order_shares, window.order_min_size)
            if (held - shares) > 0.01 and shares < min_shares:
                return RiskDecision(
                    approved=False,
                    reason=f"below_min_shares ({shares} < {min_shares})",
                )

            sanitized = OrderIntent(
                strategy_name=intent.strategy_name,
                side=intent.side,
                order_type=intent.order_type,
                price=price,
                shares=shares,
                reason=intent.reason,
                min_exec_price=intent.min_exec_price,
                action="SELL",
            )
            return RiskDecision(approved=True, reason="ok", sanitized_intent=sanitized)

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
        window_cap = self.effective_max_per_window_usd(intent.strategy_name, state)
        window_committed = pos.total_spent + pending_notional + new_cash_needed
        if window_committed > window_cap + 1e-6:
            return RiskDecision(
                approved=False,
                reason=(
                    f"window_cap_exceeded ({window_committed:.2f} > "
                    f"{window_cap:.2f})"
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
            action="BUY",
        )
        return RiskDecision(approved=True, reason="ok", sanitized_intent=sanitized)
