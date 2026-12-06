"""1-second JSONL market snapshot & top-5 orderbook recorder for future BTC 5m real-tick replay."""

from __future__ import annotations

import json
import os
from typing import IO

from poly_btc5m.models import BtcSnapshot, MarketWindow, OrderBook


class MarketSnapshotRecorder:
    """Appends compact 1-second snapshots of BTC feeds and top-5 CLOB books to JSONL."""

    def __init__(self, path: str, min_interval_sec: float = 1.0) -> None:
        self.path = path
        self.min_interval_sec = max(0.1, float(min_interval_sec))
        self._last_write_ts: float = 0.0
        self._fh: IO[str] | None = None
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._fh = open(path, "a", encoding="utf-8")

    def close(self) -> None:
        if self._fh is not None:
            self._fh.flush()
            self._fh.close()
            self._fh = None

    @staticmethod
    def _encode_book(book: OrderBook, depth: int = 5) -> dict[str, object]:
        return {
            "token_id": book.token_id,
            "tick": getattr(book, "tick_size", None),
            "bids": [[lvl.price, lvl.size] for lvl in book.bids[:depth]],
            "asks": [[lvl.price, lvl.size] for lvl in book.asks[:depth]],
        }

    def record_tick(
        self,
        now: float,
        window: MarketWindow,
        snap: BtcSnapshot,
        up_book: OrderBook,
        down_book: OrderBook,
    ) -> bool:
        if self._fh is None:
            return False
        if (now - self._last_write_ts) < self.min_interval_sec - 1e-6:
            return False
        self._last_write_ts = now

        payload = {
            "ts": round(now, 3),
            "w": {
                "slug": window.slug,
                "title": window.title,
                "start": window.window_start_ts,
                "end": window.window_end_ts,
                "fee_rate": window.fee_schedule.rate,
                "fee_exp": window.fee_schedule.exponent,
                "tick": window.tick_size,
                "min_sz": window.order_min_size,
            },
            "s": {
                "spot": snap.spot,
                "twap": snap.twap_60s,
                "open": snap.window_open,
                "vol": snap.realized_vol_per_sqrt_sec,
                "vol_5m": snap.vol_5m_per_sqrt_sec,
                "src": snap.source,
                "basis": snap.basis_offset,
                "bn_v10": snap.binance_velocity_10s_pct,
                "mom_60s": snap.momentum_60s_pct,
                "rsi_14": snap.rsi_14,
                "bb_pct_b": snap.bb_pct_b,
            },
            "up": self._encode_book(up_book),
            "dn": self._encode_book(down_book),
        }
        self._fh.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self._fh.flush()
        return True
