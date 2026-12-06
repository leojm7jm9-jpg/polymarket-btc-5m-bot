"""Async orchestration loop managing window rotation, feeds, strategies, and settlement."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import json
import logging
import math
import os
from pathlib import Path
import time
from typing import Any

from rich.live import Live

from poly_btc5m.audit import AuditLogger, calc_audit_fee_usd, time_bucket_for_elapsed
from poly_btc5m.config import BotConfig
from poly_btc5m.dashboard import RichDashboard
from poly_btc5m.exec.live_engine import LiveExecutionEngine
from poly_btc5m.feeds.btc_spot import BtcSpotFeed
from poly_btc5m.feeds.clob_ws import ClobOrderBookFeed
from poly_btc5m.feeds.gamma import GammaClient, current_window_start_ts
from poly_btc5m.models import BtcSnapshot, Fill, MarketWindow, OrderBook, OrderIntent, OrderType, Side, StrategyState
from poly_btc5m.recorder import MarketSnapshotRecorder
from poly_btc5m.risk import RiskManager
from poly_btc5m.shocks import ShockEventCollector
from poly_btc5m.sim.paper_engine import PaperExecutionEngine
from poly_btc5m.storage import TradeStore
from poly_btc5m.strategies import build_strategies
from poly_btc5m.strategies.base import StrategyContext, compute_up_z_and_prob

logger = logging.getLogger(__name__)


class BotRunner:
    """Runs the 5-minute BTC market loop in paper or live mode."""

    def __init__(self, config: BotConfig, skip_live_confirm: bool = False) -> None:
        self.config = config
        self.store = TradeStore(config.db_path)
        self.risk = RiskManager(config)
        self.gamma = GammaClient()
        self.clob_feed = ClobOrderBookFeed()
        self.btc_feed = BtcSpotFeed()
        self.strategies = build_strategies(config.strategies)

        self.states: dict[str, StrategyState] = {
            s.name: StrategyState(
                name=s.name,
                initial_bankroll=config.bankroll_usd,
                cash_balance=config.bankroll_usd,
            )
            for s in self.strategies
        }

        self.engine: Any
        if config.mode == "live":
            if len(self.strategies) != 1:
                raise RuntimeError("Live mode requires exactly 1 strategy via --strategy.")
            sname = self.strategies[0].name
            self.engine = LiveExecutionEngine(
                config=config,
                strategy_name=sname,
                state=self.states[sname],
                risk=self.risk,
                store=self.store,
                skip_confirm=skip_live_confirm,
            )
        else:
            self.engine = PaperExecutionEngine(
                self.states,
                self.risk,
                self.store,
                taker_slippage_ticks=config.sim_slippage_ticks,
                sim_latency_ms=config.sim_latency_ms,
            )

        self._pending_settlements: list[tuple[MarketWindow, float]] = []
        self._settlement_tasks: set[asyncio.Task[None]] = set()
        self._scheduled_settlement_slugs: set[str] = set()
        self.audit = AuditLogger("logs")
        self.shocks = ShockEventCollector("logs/shock_events.jsonl")
        self._audit_attempt_counts: dict[tuple[str, str], int] = {}
        self._audit_exchange_health: dict[str, dict[str, dict[str, float | int]]] = {}
        self._last_status_write_ts: float = 0.0
        self.recorder: MarketSnapshotRecorder | None = (
            MarketSnapshotRecorder(config.ticks_path, min_interval_sec=1.0)
            if (config.mode == "paper" and config.record_ticks and config.ticks_path)
            else None
        )
        # Gamma usually resolves within ~1 minute; keep polling well beyond that before any fallback.
        self.resolution_poll_sec: float = 10.0
        self.resolution_max_wait_sec: float = 900.0

    async def close(self) -> None:
        for task in list(self._settlement_tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.clob_feed.close()
        await self.btc_feed.close()
        await self.gamma.close()
        if self.recorder is not None:
            self.recorder.close()
        self.shocks.close()
        self.store.close()

    def _record_net_event(self, message: str) -> None:
        if hasattr(self.engine, "recent_events"):
            self.engine.recent_events.append(message)
            if len(self.engine.recent_events) > 30:
                self.engine.recent_events = self.engine.recent_events[-30:]

    async def _resume_from_store(self) -> None:
        """Settle interrupted windows, restore cumulative StrategyState, and re-attach open positions."""
        now = time.time()
        # Every unresolved window, including the one still in progress (window_end_ts > now).
        pending = self.store.get_unsettled_window_positions(int(now) + 10**9)
        still_open: list[dict[str, Any]] = []
        for item in pending:
            slug = str(item["slug"])
            winner: Side | None = None
            if item["window_end_ts"] <= now:
                try:
                    winner = await self.gamma.fetch_resolution(slug)
                except Exception as exc:
                    logger.debug("Catch-up resolution failed for %s: %s", slug, exc)
            if winner is None:
                still_open.append(item)
                continue

            self.store.mark_window_resolved(slug, winner, now)
            positions: dict[str, dict[str, float]] = item["positions"]
            for sname, pos in positions.items():
                up_shares = pos["up_shares"]
                down_shares = pos["down_shares"]
                sell_proceeds = pos.get("sell_proceeds", 0.0)
                gross_cost = pos["up_cost"] + pos["down_cost"]
                if up_shares + down_shares <= 1e-9 and gross_cost <= 1e-9 and sell_proceeds <= 1e-9:
                    continue
                fees = pos["fees_paid"]
                payout = (up_shares if winner == Side.UP else down_shares) + sell_proceeds
                net_pnl = payout - gross_cost - fees
                self.store.record_settlement(
                    strategy_name=sname,
                    window_slug=slug,
                    winner=winner,
                    up_shares=up_shares,
                    down_shares=down_shares,
                    gross_cost=gross_cost,
                    fees=fees,
                    payout=payout,
                    net_pnl=net_pnl,
                    settled_at=now,
                )
                self._record_net_event(
                    f"[RESUME SETTLE {winner.value}] {sname} ({slug}): net {net_pnl:+.2f}"
                )

        utc_day = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
        for name, state in self.states.items():
            hist = self.store.load_strategy_history(name, utc_day)
            net_pnl = float(hist["net_pnl"])
            state.cash_balance = state.initial_bankroll + net_pnl
            state.realized_gross_pnl = float(hist["gross_pnl"])
            state.total_fees = float(hist["total_fees"])
            state.rounds_traded = int(hist["rounds"])
            state.rounds_won = int(hist["wins"])
            state.maker_fills = int(hist["maker_fills"])
            state.taker_fills = int(hist["taker_fills"])
            state.daily_utc_day = utc_day
            state.daily_realized_pnl = float(hist["daily_realized_pnl"])
            last_daily_ts = float(hist.get("last_daily_settled_at") or 0.0)
            if last_daily_ts > 0.0 and last_daily_ts < now:
                self.risk.check_kill_switch(state, last_daily_ts)
            self.risk.check_kill_switch(state, now)

        # Re-attach positions whose window is in progress or not yet resolved, so they get settled.
        for item in still_open:
            positions = item["positions"]
            if not positions:
                continue
            slug = str(item["slug"])
            for sname, pos in positions.items():
                state = self.states.get(sname)
                if state is None:
                    continue
                wp = state.position_for(slug)
                wp.up_shares = pos["up_shares"]
                wp.up_cost = pos["up_cost"]
                wp.down_shares = pos["down_shares"]
                wp.down_cost = pos["down_cost"]
                wp.fees_paid = pos["fees_paid"]
                wp.sell_proceeds = pos.get("sell_proceeds", 0.0)
                state.cash_balance -= (wp.up_cost + wp.down_cost + wp.fees_paid - wp.sell_proceeds)
                state.total_fees += wp.fees_paid
            if item["window_end_ts"] <= now:
                # Ended but Gamma has not published yet: poll in the background (no TWAP fallback).
                self._schedule_settlement(self._window_from_item(item), close_snapshot=None)

    @staticmethod
    def _window_from_item(item: dict[str, Any]) -> MarketWindow:
        return MarketWindow(
            slug=str(item["slug"]),
            title=str(item.get("title") or item["slug"]),
            condition_id=str(item.get("condition_id") or ""),
            up_token_id=str(item.get("up_token_id") or ""),
            down_token_id=str(item.get("down_token_id") or ""),
            window_start_ts=int(item["window_start_ts"]),
            window_end_ts=int(item["window_end_ts"]),
        )

    async def run(self, use_tui: bool = True, duration_seconds: float | None = None) -> None:
        """Main loop until Ctrl+C or `duration_seconds` elapses."""
        if self.config.mode == "paper":
            await self._resume_from_store()
        await self.btc_feed.start()
        current_window: MarketWindow | None = None
        start_time = time.time()
        dashboard = RichDashboard() if use_tui else None

        async def _step(live: Live | None) -> None:
            nonlocal current_window
            now = time.time()
            target_ts = current_window_start_ts(now)

            if current_window is None or current_window.window_start_ts != target_ts:
                if current_window is not None and self.config.mode == "paper":
                    # Snapshot taken right at rollover = TWAP at window close (used only as a last-resort fallback).
                    close_snapshot = self.btc_feed.snapshot(current_window.window_start_ts)
                    try:
                        self._audit_exchange_health[current_window.slug] = self.btc_feed.pop_exchange_health()
                    except Exception:
                        pass
                    self._schedule_settlement(current_window, close_snapshot)
                try:
                    fetched = await self.gamma.fetch_current_window(now)
                    if fetched is not None:
                        current_window = fetched
                        w_open = await self.btc_feed.ensure_window_open(current_window.window_start_ts)
                        self.store.record_window(current_window, w_open)
                        await self.clob_feed.set_window(current_window)
                except Exception as exc:
                    logger.warning("Network error switching window: %s", exc)
                    self._record_net_event(f"[NET] Reconnecting after error: {exc}")

            if current_window is not None:
                btc = self.btc_feed.snapshot(current_window.window_start_ts)
                up_book = self.clob_feed.get_book(Side.UP)
                down_book = self.clob_feed.get_book(Side.DOWN)

                if btc is not None and up_book is not None and down_book is not None:
                    if self.recorder is not None:
                        self.recorder.record_tick(now, current_window, btc, up_book, down_book)
                    ex_spr = self.btc_feed.get_audit_telemetry(now).get("exchange_spread_bps")
                    self.shocks.on_tick(
                        now, current_window, btc, up_book, down_book, exchange_spread_bps=ex_spr
                    )
                    if self.config.mode == "paper":
                        up_trades = self.clob_feed.pop_recent_trades(Side.UP)
                        down_trades = self.clob_feed.pop_recent_trades(Side.DOWN)
                        self.engine.process_maker_fills(
                            current_window, up_book, down_book, up_trades, down_trades, now
                        )

                    pending_intents = []
                    for strat in self.strategies:
                        state = self.states[strat.name]
                        if (
                            self.risk.check_kill_switch(state, now)
                            and state.position_for(current_window.slug).total_shares <= 1e-9
                        ):
                            continue
                        resting = self.engine.get_resting(strat.name, current_window.slug)
                        pending_notional = sum(o.notional for o in resting)
                        ctx = StrategyContext(
                            now=now,
                            window=current_window,
                            btc=btc,
                            up_book=up_book,
                            down_book=down_book,
                            position=state.position_for(current_window.slug),
                            resting_orders=resting,
                            available_cash=state.cash_balance - pending_notional,
                            max_per_window_usd=self.risk.effective_max_per_window_usd(strat.name, state),
                            min_order_shares=self.config.min_order_shares,
                        )
                        decision = strat.evaluate(ctx)
                        for side in decision.cancel_sides:
                            self.engine.cancel_side(strat.name, current_window.slug, side, now)
                        pending_intents.extend(decision.orders_to_place)

                    if pending_intents:
                        strat_by_name = {s.name: s for s in self.strategies}
                        pre_books = {Side.UP: up_book, Side.DOWN: down_book}
                        if self.config.mode == "paper" and self.config.sim_latency_ms > 0:
                            await asyncio.sleep(self.config.sim_latency_ms / 1000.0)
                            post_up = self.clob_feed.get_book(Side.UP) or up_book
                            post_down = self.clob_feed.get_book(Side.DOWN) or down_book
                            post_btc = self.btc_feed.snapshot(current_window.window_start_ts)
                            exec_now = time.time()
                            post_books = {Side.UP: post_up, Side.DOWN: post_down}
                            for intent in pending_intents:
                                strat_obj = strat_by_name.get(intent.strategy_name)
                                if (
                                    intent.order_type == OrderType.TAKER_IOC
                                    and intent.action == "BUY"
                                    and post_btc is not None
                                ):
                                    if (intent.side == Side.UP and post_btc.delta_pct < 0) or (
                                        intent.side == Side.DOWN and post_btc.delta_pct > 0
                                    ):
                                        self._record_net_event(
                                            f"[GUARD] Reversed during latency: skipped {intent.strategy_name} {intent.side.value}"
                                        )
                                        self._emit_taker_audit(
                                            intent=intent,
                                            strat_obj=strat_obj,
                                            window=current_window,
                                            signal_btc=btc,
                                            pre_book=pre_books[intent.side],
                                            post_book=post_books[intent.side],
                                            signal_ts=now,
                                            exec_ts=exec_now,
                                            status="REJECTED_REVERSAL",
                                            fill=None,
                                        )
                                        if strat_obj is not None:
                                            strat_obj.on_order_result(
                                                current_window.slug, filled=False, now=exec_now
                                            )
                                        continue
                                res = self.engine.submit_order(
                                    intent, current_window, post_up, post_down, exec_now
                                )
                                if intent.order_type == OrderType.TAKER_IOC and intent.action == "BUY":
                                    self._emit_taker_audit(
                                        intent=intent,
                                        strat_obj=strat_obj,
                                        window=current_window,
                                        signal_btc=btc,
                                        pre_book=pre_books[intent.side],
                                        post_book=post_books[intent.side],
                                        signal_ts=now,
                                        exec_ts=exec_now,
                                        status=self._classify_taker_status(res),
                                        fill=res if isinstance(res, Fill) else None,
                                    )
                                    if strat_obj is not None:
                                        strat_obj.on_order_result(
                                            current_window.slug, filled=isinstance(res, Fill), now=exec_now
                                        )
                        else:
                            for intent in pending_intents:
                                res = self.engine.submit_order(
                                    intent, current_window, up_book, down_book, now
                                )
                                strat_obj = strat_by_name.get(intent.strategy_name)
                                if intent.order_type == OrderType.TAKER_IOC and intent.action == "BUY":
                                    self._emit_taker_audit(
                                        intent=intent,
                                        strat_obj=strat_obj,
                                        window=current_window,
                                        signal_btc=btc,
                                        pre_book=pre_books[intent.side],
                                        post_book=pre_books[intent.side],
                                        signal_ts=now,
                                        exec_ts=now,
                                        status=self._classify_taker_status(res),
                                        fill=res if isinstance(res, Fill) else None,
                                    )
                                    if strat_obj is not None:
                                        strat_obj.on_order_result(
                                            current_window.slug, filled=isinstance(res, Fill), now=now
                                        )

                    self._write_live_status(current_window.slug, now)

                if live is not None and dashboard is not None:
                    resting_map = {
                        s.name: self.engine.get_resting(s.name, current_window.slug)
                        for s in self.strategies
                    }
                    live.update(
                        dashboard.render(
                            mode=self.config.mode,
                            window=current_window,
                            btc=btc,
                            up_book=up_book,
                            down_book=down_book,
                            states=self.states,
                            resting_by_strategy=resting_map,
                            recent_events=self.engine.recent_events,
                            ws_connected=self.clob_feed.is_connected,
                            now=now,
                        )
                    )

        async def _run_loop(live: Live | None) -> None:
            backoff = self.config.loop_interval_sec
            while True:
                try:
                    await _step(live)
                    backoff = self.config.loop_interval_sec
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Loop error, backing off %.1fs: %s", backoff, exc)
                    self._record_net_event(f"[NET] Reconnecting after error: {exc}")
                    backoff = min(backoff * 2.0, 10.0)

                if duration_seconds is not None and (time.time() - start_time) >= duration_seconds:
                    break
                await asyncio.sleep(backoff)

        try:
            if dashboard is not None:
                with Live(
                    dashboard.render(
                        mode=self.config.mode,
                        window=None,
                        btc=None,
                        up_book=None,
                        down_book=None,
                        states=self.states,
                        resting_by_strategy={},
                        recent_events=getattr(self.engine, "recent_events", []),
                        ws_connected=False,
                        now=time.time(),
                    ),
                    console=dashboard.console,
                    refresh_per_second=self.config.tui_refresh_hz,
                    screen=False,
                ) as live:
                    await _run_loop(live)
            else:
                await _run_loop(None)
        finally:
            await self.close()

    def _schedule_settlement(self, window: MarketWindow, close_snapshot: BtcSnapshot | None = None) -> None:
        # A failed rollover fetch re-enters the rollover branch every tick; only schedule once per window.
        if window.slug in self._scheduled_settlement_slugs:
            return
        self._scheduled_settlement_slugs.add(window.slug)
        if len(self._scheduled_settlement_slugs) > 200:
            self._scheduled_settlement_slugs = set(sorted(self._scheduled_settlement_slugs)[-100:])
        if len(self._audit_attempt_counts) > 200:
            keep_keys = list(self._audit_attempt_counts.keys())[-100:]
            self._audit_attempt_counts = {k: self._audit_attempt_counts[k] for k in keep_keys}
        if len(self._audit_exchange_health) > 60:
            keep_slugs = list(self._audit_exchange_health.keys())[-30:]
            self._audit_exchange_health = {k: self._audit_exchange_health[k] for k in keep_slugs}
        task = asyncio.create_task(self._settle_when_ready(window, close_snapshot))
        self._settlement_tasks.add(task)
        task.add_done_callback(self._settlement_tasks.discard)

    async def _settle_when_ready(self, window: MarketWindow, close_snapshot: BtcSnapshot | None = None) -> None:
        """Poll Gamma for the official result; only fall back to the close-time TWAP after a long wait."""
        winner: Side | None = None
        deadline = time.time() + self.resolution_max_wait_sec
        while time.time() < deadline:
            await asyncio.sleep(self.resolution_poll_sec)
            try:
                winner = await self.gamma.fetch_resolution(window.slug)
            except Exception as exc:
                logger.debug("Resolution poll failed for %s: %s", window.slug, exc)
            if winner is not None:
                break

        if winner is None and close_snapshot is not None and close_snapshot.window_open > 0:
            winner = Side.UP if close_snapshot.twap_60s >= close_snapshot.window_open else Side.DOWN
            self._record_net_event(
                f"[SETTLE FALLBACK] {window.slug} -> {winner.value} (Gamma did not resolve in time; "
                "run `poly-btc5m reconcile` later)"
            )

        if winner is not None:
            now = time.time()
            self.store.mark_window_resolved(window.slug, winner, now)
            if isinstance(self.engine, PaperExecutionEngine):
                self.engine.settle_window(window, winner, now)
            self._emit_round_audit(window, close_snapshot, winner)
            try:
                strat_pnls = {
                    str(r["strategy_name"]): float(r["net_pnl"])
                    for r in self.store._conn.execute(
                        "SELECT strategy_name, net_pnl FROM settlements WHERE window_slug = ?",
                        (window.slug,),
                    ).fetchall()
                }
            except Exception:
                strat_pnls = {}
            self.shocks.on_window_resolved(window.slug, winner, strategy_pnls=strat_pnls)

    def _write_live_status(self, window_slug: str, now: float) -> None:
        if (now - self._last_status_write_ts) < 2.0:
            return
        self._last_status_write_ts = now
        try:
            data_dir = Path(self.config.db_path).resolve().parent
            data_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "updated_at": round(now, 3),
                "window_slug": window_slug,
                "strategies": {
                    s.name: {
                        "halted": bool(self.states[s.name].halted),
                        "halt_reason": self.states[s.name].halt_reason,
                        "halt_rem_sec": max(0, int(self.states[s.name].halt_until - now)),
                        "window_cap_usd": round(
                            self.risk.effective_max_per_window_usd(s.name, self.states[s.name]), 2
                        ),
                        "last_skip_reason": getattr(s, "last_skip_reason", ""),
                    }
                    for s in self.strategies
                },
                "recent_shocks": self.shocks.recent_summary(limit=10),
            }
            tmp_path = data_dir / "live_status.json.tmp"
            out_path = data_dir / "live_status.json"
            tmp_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp_path, out_path)
        except Exception as exc:
            logger.debug("live_status.json write skipped: %s", exc)

    def _classify_taker_status(self, res: Any) -> str:
        if isinstance(res, Fill):
            return "FILLED"
        raw = getattr(self.engine, "last_order_status", None)
        if raw == "UNFILLED_SLIPPED":
            return "UNFILLED_SLIPPED"
        if raw == "CANCELLED_FALLING_KNIFE":
            return "REJECTED_KNIFE"
        return "REJECTED_OTHER"

    def _emit_taker_audit(
        self,
        *,
        intent: OrderIntent,
        strat_obj: Any,
        window: MarketWindow,
        signal_btc: BtcSnapshot,
        pre_book: OrderBook,
        post_book: OrderBook,
        signal_ts: float,
        exec_ts: float,
        status: str,
        fill: Fill | None,
    ) -> None:
        try:
            key = (window.slug, intent.strategy_name)
            attempt_idx = self._audit_attempt_counts.get(key, 0) + 1
            self._audit_attempt_counts[key] = attempt_idx

            elapsed = max(0.0, signal_ts - window.window_start_ts)
            remaining = max(0.0, window.window_end_ts - signal_ts)
            z_scale = float(getattr(strat_obj, "z_scale", 1.0)) if strat_obj is not None else 1.0
            z_up, p_up = compute_up_z_and_prob(signal_btc, window, signal_ts, z_scale=z_scale)
            p_hat = p_up if intent.side == Side.UP else (1.0 - p_up)
            z_score = z_up if intent.side == Side.UP else -z_up

            telemetry = self.btc_feed.get_audit_telemetry(signal_ts)
            top3_depth = sum(lvl.price * lvl.size for lvl in pre_book.asks[:3])
            signal_ask = pre_book.best_ask
            post_ask = post_book.best_ask
            fill_price = fill.price if fill is not None else None
            fee_price = fill_price if fill_price is not None else (signal_ask or intent.price)
            intended_shares = float(intent.shares)
            intended_usd = intended_shares * float(signal_ask if signal_ask is not None else intent.price)
            fee_usd = (
                float(fill.fee)
                if fill is not None
                else calc_audit_fee_usd(intended_shares, float(fee_price))
            )
            momentum = (
                signal_btc.momentum_60s_pct
                if intent.side == Side.UP
                else -signal_btc.momentum_60s_pct
            )

            self.audit.log_signal(
                {
                    "event_ts_ms": int(exec_ts * 1000),
                    "round_id": window.slug,
                    "market_slug": window.slug,
                    "strategy": intent.strategy_name,
                    "attempt_index": attempt_idx,
                    "round_elapsed_sec": round(elapsed, 3),
                    "round_remaining_sec": round(remaining, 3),
                    "time_bucket": time_bucket_for_elapsed(elapsed),
                    "status": status,
                    "side": intent.side.value,
                    "signal_ask": signal_ask,
                    "post_delay_ask": post_ask,
                    "limit_price": intent.price,
                    "fill_price": fill_price,
                    "intended_usd": round(intended_usd, 6),
                    "intended_shares": round(intended_shares, 6),
                    "fee_usd": round(fee_usd, 6),
                    "book_spread": pre_book.spread,
                    "top3_ask_depth_usd": round(top3_depth, 4),
                    "open_price": signal_btc.window_open,
                    "spot_median": signal_btc.spot,
                    "twap_60s": signal_btc.twap_60s,
                    "p_hat": round(p_hat, 6),
                    "z_score": round(z_score, 6),
                    "sigma_60m": signal_btc.realized_vol_per_sqrt_sec,
                    "sigma_5m_shadow": telemetry.get("sigma_5m_shadow"),
                    "momentum_60s": round(momentum, 6),
                    "exchange_spread_bps": telemetry.get("exchange_spread_bps"),
                }
            )
        except Exception as exc:
            logger.debug("Audit signal log skipped: %s", exc)

    def _emit_round_audit(
        self,
        window: MarketWindow,
        close_snapshot: BtcSnapshot | None,
        winner: Side,
    ) -> None:
        try:
            open_px = close_snapshot.window_open if close_snapshot is not None else 0.0
            twap_final = close_snapshot.twap_60s if close_snapshot is not None else 0.0
            spot_final = close_snapshot.spot if close_snapshot is not None else 0.0
            if close_snapshot is not None and open_px > 0:
                pred_winner = "UP" if twap_final >= open_px else "DOWN"
                margin_bps = abs(twap_final - open_px) / open_px * 10000.0
            else:
                pred_winner = None
                margin_bps = None
            health = self._audit_exchange_health.pop(window.slug, {})
            self.audit.log_round(
                {
                    "round_id": window.slug,
                    "market_slug": window.slug,
                    "round_start_ts": window.window_start_ts,
                    "round_end_ts": window.window_end_ts,
                    "internal_open_price": open_px,
                    "internal_twap_60s_final": twap_final,
                    "internal_spot_final": spot_final,
                    "internal_predicted_winner": pred_winner,
                    "internal_margin_bps": round(margin_bps, 4) if margin_bps is not None else None,
                    "exchange_health": health,
                    "polymarket_winner": winner.value,
                    "polymarket_open_price": None,
                    "chainlink_final_price": None,
                    "basis_usd": None,
                    "basis_bps": None,
                    "direction_mismatch": bool(pred_winner is not None and pred_winner != winner.value),
                }
            )
        except Exception as exc:
            logger.debug("Audit round log skipped: %s", exc)
