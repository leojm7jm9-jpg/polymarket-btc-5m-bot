"""Strategy (v0.9.8): Managed Spot Fair-Value v2 with 3-Stage Time-Decay TP, TWAP EV Guardrail & Dual Stretch Filter."""

from __future__ import annotations

import math

from poly_btc5m.fees import taker_fee_per_share
from poly_btc5m.indicators import classify_stretch
from poly_btc5m.models import OrderIntent, OrderType, Side, round_to_tick
from poly_btc5m.strategies.base import StrategyContext, StrategyDecision, estimate_up_probability
from poly_btc5m.strategies.spot_fv import SpotFairValueStrategy


class SpotFairValueManagedV2Strategy(SpotFairValueStrategy):
    """Isolated A/B variant of spot_fv_managed with Time-Decay TP Lock & Dual Stretch Regime Filter."""

    name = "spot_fv_managed_v2"

    def __init__(
        self,
        # 3-stage Time-Decay TP Lock (accounting for BTC rate=0.05 sell fee)
        tp_mid_uncond_bid: float = 0.80,
        tp_mid_rev_bid: float = 0.76,
        tp_mid_min_gain: float = 0.16,
        tp_trans_uncond_bid: float = 0.90,
        tp_trans_rev_bid: float = 0.85,
        tp_trans_min_gain: float = 0.18,
        tp_late_min_remaining_sec: float = 20.0,
        tp_late_ev_tol: float = 0.015,
        tp_late_twap_cushion_pct: float = 0.0004,
        tp_late_rev_min_gain: float = 0.12,
        tp_reversal_bn_vel_10s: float = 0.00035,
        # Dual extreme stretch regime filter
        stretch_rsi_hi: float = 78.0,
        stretch_bb_hi: float = 0.95,
        ultra_stretch_rsi_hi: float = 88.0,
        ultra_bb_hi: float = 1.05,
        stretch_edge_add: float = 0.015,
        stretch_kelly_scale: float = 0.60,
        stretch_tp_tighten: float = 0.04,
        # EV Model-Flip Stop-Loss (preserved from spot_fv_managed)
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
            cooldown_sec=60.0,
            max_entries_per_window=1,
            z_scale=1.0,
            require_momentum_agree=True,
            max_vol_5m=0.00045,
            min_fair_prob=0.52,
        )
        self.tp_mid_uncond_bid = tp_mid_uncond_bid
        self.tp_mid_rev_bid = tp_mid_rev_bid
        self.tp_mid_min_gain = tp_mid_min_gain
        self.tp_trans_uncond_bid = tp_trans_uncond_bid
        self.tp_trans_rev_bid = tp_trans_rev_bid
        self.tp_trans_min_gain = tp_trans_min_gain
        self.tp_late_min_remaining_sec = tp_late_min_remaining_sec
        self.tp_late_ev_tol = tp_late_ev_tol
        self.tp_late_twap_cushion_pct = tp_late_twap_cushion_pct
        self.tp_late_rev_min_gain = tp_late_rev_min_gain
        self.tp_reversal_bn_vel_10s = tp_reversal_bn_vel_10s

        self.stretch_rsi_hi = stretch_rsi_hi
        self.stretch_bb_hi = stretch_bb_hi
        self.ultra_stretch_rsi_hi = ultra_stretch_rsi_hi
        self.ultra_stretch_bb_hi = ultra_bb_hi
        self.stretch_edge_add = stretch_edge_add
        self.stretch_kelly_scale = stretch_kelly_scale
        self.stretch_tp_tighten = stretch_tp_tighten

        self.sl_max_fair_prob = sl_max_fair_prob
        self.sl_min_ev_edge = sl_min_ev_edge
        self.sl_min_bid = sl_min_bid
        self.sl_min_flip_delta_pct = sl_min_flip_delta_pct
        self.sl_min_hold_sec = sl_min_hold_sec
        self.sl_min_remaining_sec = sl_min_remaining_sec
        self.exit_retry_cooldown_sec = exit_retry_cooldown_sec

        self._entry_ts: dict[str, float] = {}
        self._stretched_entry: dict[str, bool] = {}
        self._last_exit_attempt_ts: dict[str, float] = {}

    def _prune_window_state(self) -> None:
        super()._prune_window_state()
        keep = set(self._last_entry_ts.keys())
        if len(self._entry_ts) > 60:
            self._entry_ts = {k: v for k, v in self._entry_ts.items() if k in keep}
        if len(self._stretched_entry) > 60:
            self._stretched_entry = {k: v for k, v in self._stretched_entry.items() if k in keep}
        if len(self._last_exit_attempt_ts) > 60:
            self._last_exit_attempt_ts = {
                k: v for k, v in self._last_exit_attempt_ts.items() if k in keep
            }

    def _evaluate_exit(self, ctx: StrategyContext) -> StrategyDecision:
        slug = ctx.window.slug
        held_side = Side.UP if ctx.position.up_shares >= ctx.position.down_shares else Side.DOWN
        held_shares = ctx.position.up_shares if held_side == Side.UP else ctx.position.down_shares
        entry_avg = (
            ctx.position.avg_up_price if held_side == Side.UP else ctx.position.avg_down_price
        )
        book = ctx.up_book if held_side == Side.UP else ctx.down_book
        self._entry_ts.setdefault(slug, ctx.now)

        fair_up = estimate_up_probability(ctx.btc, ctx.window, ctx.now, z_scale=self.z_scale)
        fair_p = fair_up if held_side == Side.UP else (1.0 - fair_up)
        filled, vwap = book.simulate_sell_depth(held_shares)
        sell_fee_ps = taker_fee_per_share(vwap, ctx.window.fee_schedule) if vwap > 0.0 else 0.0
        net_bid = vwap - sell_fee_ps
        remaining = ctx.window.remaining_seconds(ctx.now)

        last_exit = self._last_exit_attempt_ts.get(slug)
        if last_exit is not None and (ctx.now - last_exit) < self.exit_retry_cooldown_sec:
            return self._skip(f"hold_{held_side.value}(p={fair_p:.2f},bid={vwap:.2f})")

        side_sign = 1.0 if held_side == Side.UP else -1.0
        reversing = ctx.btc.binance_velocity_10s_pct * side_sign <= -self.tp_reversal_bn_vel_10s
        stretch_adj = self.stretch_tp_tighten if self._stretched_entry.get(slug, False) else 0.0
        min_fill = min(held_shares, 0.01)

        tp_reason: str | None = None
        if filled >= min_fill and entry_avg is not None:
            if remaining >= 120.0:
                eff_uncond = self.tp_mid_uncond_bid - stretch_adj
                if net_bid >= entry_avg + self.tp_mid_min_gain - 1e-9:
                    if vwap >= eff_uncond - 1e-9:
                        tp_reason = f"v2_tp_mid(bid={vwap:.3f},p={fair_p:.2f})"
                    elif vwap >= self.tp_mid_rev_bid - 1e-9 and reversing:
                        tp_reason = f"v2_tp_mid_rev(bid={vwap:.3f},p={fair_p:.2f})"
            elif remaining >= 60.0:
                eff_uncond = self.tp_trans_uncond_bid - stretch_adj
                if net_bid >= entry_avg + self.tp_trans_min_gain - 1e-9:
                    if vwap >= eff_uncond - 1e-9:
                        tp_reason = f"v2_tp_trans(bid={vwap:.3f},p={fair_p:.2f})"
                    elif vwap >= self.tp_trans_rev_bid - 1e-9 and reversing:
                        tp_reason = f"v2_tp_trans_rev(bid={vwap:.3f},p={fair_p:.2f})"
            elif remaining >= self.tp_late_min_remaining_sec:
                if (
                    net_bid >= fair_p - self.tp_late_ev_tol - 1e-9
                    and net_bid >= entry_avg + self.tp_trans_min_gain - 1e-9
                ):
                    tp_reason = f"v2_tp_late_ev(bid={vwap:.3f},p={fair_p:.2f})"
                elif (
                    abs(ctx.btc.twap_delta_pct) < self.tp_late_twap_cushion_pct
                    and reversing
                    and net_bid >= entry_avg + self.tp_late_rev_min_gain - 1e-9
                ):
                    tp_reason = f"v2_tp_late_thin(bid={vwap:.3f},p={fair_p:.2f})"

        if tp_reason is not None:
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
                        reason=tp_reason,
                        action="SELL",
                    )
                ]
            )

        # EV Model-Flip Stop-Loss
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
            limit_px = min(limit_px, round_to_tick(vwap, ctx.window.tick_size, mode="down"))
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
                        reason=f"v2_ev_sl(bid={vwap:.3f},p={fair_p:.2f})",
                        action="SELL",
                    )
                ]
            )

        return self._skip(f"hold_{held_side.value}(p={fair_p:.2f},bid={vwap:.2f})")

    def evaluate(self, ctx: StrategyContext) -> StrategyDecision:
        slug = ctx.window.slug
        if ctx.position.total_shares > 1e-6:
            return self._evaluate_exit(ctx)

        if ctx.position.sell_proceeds > 1e-9:
            return self._skip("exited_window")

        elapsed = ctx.window.elapsed_seconds(ctx.now)
        remaining = ctx.window.remaining_seconds(ctx.now)
        if elapsed < self.open_warmup_sec:
            return self._skip(f"warmup({elapsed:.0f}/{self.open_warmup_sec:.0f}s)")
        if remaining <= self.cooldown_sec:
            return self._skip("end_cooldown")

        if self._entries_count.get(slug, 0) >= self.max_entries_per_window:
            return self._skip("max_entries")
        if self._attempts_count.get(slug, 0) >= self.max_attempts_per_window:
            return self._skip("max_attempts")

        last_ts = self._last_entry_ts.get(slug)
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

        budget_left = ctx.max_per_window_usd - ctx.position.total_spent
        if budget_left < 1.0:
            return self._skip("budget<1")

        fair_up = estimate_up_probability(ctx.btc, ctx.window, ctx.now, z_scale=self.z_scale)
        fair_down = 1.0 - fair_up

        candidates: list[tuple[float, Side, float, float, str, float]] = []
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

            stretch = classify_stretch(
                side,
                ctx.btc.rsi_14,
                ctx.btc.bb_pct_b,
                rsi_hi=self.stretch_rsi_hi,
                bb_hi=self.stretch_bb_hi,
                ultra_rsi_hi=self.ultra_stretch_rsi_hi,
                ultra_bb_hi=self.ultra_stretch_bb_hi,
            )
            if stretch == "hard":
                continue
            eff_min_edge = (
                self.min_net_edge + self.stretch_edge_add if stretch == "soft" else self.min_net_edge
            )

            fee_ps = taker_fee_per_share(best_ask, ctx.window.fee_schedule)
            net_edge = fair_p - (best_ask + fee_ps)
            if eff_min_edge <= net_edge <= self.max_net_edge:
                candidates.append((net_edge, side, best_ask, fair_p, stretch, eff_min_edge))

        if not candidates:
            return self._skip("no_edge_or_stretch")

        candidates.sort(key=lambda item: item[0], reverse=True)
        _, best_side, best_ask, fair_p, stretch, eff_min_edge = candidates[0]
        book = ctx.up_book if best_side == Side.UP else ctx.down_book

        fee_ps = taker_fee_per_share(best_ask, ctx.window.fee_schedule)
        unit_cost = best_ask + fee_ps
        min_shares = max(ctx.min_order_shares, ctx.window.order_min_size)

        kelly_mult = self.stretch_kelly_scale if stretch == "soft" else 1.0
        kelly_f = (
            self.kelly_fraction * (fair_p - unit_cost) / max(0.05, 1.0 - unit_cost)
        ) * kelly_mult
        kelly_usd = max(0.0, ctx.available_cash * kelly_f)
        clip_usd = min(
            budget_left,
            max(min_shares * unit_cost, min(ctx.max_per_window_usd, kelly_usd)),
        )
        shares = max(min_shares, round(clip_usd / unit_cost, 2))
        if shares * unit_cost > budget_left:
            shares = round(budget_left / unit_cost, 2)
        if shares < min_shares:
            return self._skip("cap_below_min")

        filled, vwap = book.simulate_buy_depth(shares)
        if filled < min_shares or vwap <= 0.0 or vwap > self.max_ask + 1e-9:
            return self._skip("depth_vwap_fail")

        vwap_fee = taker_fee_per_share(vwap, ctx.window.fee_schedule)
        vwap_edge = fair_p - (vwap + vwap_fee)
        if vwap_edge < eff_min_edge or vwap_edge > self.max_net_edge:
            return self._skip("vwap_edge_fail")

        tick = book.effective_tick(ctx.window.tick_size)
        px = min(self.max_ask, round_to_tick(vwap + tick, tick, mode="down"))
        px = max(round_to_tick(best_ask, tick, mode="up"), px)

        limit_unit_cost = px + taker_fee_per_share(px, ctx.window.fee_schedule)
        max_budget_shares = math.floor((budget_left / limit_unit_cost) * 100.0) / 100.0
        shares = round(min(shares, filled, max_budget_shares), 2)
        if shares < min_shares:
            return self._skip("cap_below_min")

        self.last_skip_reason = "SIGNAL"
        self._last_entry_ts[slug] = ctx.now
        self._entry_ts[slug] = ctx.now
        self._entries_count[slug] = self._entries_count.get(slug, 0) + 1
        self._attempts_count[slug] = self._attempts_count.get(slug, 0) + 1
        self._stretched_entry[slug] = stretch == "soft"
        self._prune_window_state()

        stretch_tag = "_str" if stretch == "soft" else ""
        return StrategyDecision(
            orders_to_place=[
                OrderIntent(
                    strategy_name=self.name,
                    side=best_side,
                    order_type=OrderType.TAKER_IOC,
                    price=px,
                    shares=shares,
                    reason=f"fv_m2_e={vwap_edge:.3f}_d={ctx.btc.delta_pct*100:+.2f}%{stretch_tag}",
                    action="BUY",
                )
            ]
        )
