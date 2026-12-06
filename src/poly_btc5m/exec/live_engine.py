"""Phase 2 live USDC execution engine using py-clob-client with strict single-strategy & risk gates."""

from __future__ import annotations

import logging
import sys
import uuid

from poly_btc5m.config import BotConfig
from poly_btc5m.models import MarketWindow, OrderBook, OrderIntent, OrderType, RestingOrder, Side, StrategyState
from poly_btc5m.risk import RiskManager
from poly_btc5m.storage import TradeStore

logger = logging.getLogger(__name__)

CLOB_HOST = "https://clob.polymarket.com"
POLYGON_CHAIN_ID = 137


class LiveExecutionEngine:
    """Explicit opt-in live Polymarket CLOB order router for a single validated strategy."""

    def __init__(
        self,
        config: BotConfig,
        strategy_name: str,
        state: StrategyState,
        risk: RiskManager,
        store: TradeStore,
        skip_confirm: bool = False,
    ) -> None:
        if config.mode != "live":
            raise RuntimeError("LiveExecutionEngine requires mode='live'")
        if len(config.strategies) != 1 or config.strategies[0] != strategy_name:
            raise RuntimeError("Live mode strictly allows exactly ONE strategy at a time.")
        self._validate_env(config)
        if not skip_confirm:
            self._require_interactive_confirmation(config, strategy_name)

        self.config = config
        self.strategy_name = strategy_name
        self.states = {strategy_name: state}
        self.risk = risk
        self.store = store
        self.resting_orders: dict[str, list[RestingOrder]] = {strategy_name: []}
        self.recent_events: list[str] = []
        self._client = self._build_clob_client(config)

    @staticmethod
    def _validate_env(config: BotConfig) -> None:
        missing = []
        if not config.private_key:
            missing.append("POLYMARKET_PRIVATE_KEY")
        if not config.funder:
            missing.append("POLYMARKET_FUNDER")
        if missing:
            raise RuntimeError(
                f"Missing required live credentials in .env: {', '.join(missing)}. "
                "See LIVE_SETUP_CHECKLIST.md."
            )

    @staticmethod
    def _require_interactive_confirmation(config: BotConfig, strategy_name: str) -> None:
        print(
            "\n"
            "============================================================\n"
            "WARNING: LIVE REAL-USDC TRADING MODE\n"
            f"Strategy:          {strategy_name}\n"
            f"Max per window:    ${config.max_per_window_usd:.2f}\n"
            f"Daily loss limit:  ${config.daily_loss_limit_usd:.2f}\n"
            "============================================================\n"
        )
        if not sys.stdin.isatty():
            raise RuntimeError("Live confirmation requires an interactive TTY or explicit --yes flag.")
        answer = input("Type 'LIVE' to confirm real USDC order placement: ").strip()
        if answer != "LIVE":
            raise RuntimeError("Live mode aborted by user.")

    @staticmethod
    def _build_clob_client(config: BotConfig):
        try:
            from py_clob_client.client import ClobClient
            from py_clob_client.clob_types import ApiCreds
        except ImportError as exc:
            raise RuntimeError(
                "py-clob-client is not installed. Run: uv sync --extra live"
            ) from exc

        client = ClobClient(
            CLOB_HOST,
            key=config.private_key,
            chain_id=POLYGON_CHAIN_ID,
            signature_type=config.signature_type,
            funder=config.funder,
        )
        if config.api_key and config.api_secret and config.api_passphrase:
            client.set_api_creds(
                ApiCreds(
                    api_key=config.api_key,
                    api_secret=config.api_secret,
                    api_passphrase=config.api_passphrase,
                )
            )
        else:
            client.set_api_creds(client.create_or_derive_api_creds())
        return client

    def get_resting(self, strategy_name: str, window_slug: str | None = None) -> list[RestingOrder]:
        orders = self.resting_orders.get(strategy_name, [])
        if window_slug is None:
            return list(orders)
        return [o for o in orders if o.window_slug == window_slug]

    def cancel_side(self, strategy_name: str, window_slug: str, side: Side, now: float) -> int:
        orders = self.resting_orders.get(strategy_name, [])
        kept: list[RestingOrder] = []
        cancelled = 0
        for o in orders:
            if o.window_slug == window_slug and o.side == side:
                try:
                    self._client.cancel(o.order_id)
                except Exception as exc:
                    logger.warning("Live cancel failed for %s: %s", o.order_id, exc)
                self.store.update_order_status(o.order_id, "CANCELLED", now)
                cancelled += 1
            else:
                kept.append(o)
        self.resting_orders[strategy_name] = kept
        return cancelled

    def cancel_all_for_window(self, window_slug: str, now: float) -> None:
        self.cancel_side(self.strategy_name, window_slug, Side.UP, now)
        self.cancel_side(self.strategy_name, window_slug, Side.DOWN, now)

    def submit_order(
        self,
        intent: OrderIntent,
        window: MarketWindow,
        up_book: OrderBook,
        down_book: OrderBook,
        now: float,
    ) -> RestingOrder | None:
        from py_clob_client.clob_types import OrderArgs, OrderType as ClobOrderType
        from py_clob_client.order_builder.constants import BUY, SELL

        state = self.states[intent.strategy_name]
        resting = self.get_resting(intent.strategy_name, window.slug)
        decision = self.risk.validate_order(intent, state, window, resting, now)
        if not decision.approved or decision.sanitized_intent is None:
            return None

        clean = decision.sanitized_intent
        token_id = window.token_for_side(clean.side)
        order_args = OrderArgs(
            price=clean.price,
            size=clean.shares,
            side=SELL if clean.action == "SELL" else BUY,
            token_id=token_id,
        )
        signed = self._client.create_order(order_args)
        clob_type = (
            ClobOrderType.GTC
            if clean.order_type == OrderType.MAKER_LIMIT
            else ClobOrderType.FAK
        )
        resp = self._client.post_order(signed, clob_type)
        order_id = str((resp or {}).get("orderID") or uuid.uuid4().hex[:12])
        self.store.record_order(
            order_id=order_id,
            strategy_name=clean.strategy_name,
            window_slug=window.slug,
            side=clean.side,
            order_type=clean.order_type,
            price=clean.price,
            shares=clean.shares,
            status="SUBMITTED_LIVE",
            created_at=now,
            reason=clean.reason,
            action=clean.action,
        )
        ro = RestingOrder(
            order_id=order_id,
            strategy_name=clean.strategy_name,
            window_slug=window.slug,
            side=clean.side,
            price=clean.price,
            shares=clean.shares,
            remaining_shares=clean.shares,
            created_at=now,
            reason=clean.reason,
        )
        if clean.order_type == OrderType.MAKER_LIMIT:
            self.resting_orders[clean.strategy_name].append(ro)
        return ro
