"""Strategy (v0.9.4): Managed Spot Fair-Value with EV Model-Flip Stop-Loss & Take-Profit Lock."""

from __future__ import annotations

from poly_btc5m.fees import taker_fee_per_share
from poly_btc5m.models import OrderIntent, OrderType, Side, round_to_tick
from poly_btc5m.strategies.base import StrategyContext, StrategyDecision, estimate_up_probability
from poly_btc5m.strategies.spot_fv import SpotFairValueStrategy


class SpotFairValueManagedStrategy(SpotFairValueStrategy):
    """A/B test vs spot_fv_active: identical v0.9.3 entry + mid-window TP Lock & EV Model-Flip Stop-Loss."""

    name = "spot_fv_managed"

    def __init__(
        self,
        tp_min_bid: float = 0.85,
        tp_min_gain: float = 0.18,
        tp_min_remaining_sec: float = 20.0,
        sl_max_fair_prob: float = 0.35,
        sl_min_ev_edge: float = 0.02,
        sl_min_bid: float = 0.12,
        sl_min_flip_delta_pct: float = 0.0005,
        sl_min_hold_sec: float = 15.0,
        sl_min_remaining_sec: float = 25.0,
        exit_retry_cooldown_sec: float = 3.0,
    ) -> None:
        super().__init__(
            min_ask=0.45,
            max_ask=0.65,
            min_net_edge=0.028,
            max_net_edge=0.16,
            max_spread=0.05,
            kelly_fraction=0.40,
            min_delta_pct=0.0005,
            open_warmup_sec=60.0,
            reentry_cooldown_sec=15.0,
            cooldown_sec=12.0,
            max_entries_per_window=1,
            z_scale=1.0,
            require_momentum_agree=True,
            max_vol_5m=0.00045,
            min_fair_prob=0.52,
        )
        self.tp_min_bid = tp_min_bid
        self.tp_min_gain = tp_min_gain
        self.tp_min_remaining_sec = tp_min_remaining_sec
        self.sl_max_fair_prob = sl_max_fair_prob
        self.sl_min_ev_edge = sl_min_ev_edge
        self.sl_min_bid = sl_min_bid
        self.sl_min_flip_delta_pct = sl_min_flip_delta_pct
        self.sl_min_hold_sec = sl_min_hold_sec
        self.sl_min_remaining_sec = sl_min_remaining_sec
        self.exit_retry_cooldown_sec = exit_retry_cooldown_sec
        self._entry_ts: dict[str, float] = {}
        self._last_exit_attempt_ts: dict[str, float] = {}

    def _prune_window_state(self) -> None:
        super()._prune_window_state()
        keep = set(self._last_entry_ts.keys())
        if len(self._entry_ts) > 60:
            self._entry_ts = {k: v for k, v in self._entry_ts.items() if k in keep}
        if len(self._last_exit_attempt_ts) > 60:
            self._last_exit_attempt_ts = {
                k: v for k, v in self._last_exit_attempt_ts.items() if k in keep
            }

    def evaluate(self, ctx: StrategyContext) -> StrategyDecision:
        slug = ctx.window.slug
        if ctx.position.total_shares > 1e-6:
            held_side = (
                Side.UP if ctx.position.up_shares >= ctx.position.down_shares else Side.DOWN
            )
            held_shares = (
                ctx.position.up_shares if held_side == Side.UP else ctx.position.down_shares
            )
            entry_avg = (
                ctx.position.avg_up_price
                if held_side == Side.UP
                else ctx.position.avg_down_price
            )
            book = ctx.up_book if held_side == Side.UP else ctx.down_book
            self._entry_ts.setdefault(slug, ctx.now)

            fair_up = estimate_up_probability(
                ctx.btc, ctx.window, ctx.now, z_scale=self.z_scale
            )
            fair_p = fair_up if held_side == Side.UP else (1.0 - fair_up)
            filled, vwap = book.simulate_sell_depth(held_shares)
            sell_fee_ps = (
                taker_fee_per_share(vwap, ctx.window.fee_schedule) if vwap > 0.0 else 0.0
            )
            net_bid = vwap - sell_fee_ps
            remaining = ctx.window.remaining_seconds(ctx.now)

            last_exit = self._last_exit_attempt_ts.get(slug)
            if last_exit is not None and (ctx.now - last_exit) < self.exit_retry_cooldown_sec:
                return self._skip(
                    f"hold_{held_side.value}(p={fair_p:.2f},bid={vwap:.2f})"
                )

            min_fill = min(held_shares, 0.01)
            # 1. Take-Profit Lock
            if (
                filled >= min_fill
                and remaining >= self.tp_min_remaining_sec
                and vwap >= self.tp_min_bid
                and entry_avg is not None
                and net_bid >= entry_avg + self.tp_min_gain
            ):
                limit_px = round_to_tick(
                    max(0.01, vwap - 2.0 * ctx.window.tick_size),
                    ctx.window.tick_size,
                    mode="down",
                )
                self._last_exit_attempt_ts[slug] = ctx.now
                self.last_skip_reason = f"TP_SELL({vwap:.2f})"
                return StrategyDecision(
                    orders_to_place=[
                        OrderIntent(
                            strategy_name=self.name,
                            side=held_side,
                            order_type=OrderType.TAKER_IOC,
                            price=limit_px,
                            shares=round(held_shares, 2),
                            reason=f"tp_lock(bid={vwap:.3f},p={fair_p:.2f})",
                            action="SELL",
                        )
                    ]
                )

            # 2. EV Model-Flip Stop-Loss (exit only when spot flips, fair_p <= 0.35, and bid >= fair_p + edge)
            hold_sec = ctx.now - self._entry_ts.get(slug, ctx.now)
            flipped_against = (
                held_side == Side.UP and ctx.btc.delta_pct <= -self.sl_min_flip_delta_pct
            ) or (
                held_side == Side.DOWN and ctx.btc.delta_pct >= self.sl_min_flip_delta_pct
            )
            if (
                filled >= min_fill
                and remaining >= self.sl_min_remaining_sec
                and hold_sec >= self.sl_min_hold_sec
                and flipped_against
                and fair_p <= self.sl_max_fair_prob
                and vwap >= self.sl_min_bid
                and net_bid >= fair_p + self.sl_min_ev_edge
            ):
                ev_floor = min(vwap, fair_p + sell_fee_ps)
                limit_px = round_to_tick(
                    max(0.01, ev_floor, vwap - 2.0 * ctx.window.tick_size),
                    ctx.window.tick_size,
                    mode="down",
                )
                limit_px = min(
                    limit_px, round_to_tick(vwap, ctx.window.tick_size, mode="down")
                )
                self._last_exit_attempt_ts[slug] = ctx.now
                self.last_skip_reason = f"EV_SL({vwap:.2f}/p={fair_p:.2f})"
                return StrategyDecision(
                    orders_to_place=[
                        OrderIntent(
                            strategy_name=self.name,
                            side=held_side,
                            order_type=OrderType.TAKER_IOC,
                            price=limit_px,
                            shares=round(held_shares, 2),
                            reason=f"ev_sl(bid={vwap:.3f},p={fair_p:.2f})",
                            action="SELL",
                        )
                    ]
                )

            return self._skip(f"hold_{held_side.value}(p={fair_p:.2f},bid={vwap:.2f})")

        if ctx.position.sell_proceeds > 1e-9:
            return self._skip("exited_window")

        dec = super().evaluate(ctx)
        if dec.orders_to_place:
            self._entry_ts[slug] = ctx.now
        return dec
