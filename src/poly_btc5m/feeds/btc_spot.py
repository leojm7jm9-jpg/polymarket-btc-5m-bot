"""Live BTC USD median spot oracle (Coinbase + Kraken + Bitstamp + Binance basis fallback)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import statistics
import time
from collections import deque

import httpx
import websockets

from poly_btc5m.indicators import compute_rsi_and_bb_pct_b
from poly_btc5m.models import BtcSnapshot

logger = logging.getLogger(__name__)

BINANCE_WS_URL = "wss://stream.binance.com:9443/ws/btcusdt@aggTrade"
BINANCE_REST_KLINES = "https://api.binance.com/api/v3/klines"
BINANCE_REST_TICKER = "https://api.binance.com/api/v3/ticker/price"

COINBASE_WS_URL = "wss://ws-feed.exchange.coinbase.com"
COINBASE_REST_TICKER = "https://api.exchange.coinbase.com/products/BTC-USD/ticker"
COINBASE_REST_CANDLES = "https://api.exchange.coinbase.com/products/BTC-USD/candles"

KRAKEN_WS_URL = "wss://ws.kraken.com/v2"
KRAKEN_REST_OHLC = "https://api.kraken.com/0/public/OHLC"

BITSTAMP_WS_URL = "wss://ws.bitstamp.net"
BITSTAMP_REST_TICKER = "https://www.bitstamp.net/api/v2/ticker/btcusd/"

# Reasonable bounds for per-sqrt-second BTC log-return volatility
DEFAULT_VOL_PER_SQRT_SEC = 0.00035
MIN_VOL_PER_SQRT_SEC = 0.00026
MAX_VOL_PER_SQRT_SEC = 0.00250

BASIS_EMA_ALPHA = 0.05
COINBASE_STALE_SEC = 8.0


class BtcSpotFeed:
    """Streams live BTC/USD median across Coinbase, Kraken, and Bitstamp with Binance fallback."""

    def __init__(self) -> None:
        self._http = httpx.AsyncClient(
            headers={"User-Agent": "poly-btc5m/0.5"},
            timeout=8.0,
        )
        self._ticks: deque[tuple[float, float]] = deque(maxlen=6000)
        self._second_samples: deque[tuple[int, float]] = deque(maxlen=300)
        self._minute_closes: dict[int, float] = {}
        self._window_opens: dict[int, float] = {}
        self._current_price: float | None = None
        self._last_update_ts: float = 0.0
        self._source: str = "none"

        self._usd_quotes: dict[str, tuple[float, float]] = {}
        self._binance_price: float | None = None
        self._binance_ts: float = 0.0
        self._binance_ticks: deque[tuple[float, float]] = deque(maxlen=1200)
        self._basis_offset: float = 0.0
        self._basis_initialized: bool = False

        self._last_exchange_ts: dict[str, float] = {}
        self._max_gap_ms: dict[str, float] = {
            "coinbase": 0.0,
            "kraken": 0.0,
            "bitstamp": 0.0,
            "binance": 0.0,
        }
        self._disconnect_counts: dict[str, int] = {
            "coinbase": 0,
            "kraken": 0,
            "bitstamp": 0,
            "binance": 0,
        }

        self._tasks: list[asyncio.Task[None]] = []
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        if self._tasks:
            return
        self._stop_event.clear()
        await self._bootstrap_rest()
        self._tasks = [
            asyncio.create_task(self._coinbase_loop()),
            asyncio.create_task(self._kraken_loop()),
            asyncio.create_task(self._bitstamp_loop()),
            asyncio.create_task(self._binance_loop()),
        ]

    async def close(self) -> None:
        self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        await self._http.aclose()

    async def _fetch_coinbase_opens(self) -> dict[int, float]:
        opens: dict[int, float] = {}
        try:
            resp = await self._http.get(COINBASE_REST_CANDLES, params={"granularity": 60})
            if resp.status_code == 200:
                for c in resp.json():
                    ts = int(c[0])
                    low_px, high_px, open_px, close_px = float(c[1]), float(c[2]), float(c[3]), float(c[4])
                    self._minute_closes[ts] = close_px
                    # Polymarket resolves against 60s TWAP at window_start_ts -> [w_start-60, w_start]
                    if (ts + 60) % 300 == 0:
                        opens[ts + 60] = (open_px + high_px + low_px + close_px) / 4.0
                if len(self._minute_closes) > 100:
                    for old_ts in sorted(self._minute_closes)[:-90]:
                        self._minute_closes.pop(old_ts, None)
        except Exception as exc:
            logger.debug("Coinbase 1m candles fetch failed: %s", exc)
        return opens

    async def _fetch_kraken_opens(self) -> dict[int, float]:
        opens: dict[int, float] = {}
        try:
            resp = await self._http.get(KRAKEN_REST_OHLC, params={"pair": "XBTUSD", "interval": 1})
            if resp.status_code == 200:
                rows = (resp.json().get("result") or {}).get("XXBTZUSD") or []
                for row in rows:
                    ts = int(row[0])
                    if (ts + 60) % 300 == 0:
                        o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
                        opens[ts + 60] = (o + h + l + c) / 4.0
        except Exception as exc:
            logger.debug("Kraken 1m OHLC fetch failed: %s", exc)
        return opens

    def _merge_window_opens(self, cb_opens: dict[int, float], kr_opens: dict[int, float]) -> None:
        for ts in set(cb_opens) | set(kr_opens):
            if ts in self._window_opens:
                continue
            vals = [v for v in (cb_opens.get(ts), kr_opens.get(ts)) if v is not None]
            if vals:
                self._window_opens[ts] = statistics.median(vals)

    async def _bootstrap_rest(self) -> None:
        """Bootstrap true BTC-USD open/spot across Coinbase, Kraken, Bitstamp + Binance basis."""
        cb_opens, kr_opens, cb_t, bs_t, bn_t = await asyncio.gather(
            self._fetch_coinbase_opens(),
            self._fetch_kraken_opens(),
            self._http.get(COINBASE_REST_TICKER),
            self._http.get(BITSTAMP_REST_TICKER),
            self._http.get(BINANCE_REST_TICKER, params={"symbol": "BTCUSDT"}),
            return_exceptions=True,
        )
        self._merge_window_opens(
            cb_opens if isinstance(cb_opens, dict) else {},
            kr_opens if isinstance(kr_opens, dict) else {},
        )

        now = time.time()
        if not isinstance(cb_t, Exception) and cb_t.status_code == 200:
            with contextlib.suppress(KeyError, TypeError, ValueError):
                self._on_usd_tick("coinbase", float(cb_t.json()["price"]), now, source_label="coinbase-rest")
        if not isinstance(bs_t, Exception) and bs_t.status_code == 200:
            with contextlib.suppress(KeyError, TypeError, ValueError):
                self._on_usd_tick("bitstamp", float(bs_t.json()["last"]), now, source_label="bitstamp-rest")
        if not isinstance(bn_t, Exception) and bn_t.status_code == 200:
            with contextlib.suppress(KeyError, TypeError, ValueError):
                self._on_binance_tick(float(bn_t.json()["price"]), now, source="binance-rest-adj")

    async def ensure_window_open(self, window_start_ts: int) -> float | None:
        """Return or fetch the median BTC-USD price anchored at `window_start_ts`."""
        if window_start_ts in self._window_opens:
            return self._window_opens[window_start_ts]

        cb_opens, kr_opens = await asyncio.gather(
            self._fetch_coinbase_opens(),
            self._fetch_kraken_opens(),
        )
        self._merge_window_opens(cb_opens, kr_opens)
        if window_start_ts in self._window_opens:
            return self._window_opens[window_start_ts]

        # Fallback: Binance 1m kline for [window_start_ts - 60, window_start_ts] adjusted by basis_offset
        try:
            resp = await self._http.get(
                BINANCE_REST_KLINES,
                params={
                    "symbol": "BTCUSDT",
                    "interval": "1m",
                    "startTime": (window_start_ts - 60) * 1000,
                    "limit": 1,
                },
            )
            resp.raise_for_status()
            klines = resp.json()
            if klines:
                k = klines[0]
                ohlc4 = (float(k[1]) + float(k[2]) + float(k[3]) + float(k[4])) / 4.0
                adj_open = ohlc4 - self._basis_offset
                self._window_opens[window_start_ts] = adj_open
                return adj_open
        except Exception:
            pass

        if self._current_price is not None:
            self._window_opens[window_start_ts] = self._current_price
            return self._current_price
        return None

    def snapshot(self, window_start_ts: int) -> BtcSnapshot | None:
        """Return current USD median spot, in-window 60s TWAP, open price, vol, basis & velocity."""
        if self._current_price is None:
            return None

        now = time.time()
        # Never mix ticks from the previous 5m window into the current window's TWAP
        twap = self._compute_twap(now, horizon_sec=60.0, min_ts=float(window_start_ts))
        vol = self._compute_realized_vol()
        rsi_14, bb_pct_b = compute_rsi_and_bb_pct_b(self._minute_closes, now, self._current_price)
        w_open = self._window_opens.get(window_start_ts)
        if w_open is None:
            w_open = self._current_price
            self._window_opens[window_start_ts] = w_open

        return BtcSnapshot(
            spot=self._current_price,
            twap_60s=twap,
            window_open=w_open,
            realized_vol_per_sqrt_sec=vol,
            source=self._source,
            timestamp=self._last_update_ts,
            basis_offset=self._basis_offset,
            binance_velocity_10s_pct=self._compute_binance_velocity(now, lookback_sec=10.0),
            momentum_60s_pct=self._compute_momentum_60s(now),
            vol_5m_per_sqrt_sec=self._compute_vol_5m(),
            rsi_14=rsi_14,
            bb_pct_b=bb_pct_b,
        )

    def _update_basis(self, binance_px: float, usd_px: float) -> float:
        """Update EMA of (Binance BTCUSDT - USD Median) basis."""
        diff = binance_px - usd_px
        if not self._basis_initialized:
            self._basis_offset = diff
            self._basis_initialized = True
        else:
            self._basis_offset = (
                (1.0 - BASIS_EMA_ALPHA) * self._basis_offset + BASIS_EMA_ALPHA * diff
            )
        return self._basis_offset

    def _fresh_usd_prices(self, now: float) -> list[float]:
        return [
            px
            for px, q_ts in self._usd_quotes.values()
            if (now - q_ts) <= COINBASE_STALE_SEC
        ]

    def _track_exchange_gap(self, exchange: str, ts: float) -> None:
        prev = self._last_exchange_ts.get(exchange)
        if prev is not None and ts > prev:
            gap_ms = (ts - prev) * 1000.0
            if gap_ms > self._max_gap_ms.get(exchange, 0.0):
                self._max_gap_ms[exchange] = gap_ms
        self._last_exchange_ts[exchange] = ts

    def _compute_vol_5m(self) -> float | None:
        samples = list(self._second_samples)
        if len(samples) < 15:
            return None
        scaled_returns: list[float] = []
        for i in range(1, len(samples)):
            t0, p0 = samples[i - 1]
            t1, p1 = samples[i]
            dt = t1 - t0
            if dt <= 0 or p0 <= 0 or p1 <= 0:
                continue
            scaled_returns.append(math.log(p1 / p0) / math.sqrt(dt))
        if len(scaled_returns) < 10:
            return None
        mean = sum(scaled_returns) / len(scaled_returns)
        var = sum((r - mean) ** 2 for r in scaled_returns) / len(scaled_returns)
        return math.sqrt(max(var, 0.0))

    def get_audit_telemetry(self, now: float) -> dict[str, float | None]:
        """Read-only shadow telemetry for audit logging (never alters pricing/vol)."""
        sigma_5m_shadow = self._compute_vol_5m()
        fresh = self._fresh_usd_prices(now)
        spread_bps: float | None = None
        if len(fresh) >= 2:
            med = statistics.median(fresh)
            if med > 0:
                spread_bps = ((max(fresh) - min(fresh)) / med) * 10000.0
        return {
            "sigma_5m_shadow": sigma_5m_shadow,
            "exchange_spread_bps": spread_bps,
        }

    def pop_exchange_health(self) -> dict[str, dict[str, float | int]]:
        """Return per-exchange max gap (ms) and disconnect counts, then reset."""
        health = {
            ex: {
                "max_gap_ms": round(self._max_gap_ms.get(ex, 0.0), 1),
                "disconnects": int(self._disconnect_counts.get(ex, 0)),
            }
            for ex in ("coinbase", "kraken", "bitstamp", "binance")
        }
        for ex in self._max_gap_ms:
            self._max_gap_ms[ex] = 0.0
            self._disconnect_counts[ex] = 0
        return health

    def _on_usd_tick(self, exchange: str, price: float, ts: float, source_label: str) -> None:
        self._track_exchange_gap(exchange, ts)
        self._usd_quotes[exchange] = (price, ts)
        fresh = self._fresh_usd_prices(ts)
        median_px = statistics.median(fresh) if fresh else price
        self._source = f"usd-median({len(fresh)})" if len(fresh) >= 2 else source_label
        if self._binance_price is not None and (ts - self._binance_ts) <= COINBASE_STALE_SEC:
            self._update_basis(self._binance_price, median_px)
        self._record_tick(median_px, ts)

    def _on_coinbase_tick(self, price: float, ts: float, source: str = "coinbase-ws") -> None:
        self._on_usd_tick("coinbase", price, ts, source_label=source)

    def _on_binance_tick(self, price: float, ts: float, source: str = "binance-ws-adj") -> None:
        self._track_exchange_gap("binance", ts)
        self._binance_price = price
        self._binance_ts = ts
        self._binance_ticks.append((ts, price))
        fresh_usd = self._fresh_usd_prices(ts)
        if fresh_usd:
            self._update_basis(price, statistics.median(fresh_usd))
            return
        # All USD feeds missing or stale -> use basis-adjusted Binance as fallback
        adjusted = price - self._basis_offset
        self._source = source
        self._record_tick(adjusted, ts)

    def _compute_binance_velocity(self, now: float, lookback_sec: float = 10.0) -> float:
        """Compute short-horizon percentage move on Binance BTCUSDT over the last <=10s."""
        if not self._binance_ticks or self._binance_price is None:
            return 0.0
        if (now - self._binance_ts) > COINBASE_STALE_SEC:
            return 0.0
        cutoff = now - lookback_sec
        base_px: float | None = None
        base_ts: float = 0.0
        for ts, px in self._binance_ticks:
            if ts >= cutoff:
                base_px = px
                base_ts = ts
                break
        if base_px is None or base_px <= 0 or (self._binance_ts - base_ts) < 1.5:
            return 0.0
        return (self._binance_price - base_px) / base_px

    def _record_tick(self, price: float, ts: float) -> None:
        self._current_price = price
        self._last_update_ts = ts
        self._ticks.append((ts, price))

        sec = int(ts)
        if not self._second_samples or self._second_samples[-1][0] != sec:
            self._second_samples.append((sec, price))
        else:
            self._second_samples[-1] = (sec, price)

        aligned = (sec // 300) * 300
        if aligned not in self._window_opens and (sec - aligned) <= 5:
            pre_ticks = [px for t, px in self._ticks if (aligned - 60) <= t <= aligned]
            if len(pre_ticks) >= 10:
                self._window_opens[aligned] = sum(pre_ticks) / len(pre_ticks)
            else:
                self._window_opens[aligned] = price

        min_ts = (sec // 60) * 60
        self._minute_closes[min_ts] = price
        if len(self._minute_closes) > 100:
            for old_ts in sorted(self._minute_closes)[:-90]:
                self._minute_closes.pop(old_ts, None)

    def _compute_momentum_60s(self, now: float, lookback_sec: float = 60.0) -> float:
        """Compute recent 60s USD percentage move from live ticks (0.0 if < 15s span)."""
        if self._current_price is None or not self._ticks:
            return 0.0
        cutoff = now - lookback_sec
        base_px: float | None = None
        base_ts: float = 0.0
        for ts, px in self._ticks:
            if ts >= cutoff:
                base_px = px
                base_ts = ts
                break
        if base_px is None or base_px <= 0 or (self._last_update_ts - base_ts) < 15.0:
            return 0.0
        return (self._current_price - base_px) / base_px

    def _compute_twap(self, now: float, horizon_sec: float = 60.0, min_ts: float = 0.0) -> float:
        cutoff = max(now - horizon_sec, min_ts)
        recent = [px for ts, px in self._ticks if ts >= cutoff]
        if not recent:
            return self._current_price or 0.0
        return sum(recent) / len(recent)

    def _compute_realized_vol(self) -> float:
        vol_60m: float | None = None
        if len(self._minute_closes) >= 20:
            pts = sorted(self._minute_closes.items())[-61:]
            m_rets: list[float] = []
            for i in range(1, len(pts)):
                t0, p0 = pts[i - 1]
                t1, p1 = pts[i]
                dt = t1 - t0
                if 0 < dt <= 300 and p0 > 0 and p1 > 0:
                    m_rets.append(math.log(p1 / p0) / math.sqrt(dt))
            if len(m_rets) >= 15:
                mean_m = sum(m_rets) / len(m_rets)
                var_m = sum((r - mean_m) ** 2 for r in m_rets) / max(1, len(m_rets) - 1)
                vol_60m = math.sqrt(max(var_m, 0.0))

        vol_5m = self._compute_vol_5m()

        candidates = [v for v in (vol_5m, vol_60m) if v is not None]
        if not candidates:
            return DEFAULT_VOL_PER_SQRT_SEC
        vol = max(candidates)
        return min(MAX_VOL_PER_SQRT_SEC, max(MIN_VOL_PER_SQRT_SEC, vol))

    async def _coinbase_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(COINBASE_WS_URL, ping_interval=20.0) as ws:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "subscribe",
                                "product_ids": ["BTC-USD"],
                                "channels": ["ticker"],
                            }
                        )
                    )
                    backoff = 1.0
                    while not self._stop_event.is_set():
                        raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
                        data = json.loads(raw)
                        if data.get("type") == "ticker" and "price" in data:
                            px = float(data["price"])
                            self._on_usd_tick("coinbase", px, time.time(), source_label="coinbase-ws")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._disconnect_counts["coinbase"] += 1
                logger.debug("Coinbase WS stream stopped: %s", exc)
                if not self._stop_event.is_set():
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2.0, 10.0)

    async def _kraken_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(KRAKEN_WS_URL, ping_interval=20.0) as ws:
                    await ws.send(
                        json.dumps(
                            {
                                "method": "subscribe",
                                "params": {"channel": "ticker", "symbol": ["BTC/USD"]},
                            }
                        )
                    )
                    backoff = 1.0
                    while not self._stop_event.is_set():
                        raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
                        data = json.loads(raw)
                        if data.get("channel") == "ticker" and data.get("data"):
                            px = float(data["data"][0]["last"])
                            self._on_usd_tick("kraken", px, time.time(), source_label="kraken-ws")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._disconnect_counts["kraken"] += 1
                logger.debug("Kraken WS stream stopped: %s", exc)
                if not self._stop_event.is_set():
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2.0, 10.0)

    async def _bitstamp_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(BITSTAMP_WS_URL, ping_interval=20.0) as ws:
                    await ws.send(
                        json.dumps(
                            {
                                "event": "bts:subscribe",
                                "data": {"channel": "live_trades_btcusd"},
                            }
                        )
                    )
                    backoff = 1.0
                    while not self._stop_event.is_set():
                        raw = await asyncio.wait_for(ws.recv(), timeout=20.0)
                        data = json.loads(raw)
                        if data.get("event") == "trade" and data.get("data"):
                            px = float(data["data"]["price"])
                            self._on_usd_tick("bitstamp", px, time.time(), source_label="bitstamp-ws")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._disconnect_counts["bitstamp"] += 1
                logger.debug("Bitstamp WS stream stopped: %s", exc)
                if not self._stop_event.is_set():
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2.0, 10.0)

    async def _binance_loop(self) -> None:
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(BINANCE_WS_URL, ping_interval=20.0) as ws:
                    backoff = 1.0
                    while not self._stop_event.is_set():
                        raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
                        data = json.loads(raw)
                        px = float(data["p"])
                        self._on_binance_tick(px, time.time(), source="binance-ws-adj")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._disconnect_counts["binance"] += 1
                logger.debug("Binance WS stream stopped: %s", exc)
                if not self._stop_event.is_set():
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2.0, 10.0)
