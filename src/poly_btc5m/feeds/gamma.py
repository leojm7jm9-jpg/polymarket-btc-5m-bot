"""Polymarket Gamma API discovery and resolution client for 5-minute BTC markets."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx

from poly_btc5m.models import FeeSchedule, MarketWindow, Side

GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
DEFAULT_HEADERS = {"User-Agent": "poly-btc5m/0.1 (Mozilla/5.0 compatible)"}


def current_window_start_ts(now: float | None = None) -> int:
    """Return the 300-second aligned Unix timestamp for the active 5m window."""
    ts = int(time.time() if now is None else now)
    return (ts // 300) * 300


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


class GammaClient:
    """Async client for Gamma event discovery and market resolution checks."""

    def __init__(self, base_url: str = GAMMA_BASE_URL, timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers=DEFAULT_HEADERS,
            timeout=timeout,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_window(self, window_start_ts: int) -> MarketWindow | None:
        """Fetch a specific 5-minute BTC Up/Down market by its start timestamp."""
        slug = f"btc-updown-5m-{window_start_ts}"
        resp = await self._client.get("/events", params={"slug": slug})
        resp.raise_for_status()
        events = resp.json()
        if not events:
            return None

        event = events[0]
        markets = event.get("markets") or []
        if not markets:
            return None
        m = markets[0]

        outcomes = [str(o).strip().lower() for o in _parse_json_list(m.get("outcomes"))]
        token_ids = [str(t) for t in _parse_json_list(m.get("clobTokenIds"))]
        if len(outcomes) < 2 or len(token_ids) < 2:
            return None

        try:
            up_idx = outcomes.index("up")
            down_idx = outcomes.index("down")
        except ValueError:
            up_idx, down_idx = 0, 1

        fee_raw = m.get("feeSchedule") or {}
        if isinstance(fee_raw, str):
            try:
                fee_raw = json.loads(fee_raw)
            except json.JSONDecodeError:
                fee_raw = {}

        schedule = FeeSchedule(
            rate=float(fee_raw.get("rate", 0.05)),
            exponent=float(fee_raw.get("exponent", 1.0)),
            taker_only=bool(fee_raw.get("takerOnly", True)),
            rebate_rate=float(fee_raw.get("rebateRate", 0.2)),
        )

        return MarketWindow(
            slug=slug,
            title=str(event.get("title") or slug),
            condition_id=str(m.get("conditionId") or ""),
            up_token_id=token_ids[up_idx],
            down_token_id=token_ids[down_idx],
            window_start_ts=window_start_ts,
            window_end_ts=window_start_ts + 300,
            order_min_size=float(m.get("orderMinSize") or 5.0),
            tick_size=float(m.get("orderPriceMinTickSize") or 0.01),
            fee_schedule=schedule,
            resolution_source=str(m.get("resolutionSource") or ""),
        )

    async def fetch_current_window(self, now: float | None = None) -> MarketWindow | None:
        """Fetch the currently active 5-minute BTC Up/Down window."""
        ts = current_window_start_ts(now)
        window = await self.fetch_window(ts)
        if window is not None:
            return window
        # Fallback: try previous or next window in case Gamma lags slightly at boundary
        return await self.fetch_window(ts + 300)

    async def fetch_resolution(self, slug: str) -> Side | None:
        """Check whether a finished market has officially resolved on Gamma.

        Returns Side.UP, Side.DOWN, or None if not yet finalized.
        """
        resp = await self._client.get("/events", params={"slug": slug})
        resp.raise_for_status()
        events = resp.json()
        if not events:
            return None
        markets = events[0].get("markets") or []
        if not markets:
            return None
        m = markets[0]
        outcomes = [str(o).strip().lower() for o in _parse_json_list(m.get("outcomes"))]
        prices = _parse_json_list(m.get("outcomePrices"))
        if len(outcomes) < 2 or len(prices) < 2:
            return None

        try:
            up_idx = outcomes.index("up")
            down_idx = outcomes.index("down")
        except ValueError:
            up_idx, down_idx = 0, 1

        try:
            up_p = float(prices[up_idx])
            down_p = float(prices[down_idx])
        except (TypeError, ValueError):
            return None

        if up_p >= 0.99 and down_p <= 0.01:
            return Side.UP
        if down_p >= 0.99 and up_p <= 0.01:
            return Side.DOWN
        return None
