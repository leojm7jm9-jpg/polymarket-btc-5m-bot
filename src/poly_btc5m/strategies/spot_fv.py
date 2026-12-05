"""Strategy 1 (v0.5): Spot Fair-Value Momentum with Divergence, Slippage, Spread & Kelly Guards."""

from __future__ import annotations

import math

from poly_btc5m.fees import taker_fee_per_share
from poly_btc5m.models import OrderIntent, OrderType, Side, round_to_tick
from poly_btc5m.strategies.base import BaseStrategy, StrategyContext, StrategyDecision, estimate_up_probability


class SpotFairValueStrategy(BaseStrategy):
    """Prices P(Up) from USD median spot/TWAP with spread, VWAP depth, and quarter-Kelly sizing."""

    name = "spot_fv"

    def __init__(
        self,
        min_ask: float = 0.42,
        max_ask: float = 0.72,
        min_net_edge: float = 0.035,
        max_net_edge: float = 0.14,
        max_spread: float = 0.05,
        kelly_fraction: float = 0.25,
        min_delta_pct: float = 0.0008,
        open_warmup_sec: float = 90.0,
        reentry_cooldown_sec: float = 15.0,
        cooldown_sec: float = 15.0,
        max_entries_per_window: int = 2,
        max_attempts_per_window: int = 6,
        max_window_spend_usd: float | None = None,
        z_scale: float = 1.0,
        require_momentum_agree: bool = False,
        momentum_contra_threshold: float = 0.0001,
        max_vol_5m: float | None = None,
        min_fair_prob: float | None = None,
    ) -> None:
        self.min_ask = min_ask
        self.max_ask = max_ask
        self.min_net_edge = min_net_edge
        self.max_net_edge = max_net_edge
        self.max_spread = max_spread
        self.kelly_fraction = kelly_fraction
        self.min_delta_pct = min_delta_pct
        self.open_warmup_sec = open_warmup_sec
        self.reentry_cooldown_sec = reentry_cooldown_sec
        self.cooldown_sec = cooldown_sec
        self.max_entries_per_window = max_entries_per_window
        self.max_attempts_per_window = max_attempts_per_window
        self.max_window_spend_usd = max_window_spend_usd
        self.z_scale = z_scale
        self.require_momentum_agree = require_momentum_agree
        self.momentum_contra_threshold = momentum_contra_threshold
        self.max_vol_5m = max_vol_5m
        self.min_fair_prob = min_fair_prob
        self._last_entry_ts: dict[str, float] = {}
        self._entries_count: dict[str, int] = {}
        self._attempts_count: dict[str, int] = {}

    def _prune_window_state(self) -> None:
        if len(self._last_entry_ts) > 60:
            keep = set(list(self._last_entry_ts.keys())[-30:])
            self._last_entry_ts = {k: v for k, v in self._last_entry_ts.items() if k in keep}
            self._entries_count = {k: v for k, v in self._entries_count.items() if k in keep}
            self._attempts_count = {k: v for k, v in self._attempts_count.items() if k in keep}

    def on_order_result(self, window_slug: str, filled: bool, now: float) -> None:
        if not filled:
            cur = self._entries_count.get(window_slug, 0)
            if cur > 0:
                self._entries_count[window_slug] = cur - 1
            self._last_entry_ts[window_slug] = now - max(0.0, self.reentry_cooldown_sec - 3.0)

    def evaluate(self, ctx: StrategyContext) -> StrategyDecision:
        elapsed = ctx.window.elapsed_seconds(ctx.now)
        remaining = ctx.window.remaining_seconds(ctx.now)
        if elapsed < self.open_warmup_sec:
            return self._skip(f"warmup({elapsed:.0f}/{self.open_warmup_sec:.0f}s)")
        if remaining <= self.cooldown_sec:
            return self._skip("end_cooldown")

        if self._entries_count.get(ctx.window.slug, 0) >= self.max_entries_per_window:
            return self._skip("max_entries")

        if self._attempts_count.get(ctx.window.slug, 0) >= self.max_attempts_per_window:
            return self._skip("max_attempts")

        last_ts = self._last_entry_ts.get(ctx.window.slug)
        if last_ts is not None and (ctx.now - last_ts) < self.reentry_cooldown_sec:
            return self._skip("reentry_cooldown")

        if abs(ctx.btc.delta_pct) < self.min_delta_pct:
            return self._skip(f"delta<{self.min_delta_pct*100:.2f}%")

        if (
            self.max_vol_5m is not None
            and ctx.btc.vol_5m_per_sqrt_sec is not None
            and ctx.btc.vol_5m_per_sqrt_sec >= self.max_vol_5m
        ):
            return self._skip(
                f"vol_5m_storm({ctx.btc.vol_5m_per_sqrt_sec:.5f}>={self.max_vol_5m:.5f})"
            )

        effective_cap = (
            min(ctx.max_per_window_usd, self.max_window_spend_usd)
            if self.max_window_spend_usd is not None
            else ctx.max_per_window_usd
        )
        budget_left = effective_cap - ctx.position.total_spent
        if budget_left < 1.0:
            return self._skip("budget<1")

        fair_up = estimate_up_probability(ctx.btc, ctx.window, ctx.now, z_scale=self.z_scale)
        fair_down = 1.0 - fair_up

        candidates: list[tuple[float, Side, float, float]] = []
        for side, fair_p, book in (
            (Side.UP, fair_up, ctx.up_book),
            (Side.DOWN, fair_down, ctx.down_book),
        ):
            if self.require_momentum_agree:
                if side == Side.UP and ctx.btc.momentum_60s_pct < -self.momentum_contra_threshold:
                    continue
                if side == Side.DOWN and ctx.btc.momentum_60s_pct > self.momentum_contra_threshold:
                    continue
            if book.spread is not None and book.spread > self.max_spread + 1e-9:
                continue
            best_ask = book.best_ask
            if best_ask is None or best_ask < self.min_ask - 1e-9 or best_ask > self.max_ask + 1e-9:
                continue
            if self.min_fair_prob is not None and fair_p < self.min_fair_prob - 1e-9:
                continue
            fee_ps = taker_fee_per_share(best_ask, ctx.window.fee_schedule)
            net_edge = fair_p - (best_ask + fee_ps)
            if self.min_net_edge <= net_edge <= self.max_net_edge:
                candidates.append((net_edge, side, best_ask, fair_p))

        if not candidates:
            return self._skip("no_edge_or_filter")

        candidates.sort(key=lambda item: item[0], reverse=True)
        net_edge, best_side, best_ask, fair_p = candidates[0]
        book = ctx.up_book if best_side == Side.UP else ctx.down_book

        fee_ps = taker_fee_per_share(best_ask, ctx.window.fee_schedule)
        unit_cost = best_ask + fee_ps
        min_shares = max(ctx.min_order_shares, ctx.window.order_min_size)

        # Bounded quarter-Kelly sizing
        kelly_f = self.kelly_fraction * (fair_p - unit_cost) / max(0.05, 1.0 - unit_cost)
        kelly_usd = max(0.0, ctx.available_cash * kelly_f)
        clip_usd = min(
            budget_left,
            max(min_shares * unit_cost, min(effective_cap, kelly_usd)),
        )
        shares = max(min_shares, round(clip_usd / unit_cost, 2))
        if shares * unit_cost > budget_left:
            shares = round(budget_left / unit_cost, 2)
        if shares < min_shares:
            return self._skip("cap_below_min")

        # Verify multi-level orderbook depth & VWAP slippage
        filled, vwap = book.simulate_buy_depth(shares)
        if filled < min_shares or vwap <= 0.0 or vwap > self.max_ask + 1e-9:
            return self._skip("depth_vwap_fail")

        vwap_fee = taker_fee_per_share(vwap, ctx.window.fee_schedule)
        vwap_edge = fair_p - (vwap + vwap_fee)
        if vwap_edge < self.min_net_edge or vwap_edge > self.max_net_edge:
            return self._skip("vwap_edge_fail")

        shares = round(min(shares, filled), 2)
        if shares < min_shares:
            return self._skip("depth_below_min")

        max_fair_px = fair_p - vwap_fee - self.min_net_edge
        headroom_px = min(vwap + 2.0 * ctx.window.tick_size, max_fair_px)
        raw_px = min(self.max_ask, max(best_ask, vwap + ctx.window.tick_size, headroom_px))
        px = round_to_tick(raw_px, ctx.window.tick_size, mode="down")
        px = min(self.max_ask, max(round_to_tick(best_ask, ctx.window.tick_size, mode="up"), px))

        # Cap shares against limit price + fee so RiskManager.validate_order never rejects on headroom ticks
        limit_unit_cost = px + taker_fee_per_share(px, ctx.window.fee_schedule)
        max_budget_shares = math.floor((budget_left / limit_unit_cost) * 100.0) / 100.0
        shares = round(min(shares, max_budget_shares), 2)
        if shares < min_shares:
            return self._skip("cap_below_min")

        self.last_skip_reason = "SIGNAL"
        self._last_entry_ts[ctx.window.slug] = ctx.now
        self._entries_count[ctx.window.slug] = self._entries_count.get(ctx.window.slug, 0) + 1
        self._attempts_count[ctx.window.slug] = self._attempts_count.get(ctx.window.slug, 0) + 1
        self._prune_window_state()
        min_exec_px = round_to_tick(
            max(self.min_ask, best_ask - 2.0 * ctx.window.tick_size),
            ctx.window.tick_size,
            mode="down",
        )
        return StrategyDecision(
            orders_to_place=[
                OrderIntent(
                    strategy_name=self.name,
                    side=best_side,
                    order_type=OrderType.TAKER_IOC,
                    price=px,
                    shares=shares,
                    reason=f"fv_edge={vwap_edge:.3f}",
                    min_exec_price=min_exec_px,
                )
            ]
        )
