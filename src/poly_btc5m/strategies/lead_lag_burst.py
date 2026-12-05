"""Strategy 5: Cross-Exchange Binance 10s Burst + CLOB Orderbook Imbalance (lead_lag_burst)."""

from __future__ import annotations

from poly_btc5m.fees import taker_fee_per_share
from poly_btc5m.models import OrderBook, OrderIntent, OrderType, Side, round_to_tick
from poly_btc5m.strategies.base import BaseStrategy, StrategyContext, StrategyDecision


class LeadLagBurstStrategy(BaseStrategy):
    """Detects rapid 10s Binance BTCUSDT bursts confirmed by CLOB top-3 orderbook imbalance."""

    name = "lead_lag_burst"

    def __init__(
        self,
        min_burst_pct: float = 0.0007,
        min_book_imbalance: float = 0.55,
        min_ask: float = 0.35,
        max_ask: float = 0.85,
        open_warmup_sec: float = 10.0,
        cooldown_sec: float = 15.0,
        reentry_cooldown_sec: float = 20.0,
        max_entries_per_window: int = 2,
    ) -> None:
        self.min_burst_pct = min_burst_pct
        self.min_book_imbalance = min_book_imbalance
        self.min_ask = min_ask
        self.max_ask = max_ask
        self.open_warmup_sec = open_warmup_sec
        self.cooldown_sec = cooldown_sec
        self.reentry_cooldown_sec = reentry_cooldown_sec
        self.max_entries_per_window = max_entries_per_window
        self._last_entry_ts: dict[str, float] = {}
        self._entries_count: dict[str, int] = {}

    @staticmethod
    def _top_imbalance(book: OrderBook, depth: int = 3) -> float:
        bid_vol = sum(lvl.size for lvl in book.bids[:depth])
        ask_vol = sum(lvl.size for lvl in book.asks[:depth])
        total = bid_vol + ask_vol
        return (bid_vol / total) if total > 1e-9 else 0.5

    def evaluate(self, ctx: StrategyContext) -> StrategyDecision:
        elapsed = ctx.window.elapsed_seconds(ctx.now)
        remaining = ctx.window.remaining_seconds(ctx.now)
        if elapsed < self.open_warmup_sec or remaining <= self.cooldown_sec:
            return StrategyDecision()

        if self._entries_count.get(ctx.window.slug, 0) >= self.max_entries_per_window:
            return StrategyDecision()

        last_ts = self._last_entry_ts.get(ctx.window.slug)
        if last_ts is not None and (ctx.now - last_ts) < self.reentry_cooldown_sec:
            return StrategyDecision()

        vel = ctx.btc.binance_velocity_10s_pct
        if abs(vel) < self.min_burst_pct:
            return StrategyDecision()

        side = Side.UP if vel > 0 else Side.DOWN
        book = ctx.up_book if side == Side.UP else ctx.down_book
        best_ask = book.best_ask
        if best_ask is None or best_ask < self.min_ask - 1e-9 or best_ask > self.max_ask + 1e-9:
            return StrategyDecision()

        imbalance = self._top_imbalance(book, depth=3)
        if imbalance < self.min_book_imbalance:
            return StrategyDecision()

        budget_left = ctx.max_per_window_usd - ctx.position.total_spent
        if budget_left < 1.0:
            return StrategyDecision()

        clip_usd = min(budget_left, ctx.max_per_window_usd * 0.50)
        fee_ps = taker_fee_per_share(best_ask, ctx.window.fee_schedule)
        unit_cost = best_ask + fee_ps
        min_shares = max(ctx.min_order_shares, ctx.window.order_min_size)
        shares = max(min_shares, round(clip_usd / unit_cost, 2))
        if shares * unit_cost > budget_left:
            shares = round(budget_left / unit_cost, 2)
        if shares < min_shares:
            return StrategyDecision()

        self._last_entry_ts[ctx.window.slug] = ctx.now
        self._entries_count[ctx.window.slug] = self._entries_count.get(ctx.window.slug, 0) + 1
        px = round_to_tick(best_ask, ctx.window.tick_size, mode="nearest")
        return StrategyDecision(
            orders_to_place=[
                OrderIntent(
                    strategy_name=self.name,
                    side=side,
                    order_type=OrderType.TAKER_IOC,
                    price=px,
                    shares=shares,
                    reason=f"burst={vel*100:+.2f}%_imb={imbalance:.2f}",
                )
            ]
        )
