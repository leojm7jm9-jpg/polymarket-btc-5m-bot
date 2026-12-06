"""Strict paper-trading execution engine for side-by-side strategy evaluation."""

from __future__ import annotations

import uuid

from poly_btc5m.fees import calculate_fee
from poly_btc5m.models import (
    Fill,
    MarketWindow,
    OrderBook,
    OrderIntent,
    OrderType,
    RestingOrder,
    Side,
    StrategyState,
)
from poly_btc5m.risk import RiskManager
from poly_btc5m.storage import TradeStore


class PaperExecutionEngine:
    """Simulates multi-strategy order execution with strict book-depth & maker fill rules."""

    def __init__(
        self,
        states: dict[str, StrategyState],
        risk: RiskManager,
        store: TradeStore,
        taker_slippage_ticks: int = 0,
        sim_latency_ms: float = 0.0,
    ) -> None:
        self.states = states
        self.risk = risk
        self.store = store
        self.taker_slippage_ticks = max(0, int(taker_slippage_ticks))
        self.sim_latency_ms = max(0.0, float(sim_latency_ms))
        self.resting_orders: dict[str, list[RestingOrder]] = {name: [] for name in states}
        self.recent_events: list[str] = []
        self.last_order_status: str | None = None

    def _log_event(self, msg: str) -> None:
        self.recent_events.append(msg)
        if len(self.recent_events) > 30:
            self.recent_events = self.recent_events[-30:]

    def get_resting(self, strategy_name: str, window_slug: str | None = None) -> list[RestingOrder]:
        orders = self.resting_orders.get(strategy_name, [])
        if window_slug is None:
            return list(orders)
        return [o for o in orders if o.window_slug == window_slug]

    def cancel_side(self, strategy_name: str, window_slug: str, side: Side, now: float) -> int:
        """Cancel all resting orders for a strategy on a given side."""
        orders = self.resting_orders.get(strategy_name, [])
        kept: list[RestingOrder] = []
        cancelled = 0
        for o in orders:
            if o.window_slug == window_slug and o.side == side:
                cancelled += 1
                self.store.update_order_status(o.order_id, "CANCELLED", now)
            else:
                kept.append(o)
        self.resting_orders[strategy_name] = kept
        return cancelled

    def cancel_all_for_window(self, window_slug: str, now: float) -> None:
        for name, orders in self.resting_orders.items():
            kept: list[RestingOrder] = []
            for o in orders:
                if o.window_slug == window_slug:
                    self.store.update_order_status(o.order_id, "CANCELLED", now)
                else:
                    kept.append(o)
            self.resting_orders[name] = kept

    def submit_order(
        self,
        intent: OrderIntent,
        window: MarketWindow,
        up_book: OrderBook,
        down_book: OrderBook,
        now: float,
    ) -> Fill | RestingOrder | None:
        """Validate and execute a taker IOC or post a passive maker limit order."""
        self.last_order_status = None
        state = self.states[intent.strategy_name]
        resting = self.get_resting(intent.strategy_name, window.slug)
        decision = self.risk.validate_order(intent, state, window, resting, now)
        if not decision.approved or decision.sanitized_intent is None:
            reason_code = decision.reason.split(" ", 1)[0] if decision.reason else "rejected"
            self.last_order_status = f"RISK_REJECTED:{reason_code}"
            return None

        clean = decision.sanitized_intent
        book = up_book if clean.side == Side.UP else down_book
        order_id = uuid.uuid4().hex[:12]

        if clean.order_type == OrderType.TAKER_IOC:
            return self._execute_taker_ioc(order_id, clean, state, window, book, now)
        return self._post_maker_limit(order_id, clean, window, book, now)

    def _execute_taker_ioc(
        self,
        order_id: str,
        intent: OrderIntent,
        state: StrategyState,
        window: MarketWindow,
        book: OrderBook,
        now: float,
    ) -> Fill | None:
        """Consume actual sorted ask levels up to intent.shares & intent.price ceiling."""
        if intent.action == "SELL":
            return self._execute_taker_sell_ioc(order_id, intent, state, window, book, now)

        if (
            intent.min_exec_price is not None
            and book.best_ask is not None
            and book.best_ask < intent.min_exec_price - 1e-9
        ):
            self.last_order_status = "CANCELLED_FALLING_KNIFE"
            self.store.record_order(
                order_id=order_id,
                strategy_name=intent.strategy_name,
                window_slug=window.slug,
                side=intent.side,
                order_type=intent.order_type,
                price=book.best_ask,
                shares=intent.shares,
                status="CANCELLED_FALLING_KNIFE",
                created_at=now,
                reason=intent.reason,
            )
            self._log_event(
                f"[GUARD] Falling knife skipped {intent.strategy_name} {intent.side.value} @ {book.best_ask:.3f} < {intent.min_exec_price:.3f}"
            )
            return None

        eligible_levels = [lvl for lvl in book.asks if lvl.price <= intent.price + 1e-9]
        if not eligible_levels:
            self.last_order_status = "UNFILLED_IOC"
            self.store.record_order(
                order_id=order_id,
                strategy_name=intent.strategy_name,
                window_slug=window.slug,
                side=intent.side,
                order_type=intent.order_type,
                price=intent.price,
                shares=intent.shares,
                status="UNFILLED_IOC",
                created_at=now,
                reason=intent.reason,
            )
            return None

        remaining = intent.shares
        filled = 0.0
        notional = 0.0
        for lvl in eligible_levels:
            take = min(remaining, lvl.size)
            if take <= 0:
                continue
            filled += take
            notional += take * lvl.price
            remaining -= take
            if remaining <= 1e-9:
                break

        min_shares = max(self.risk.config.min_order_shares, window.order_min_size)
        if filled < min_shares:
            self.last_order_status = "PARTIAL_BELOW_MIN"
            self.store.record_order(
                order_id=order_id,
                strategy_name=intent.strategy_name,
                window_slug=window.slug,
                side=intent.side,
                order_type=intent.order_type,
                price=intent.price,
                shares=intent.shares,
                status="PARTIAL_BELOW_MIN",
                created_at=now,
                reason=intent.reason,
            )
            return None

        vwap = notional / filled
        slip = self.taker_slippage_ticks * window.tick_size
        fill_price = min(0.99, round(vwap + slip, 6))
        if fill_price > intent.price + 1e-9:
            self.last_order_status = "UNFILLED_SLIPPED"
            self.store.record_order(
                order_id=order_id,
                strategy_name=intent.strategy_name,
                window_slug=window.slug,
                side=intent.side,
                order_type=intent.order_type,
                price=fill_price,
                shares=intent.shares,
                status="UNFILLED_SLIPPED",
                created_at=now,
                reason=intent.reason,
            )
            return None

        fee_ps = calculate_fee(1.0, fill_price, is_maker=False, schedule=window.fee_schedule)
        window_cap = self.risk.effective_max_per_window_usd(intent.strategy_name, state)
        budget_left = window_cap - state.position_for(window.slug).total_spent
        if filled * (fill_price + fee_ps) > budget_left + 1e-6:
            filled = round(budget_left / (fill_price + fee_ps), 2)
            if filled < min_shares:
                self.last_order_status = "UNFILLED_SLIPPED"
                self.store.record_order(
                    order_id=order_id,
                    strategy_name=intent.strategy_name,
                    window_slug=window.slug,
                    side=intent.side,
                    order_type=intent.order_type,
                    price=fill_price,
                    shares=intent.shares,
                    status="UNFILLED_SLIPPED",
                    created_at=now,
                    reason=intent.reason,
                )
                return None

        notional = filled * fill_price
        fee = calculate_fee(filled, fill_price, is_maker=False, schedule=window.fee_schedule)
        if notional + fee > state.cash_balance + 1e-6:
            self.last_order_status = "INSUFFICIENT_CASH"
            return None

        fill_reason = intent.reason
        if self.taker_slippage_ticks > 0 or self.sim_latency_ms > 0:
            sim_tag = f"sim={int(round(self.sim_latency_ms))}ms+{self.taker_slippage_ticks}t"
            fill_reason = f"{intent.reason}|{sim_tag}" if intent.reason else sim_tag

        self.last_order_status = "FILLED"
        self.store.record_order(
            order_id=order_id,
            strategy_name=intent.strategy_name,
            window_slug=window.slug,
            side=intent.side,
            order_type=intent.order_type,
            price=fill_price,
            shares=filled,
            status="FILLED",
            created_at=now,
            reason=fill_reason,
        )
        fill = Fill(
            fill_id=uuid.uuid4().hex[:12],
            order_id=order_id,
            strategy_name=intent.strategy_name,
            window_slug=window.slug,
            side=intent.side,
            order_type=intent.order_type,
            price=fill_price,
            shares=filled,
            fee=fee,
            is_maker=False,
            timestamp=now,
            reason=fill_reason,
        )
        self._apply_fill(state, fill)
        self._log_event(
            f"[TAKER] {intent.strategy_name} BUY {filled:.1f} {intent.side.value} @ {fill_price:.3f} (fee ${fee:.3f})"
        )
        return fill

    def _execute_taker_sell_ioc(
        self,
        order_id: str,
        intent: OrderIntent,
        state: StrategyState,
        window: MarketWindow,
        book: OrderBook,
        now: float,
    ) -> Fill | None:
        """Consume actual sorted bid levels down to intent.price floor with adverse slippage."""
        pos = state.position_for(window.slug)
        held = pos.up_shares if intent.side == Side.UP else pos.down_shares
        target_shares = round(min(intent.shares, held), 2)
        if target_shares <= 0.0:
            self.last_order_status = "NO_POSITION"
            return None

        eligible_levels = [lvl for lvl in book.bids if lvl.price >= intent.price - 1e-9]
        if not eligible_levels:
            self.last_order_status = "UNFILLED_IOC"
            self.store.record_order(
                order_id=order_id,
                strategy_name=intent.strategy_name,
                window_slug=window.slug,
                side=intent.side,
                order_type=intent.order_type,
                price=intent.price,
                shares=target_shares,
                status="UNFILLED_IOC",
                created_at=now,
                reason=intent.reason,
                action="SELL",
            )
            return None

        remaining = target_shares
        filled = 0.0
        notional = 0.0
        for lvl in eligible_levels:
            take = min(remaining, lvl.size)
            if take <= 0:
                continue
            filled += take
            notional += take * lvl.price
            remaining -= take
            if remaining <= 1e-9:
                break

        min_shares = max(self.risk.config.min_order_shares, window.order_min_size)
        if filled < min_shares and (held - filled) > 0.01:
            self.last_order_status = "PARTIAL_BELOW_MIN"
            self.store.record_order(
                order_id=order_id,
                strategy_name=intent.strategy_name,
                window_slug=window.slug,
                side=intent.side,
                order_type=intent.order_type,
                price=intent.price,
                shares=target_shares,
                status="PARTIAL_BELOW_MIN",
                created_at=now,
                reason=intent.reason,
                action="SELL",
            )
            return None

        if filled <= 0.0:
            self.last_order_status = "UNFILLED_IOC"
            return None

        vwap = notional / filled
        slip = self.taker_slippage_ticks * window.tick_size
        fill_price = max(0.01, round(vwap - slip, 6))
        if fill_price < intent.price - 1e-9:
            self.last_order_status = "UNFILLED_SLIPPED"
            self.store.record_order(
                order_id=order_id,
                strategy_name=intent.strategy_name,
                window_slug=window.slug,
                side=intent.side,
                order_type=intent.order_type,
                price=fill_price,
                shares=target_shares,
                status="UNFILLED_SLIPPED",
                created_at=now,
                reason=intent.reason,
                action="SELL",
            )
            return None

        filled = round(filled, 2)
        fee = calculate_fee(filled, fill_price, is_maker=False, schedule=window.fee_schedule)
        fill_reason = intent.reason
        if self.taker_slippage_ticks > 0 or self.sim_latency_ms > 0:
            sim_tag = f"sim={int(round(self.sim_latency_ms))}ms+{self.taker_slippage_ticks}t"
            fill_reason = f"{intent.reason}|{sim_tag}" if intent.reason else sim_tag

        self.last_order_status = "FILLED"
        self.store.record_order(
            order_id=order_id,
            strategy_name=intent.strategy_name,
            window_slug=window.slug,
            side=intent.side,
            order_type=intent.order_type,
            price=fill_price,
            shares=filled,
            status="FILLED",
            created_at=now,
            reason=fill_reason,
            action="SELL",
        )
        fill = Fill(
            fill_id=uuid.uuid4().hex[:12],
            order_id=order_id,
            strategy_name=intent.strategy_name,
            window_slug=window.slug,
            side=intent.side,
            order_type=intent.order_type,
            price=fill_price,
            shares=filled,
            fee=fee,
            is_maker=False,
            timestamp=now,
            reason=fill_reason,
            action="SELL",
        )
        self._apply_fill(state, fill)
        self._log_event(
            f"[TAKER SELL] {intent.strategy_name} SELL {filled:.1f} {intent.side.value} @ {fill_price:.3f} (fee ${fee:.3f})"
        )
        return fill

    def _post_maker_limit(
        self,
        order_id: str,
        intent: OrderIntent,
        window: MarketWindow,
        book: OrderBook,
        now: float,
    ) -> RestingOrder | None:
        """Strictly refuse passive maker orders that would cross the spread."""
        if book.best_ask is not None and intent.price >= book.best_ask - 1e-9:
            self.last_order_status = "REJECTED_WOULD_CROSS"
            self.store.record_order(
                order_id=order_id,
                strategy_name=intent.strategy_name,
                window_slug=window.slug,
                side=intent.side,
                order_type=intent.order_type,
                price=intent.price,
                shares=intent.shares,
                status="REJECTED_WOULD_CROSS",
                created_at=now,
                reason=intent.reason,
            )
            return None

        resting = RestingOrder(
            order_id=order_id,
            strategy_name=intent.strategy_name,
            window_slug=window.slug,
            side=intent.side,
            price=intent.price,
            shares=intent.shares,
            remaining_shares=intent.shares,
            created_at=now,
            reason=intent.reason,
            best_ask_at_place=book.best_ask,
        )
        self.resting_orders.setdefault(intent.strategy_name, []).append(resting)
        self.last_order_status = "OPEN"
        self.store.record_order(
            order_id=order_id,
            strategy_name=intent.strategy_name,
            window_slug=window.slug,
            side=intent.side,
            order_type=intent.order_type,
            price=intent.price,
            shares=intent.shares,
            status="OPEN",
            created_at=now,
            reason=intent.reason,
        )
        return resting

    @staticmethod
    def _trade_fills_buy_bid(
        order: RestingOrder,
        trades: list[tuple[float, float]] | list[tuple[float, str, float]],
    ) -> bool:
        """Check whether any trade print fills a resting BUY limit bid.

        Fills if price trades strictly below limit, or a SELL hits <= limit,
        or (for legacy 2-tuples without side) price <= limit.
        """
        for item in trades:
            if len(item) == 3:
                px, trade_side, ts = item
                side_upper = str(trade_side or "").upper()
            else:
                px, ts = item
                side_upper = ""
            if ts < order.created_at - 1e-6:
                continue
            if px < order.price - 1e-9:
                return True
            if px <= order.price + 1e-9 and side_upper in ("SELL", ""):
                return True
        return False

    def process_maker_fills(
        self,
        window: MarketWindow,
        up_book: OrderBook,
        down_book: OrderBook,
        up_trades: list[tuple[float, float]] | list[tuple[float, str, float]],
        down_trades: list[tuple[float, float]] | list[tuple[float, str, float]],
        now: float,
    ) -> list[Fill]:
        """Fill resting maker orders ONLY when best_ask <= order.price OR a qualifying trade-through prints."""
        fills: list[Fill] = []
        for strategy_name, orders in list(self.resting_orders.items()):
            state = self.states[strategy_name]
            still_open: list[RestingOrder] = []
            for order in orders:
                if order.window_slug != window.slug:
                    still_open.append(order)
                    continue

                book = up_book if order.side == Side.UP else down_book
                trades = up_trades if order.side == Side.UP else down_trades

                ask_crossed = book.best_ask is not None and book.best_ask <= order.price + 1e-9
                trade_through = self._trade_fills_buy_bid(order, trades)

                if not (ask_crossed or trade_through):
                    still_open.append(order)
                    continue

                fee = calculate_fee(
                    order.remaining_shares,
                    order.price,
                    is_maker=True,
                    schedule=window.fee_schedule,
                )
                total_needed = order.remaining_shares * order.price + fee
                if total_needed > state.cash_balance + 1e-6:
                    self.store.update_order_status(order.order_id, "CANCELLED_NO_CASH", now)
                    continue

                fill = Fill(
                    fill_id=uuid.uuid4().hex[:12],
                    order_id=order.order_id,
                    strategy_name=strategy_name,
                    window_slug=window.slug,
                    side=order.side,
                    order_type=OrderType.MAKER_LIMIT,
                    price=order.price,
                    shares=order.remaining_shares,
                    fee=fee,
                    is_maker=True,
                    timestamp=now,
                    reason=order.reason,
                )
                self._apply_fill(state, fill)
                self.store.update_order_status(order.order_id, "FILLED", now)
                fills.append(fill)
                trigger = "ask_cross" if ask_crossed else "trade_thru"
                self._log_event(
                    f"[MAKER:{trigger}] {strategy_name} BUY {fill.shares:.1f} {fill.side.value} @ {fill.price:.3f} (fee $0)"
                )

            self.resting_orders[strategy_name] = still_open
        return fills

    def _apply_fill(self, state: StrategyState, fill: Fill) -> None:
        if fill.action == "SELL":
            state.cash_balance += fill.notional - fill.fee
        else:
            state.cash_balance -= fill.total_cash_out
        state.total_fees += fill.fee
        if fill.is_maker:
            state.maker_fills += 1
        else:
            state.taker_fills += 1
        pos = state.position_for(fill.window_slug)
        pos.apply_fill(fill)
        self.store.record_fill(fill)

    def settle_window(self, window: MarketWindow, winner: Side, now: float) -> None:
        """Settle all positions in a finished 5-minute window and update PnL & kill-switch."""
        self.cancel_all_for_window(window.slug, now)
        for name, state in self.states.items():
            pos = state.positions.get(window.slug)
            if pos is None or not pos.has_activity:
                continue

            expiry_payout = pos.payout_for_winner(winner)
            payout = expiry_payout + pos.sell_proceeds
            gross_cost = pos.up_cost + pos.down_cost
            gross_pnl = payout - gross_cost
            net_pnl = gross_pnl - pos.fees_paid

            state.cash_balance += expiry_payout
            state.realized_gross_pnl += gross_pnl
            self.risk.refresh_utc_day(state, now)
            state.daily_realized_pnl += net_pnl
            state.rounds_traded += 1
            if net_pnl > 0:
                state.rounds_won += 1
            self.risk.check_kill_switch(state, now)

            self.store.record_settlement(
                strategy_name=name,
                window_slug=window.slug,
                winner=winner,
                up_shares=pos.up_shares,
                down_shares=pos.down_shares,
                gross_cost=gross_cost,
                fees=pos.fees_paid,
                payout=payout,
                net_pnl=net_pnl,
                settled_at=now,
            )
            self._log_event(
                f"[SETTLE {winner.value}] {name}: payout ${payout:.2f} | net {net_pnl:+.2f}"
            )
            # Clear settled window position from active memory
            del state.positions[window.slug]
