"""Polymarket CLOB REST snapshot & WebSocket live orderbook feed."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any

import httpx
import websockets

from poly_btc5m.models import MarketWindow, OrderBook, PriceLevel, Side

logger = logging.getLogger(__name__)

CLOB_REST_URL = "https://clob.polymarket.com"
CLOB_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
DEFAULT_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X) poly-btc5m/0.1"}


def parse_levels(raw_levels: list[dict[str, Any]]) -> list[PriceLevel]:
    """Convert raw CLOB level dicts into PriceLevel objects."""
    levels: list[PriceLevel] = []
    for item in raw_levels:
        try:
            p = float(item["price"])
            s = float(item["size"])
            if s > 0 and 0.0 < p < 1.0:
                levels.append(PriceLevel(price=p, size=s))
        except (KeyError, TypeError, ValueError):
            continue
    return levels


class ClobOrderBookFeed:
    """Maintains sorted live OrderBooks and trade prints for UP & DOWN outcome tokens."""

    def __init__(self, rest_url: str = CLOB_REST_URL, ws_url: str = CLOB_WS_URL) -> None:
        self.rest_url = rest_url.rstrip("/")
        self.ws_url = ws_url
        self._http = httpx.AsyncClient(
            base_url=self.rest_url,
            headers=DEFAULT_HEADERS,
            timeout=8.0,
        )
        self._books: dict[str, OrderBook] = {}
        self._window: MarketWindow | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._ws_connected = False
        self._last_msg_ts: float = 0.0
        self._recent_trades: dict[str, list[tuple[float, str, float]]] = {}

    @property
    def is_connected(self) -> bool:
        return self._ws_connected

    async def close(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self._http.aclose()

    async def set_window(self, window: MarketWindow) -> None:
        """Rotate subscription to a new 5-minute window and bootstrap REST snapshots."""
        if self._window and self._window.slug == window.slug:
            return
        self._window = window
        self._books = {
            window.up_token_id: OrderBook(token_id=window.up_token_id),
            window.down_token_id: OrderBook(token_id=window.down_token_id),
        }
        self._recent_trades = {
            window.up_token_id: [],
            window.down_token_id: [],
        }

        await asyncio.gather(
            self.refresh_rest_book(window.up_token_id),
            self.refresh_rest_book(window.down_token_id),
            return_exceptions=True,
        )

        # Restart WS loop so subscription switches cleanly to the new asset IDs
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._stop_event.clear()
        self._task = asyncio.create_task(self._ws_loop(window))

    async def refresh_rest_book(self, token_id: str) -> OrderBook | None:
        """Fetch and sort a full REST /book snapshot for a token."""
        try:
            resp = await self._http.get("/book", params={"token_id": token_id})
            resp.raise_for_status()
            payload = resp.json()
            book = OrderBook(
                token_id=token_id,
                bids=parse_levels(payload.get("bids") or []),
                asks=parse_levels(payload.get("asks") or []),
                timestamp=time.time(),
            )
            book.normalize()
            existing = self._books.get(token_id)
            if existing is not None:
                book.last_trade_price = existing.last_trade_price
                book.last_trade_ts = existing.last_trade_ts
            self._books[token_id] = book
            return book
        except Exception as exc:
            logger.warning("CLOB REST book refresh failed for %s: %s", token_id[:12], exc)
            return None

    def get_book(self, side: Side) -> OrderBook | None:
        if self._window is None:
            return None
        tid = self._window.token_for_side(side)
        return self._books.get(tid)

    def pop_recent_trades(self, side: Side) -> list[tuple[float, str, float]]:
        """Return and clear recent (price, side, timestamp) prints since the last check."""
        if self._window is None:
            return []
        tid = self._window.token_for_side(side)
        trades = self._recent_trades.get(tid, [])
        self._recent_trades[tid] = []
        return trades

    async def _ws_loop(self, window: MarketWindow) -> None:
        token_ids = [window.up_token_id, window.down_token_id]
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(
                    self.ws_url,
                    ping_interval=None,
                    additional_headers={"User-Agent": DEFAULT_HEADERS["User-Agent"]},
                ) as ws:
                    self._ws_connected = True
                    backoff = 1.0
                    self._last_msg_ts = time.time()
                    await ws.send(json.dumps({"assets_ids": token_ids, "type": "market"}))

                    ping_task = asyncio.create_task(self._ping_loop(ws))
                    try:
                        while not self._stop_event.is_set():
                            raw = await asyncio.wait_for(ws.recv(), timeout=20.0)
                            self._last_msg_ts = time.time()
                            if raw == "PONG":
                                continue
                            self._handle_raw_message(raw)
                    finally:
                        ping_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await ping_task
            except asyncio.CancelledError:
                self._ws_connected = False
                raise
            except Exception as exc:
                self._ws_connected = False
                logger.debug("CLOB WS reconnecting after error: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 10.0)
                # Re-sync REST snapshot on reconnect
                await asyncio.gather(
                    self.refresh_rest_book(window.up_token_id),
                    self.refresh_rest_book(window.down_token_id),
                    return_exceptions=True,
                )

    async def _ping_loop(self, ws: Any) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(10.0)
            await ws.send("PING")

    def _handle_raw_message(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return

        events = payload if isinstance(payload, list) else [payload]
        for ev in events:
            if not isinstance(ev, dict):
                continue
            self._apply_event(ev)

    def _apply_event(self, ev: dict[str, Any]) -> None:
        event_type = ev.get("event_type") or ev.get("type")
        asset_id = ev.get("asset_id")

        if event_type == "book" and asset_id in self._books:
            book = OrderBook(
                token_id=asset_id,
                bids=parse_levels(ev.get("bids") or []),
                asks=parse_levels(ev.get("asks") or []),
                timestamp=time.time(),
                last_trade_price=self._books[asset_id].last_trade_price,
                last_trade_ts=self._books[asset_id].last_trade_ts,
            )
            book.normalize()
            self._books[asset_id] = book
            return

        if event_type == "price_change":
            changes = ev.get("price_changes") or ev.get("changes") or []
            if not changes and asset_id:
                changes = [ev]
            for ch in changes:
                tid = ch.get("asset_id") or asset_id
                if tid not in self._books:
                    continue
                try:
                    price = float(ch["price"])
                    size = float(ch["size"])
                    side_str = str(ch.get("side", "")).upper()
                except (KeyError, TypeError, ValueError):
                    continue
                self._upsert_level(self._books[tid], side_str, price, size)
            return

        if event_type == "last_trade_price" and asset_id in self._books:
            try:
                price = float(ev["price"])
            except (KeyError, TypeError, ValueError):
                return
            trade_side = str(ev.get("side") or "").upper()
            now = time.time()
            book = self._books[asset_id]
            book.last_trade_price = price
            book.last_trade_ts = now
            self._recent_trades.setdefault(asset_id, []).append((price, trade_side, now))

    @staticmethod
    def _upsert_level(book: OrderBook, side_str: str, price: float, size: float) -> None:
        target = book.bids if side_str == "BUY" else book.asks if side_str == "SELL" else None
        if target is None:
            return
        updated = [lvl for lvl in target if abs(lvl.price - price) > 1e-9]
        if size > 0 and 0.0 < price < 1.0:
            updated.append(PriceLevel(price=price, size=size))
        if side_str == "BUY":
            book.bids = updated
        else:
            book.asks = updated
        book.timestamp = time.time()
        book.normalize()
