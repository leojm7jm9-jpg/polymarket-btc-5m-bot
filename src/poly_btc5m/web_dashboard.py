"""Read-only real-time Web Dashboard for poly-btc5m (Mac & Windows 11 LAN/Tailscale)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from poly_btc5m.audit import compute_calibration_bins, load_jsonl
from poly_btc5m.config import BotConfig
from poly_btc5m.feeds.btc_spot import BtcSpotFeed
from poly_btc5m.feeds.clob_ws import ClobOrderBookFeed
from poly_btc5m.feeds.gamma import GammaClient, current_window_start_ts
from poly_btc5m.models import BtcSnapshot, MarketWindow, OrderBook, Side
from poly_btc5m.strategies.base import estimate_up_probability

logger = logging.getLogger(__name__)

DEFAULT_ACTIVE_STRATEGIES = (
    "spot_fv_managed",
    "spot_fv_aggressive",
    "spot_fv_active",
    "spot_fv_active_compound",
    "spot_fv_balanced",
    "spot_fv_balanced_compound",
    "spot_fv",
)

_BOT_CHECK_CACHE: dict[str, Any] = {"ts": 0.0, "running": False}
_BOT_CHECK_LOCK = threading.Lock()
_CAL_CACHE: dict[str, Any] = {"ts": 0.0, "key": "", "data": None}
_CAL_LOCK = threading.Lock()


def _load_calibration_cached(data_dir: Path) -> dict[str, Any]:
    logs_dir = Path(data_dir).resolve().parent / "logs"
    key = str(logs_dir)
    now = time.time()
    with _CAL_LOCK:
        if _CAL_CACHE["data"] is not None and _CAL_CACHE["key"] == key and (now - float(_CAL_CACHE["ts"])) < 5.0:
            return dict(_CAL_CACHE["data"])
    sigs = load_jsonl(logs_dir / "audit_signals.jsonl")
    rnds = load_jsonl(logs_dir / "audit_rounds.jsonl")
    cal = compute_calibration_bins(sigs, rnds, bin_width=0.05)
    with _CAL_LOCK:
        _CAL_CACHE["ts"] = now
        _CAL_CACHE["key"] = key
        _CAL_CACHE["data"] = cal
    return cal


def _read_live_status(data_dir: Path) -> dict[str, Any]:
    p = Path(data_dir) / "live_status.json"
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _is_bot_running() -> bool:
    """Check (cached for 5s) whether a `poly-btc5m run` process is currently active."""
    now = time.time()
    with _BOT_CHECK_LOCK:
        if now - float(_BOT_CHECK_CACHE["ts"]) < 5.0:
            return bool(_BOT_CHECK_CACHE["running"])
    running = False
    try:
        res = subprocess.run(
            ["pgrep", "-f", "poly-btc5m run"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        running = res.returncode == 0 and bool(res.stdout.strip())
    except Exception:
        running = False
    with _BOT_CHECK_LOCK:
        _BOT_CHECK_CACHE["ts"] = now
        _BOT_CHECK_CACHE["running"] = running
    return running


def _read_auto_review_state(data_dir: Path) -> dict[str, Any]:
    state_path = data_dir / "auto_review_state.json"
    if not state_path.exists():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _list_available_dbs(data_dir: Path) -> list[str]:
    if not data_dir.exists():
        return []
    files = [
        p
        for p in data_dir.iterdir()
        if p.is_file() and p.name.endswith(".db") and not p.name.endswith(".bak")
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [p.name for p in files]


_CUMULATIVE_CACHE: dict[str, Any] = {"key": None, "count": 0}
_CUMULATIVE_LOCK = threading.Lock()


def _count_cumulative_resolved_windows(data_dir: Path) -> int:
    """Count unique resolved window slugs across all *.db files in data_dir (read-only)."""
    if not data_dir.exists():
        return 0
    files = sorted(
        (
            p
            for p in data_dir.iterdir()
            if p.is_file() and p.name.endswith(".db") and not p.name.endswith(".bak")
        ),
        key=lambda p: p.name,
    )
    cache_key = (
        str(data_dir.resolve()),
        tuple((p.name, p.stat().st_mtime_ns) for p in files),
    )
    with _CUMULATIVE_LOCK:
        if _CUMULATIVE_CACHE["key"] == cache_key:
            return int(_CUMULATIVE_CACHE["count"])

    unique_slugs: set[str] = set()
    for p in files:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{p.resolve().as_posix()}?mode=ro", uri=True, timeout=1.0)
            has_win = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='windows'"
            ).fetchone()
            if has_win is None:
                continue
            for row in conn.execute("SELECT slug FROM windows WHERE winner IS NOT NULL"):
                unique_slugs.add(str(row[0]))
        except Exception:
            continue
        finally:
            if conn is not None:
                conn.close()

    count = len(unique_slugs)
    with _CUMULATIVE_LOCK:
        _CUMULATIVE_CACHE["key"] = cache_key
        _CUMULATIVE_CACHE["count"] = count
    return count


def resolve_db_path(
    data_dir: Path,
    explicit_db: str | None = None,
    requested_db_name: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Resolve which SQLite DB file to inspect and return auto_review_state metadata.

    Raises ValueError if `requested_db_name` is invalid or fails path-traversal checks.
    """
    state = _read_auto_review_state(data_dir)
    available = _list_available_dbs(data_dir)

    if requested_db_name is not None and requested_db_name != "":
        if (
            "/" in requested_db_name
            or "\\" in requested_db_name
            or ".." in requested_db_name
            or not requested_db_name.endswith(".db")
        ):
            raise ValueError(f"Invalid db name: {requested_db_name}")
        candidate = (data_dir / requested_db_name).resolve()
        if candidate.parent != data_dir.resolve() or not candidate.is_file():
            raise ValueError(f"Unknown db file: {requested_db_name}")
        return candidate, state

    if explicit_db:
        return Path(explicit_db).expanduser().resolve(), state

    active_rel = state.get("active_db")
    if isinstance(active_rel, str) and active_rel.strip():
        active_path = Path(active_rel)
        if not active_path.is_absolute():
            # active_db in auto_review_state.json is typically "data/v05_paper.db"
            if active_path.parts and active_path.parts[0] == data_dir.name:
                active_path = data_dir.parent / active_path
            else:
                active_path = data_dir / active_path
        if active_path.exists():
            return active_path.resolve(), state

    default_v05 = data_dir / "v05_paper.db"
    if default_v05.exists():
        return default_v05.resolve(), state

    if available:
        return (data_dir / available[0]).resolve(), state

    return default_v05.resolve(), state


def _connect_readonly(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.exists():
        return None
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None:
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _format_book_snapshot(
    book: OrderBook | None,
    fair_prob: float | None,
) -> dict[str, Any]:
    if book is None:
        return {
            "best_bid": None,
            "best_ask": None,
            "mid": None,
            "spread": None,
            "fair_prob": round(fair_prob, 4) if fair_prob is not None else None,
            "edge": None,
            "top_asks": [],
        }
    best_bid = book.best_bid
    best_ask = book.best_ask
    mid = book.mid_price
    spread = book.spread
    edge = (fair_prob - best_ask) if (fair_prob is not None and best_ask is not None) else None
    top_asks = [[round(lvl.price, 4), round(lvl.size, 2)] for lvl in book.asks[:3]]
    return {
        "best_bid": round(best_bid, 4) if best_bid is not None else None,
        "best_ask": round(best_ask, 4) if best_ask is not None else None,
        "mid": round(mid, 4) if mid is not None else None,
        "spread": round(spread, 4) if spread is not None else None,
        "fair_prob": round(fair_prob, 4) if fair_prob is not None else None,
        "edge": round(edge, 4) if edge is not None else None,
        "top_asks": top_asks,
    }


class LiveMarketMonitor:
    """Background daemon thread streaming live BTC spot/TWAP and Polymarket CLOB books."""

    def __init__(self, poll_interval_sec: float = 1.0) -> None:
        self.poll_interval_sec = poll_interval_sec
        self._lock = threading.Lock()
        self._snapshot: dict[str, Any] = {
            "window": None,
            "btc": None,
            "up_book": None,
            "down_book": None,
            "ws_connected": False,
            "feed_ready": False,
            "updated_at": 0.0,
        }
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run_thread,
            name="poly-btc5m-web-feeds",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        loop = self._loop
        stop_ev = self._stop_event
        if loop is not None and stop_ev is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(stop_ev.set)
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def get_market_payload(self, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        with self._lock:
            window: MarketWindow | None = self._snapshot["window"]
            btc: BtcSnapshot | None = self._snapshot["btc"]
            up_book: OrderBook | None = self._snapshot["up_book"]
            down_book: OrderBook | None = self._snapshot["down_book"]
            ws_connected = bool(self._snapshot["ws_connected"])
            feed_ready = bool(self._snapshot["feed_ready"])

        if window is not None:
            rem = max(0.0, float(window.window_end_ts) - ts)
            elapsed = max(0.0, min(300.0, ts - float(window.window_start_ts)))
            win_dict: dict[str, Any] | None = {
                "slug": window.slug,
                "title": window.title,
                "window_start_ts": window.window_start_ts,
                "window_end_ts": window.window_end_ts,
                "remaining_sec": round(rem, 1),
                "elapsed_sec": round(elapsed, 1),
            }
        else:
            win_dict = None

        fair_up: float | None = None
        btc_dict: dict[str, Any] | None = None
        if btc is not None:
            if window is not None:
                fair_up = estimate_up_probability(btc, window, ts)
            btc_dict = {
                "spot": round(btc.spot, 2),
                "twap_60s": round(btc.twap_60s, 2),
                "window_open": round(btc.window_open, 2),
                "delta_pct": round(btc.delta_pct * 100.0, 4),
                "source": btc.source,
                "vol_per_sqrt_sec": round(btc.realized_vol_per_sqrt_sec, 6),
            }

        up_payload = _format_book_snapshot(up_book, fair_up)
        down_payload = _format_book_snapshot(
            down_book,
            (1.0 - fair_up) if fair_up is not None else None,
        )
        pair_sum: float | None = None
        if (
            up_book is not None
            and down_book is not None
            and up_book.best_ask is not None
            and down_book.best_ask is not None
        ):
            pair_sum = round(up_book.best_ask + down_book.best_ask, 4)

        return {
            "window": win_dict,
            "btc": btc_dict,
            "up_book": up_payload,
            "down_book": down_payload,
            "ask_pair_sum": pair_sum,
            "ws_connected": ws_connected,
            "feed_ready": feed_ready,
        }

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._async_loop())
        except Exception as exc:
            logger.warning("LiveMarketMonitor exited: %s", exc)

    async def _async_loop(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()

        gamma = GammaClient()
        clob = ClobOrderBookFeed()
        btc = BtcSpotFeed()
        current_window: MarketWindow | None = None
        last_rest_refresh = 0.0

        try:
            await btc.start()
            while not self._stop_event.is_set():
                now = time.time()
                target_start = current_window_start_ts(now)
                try:
                    if current_window is None or current_window.window_start_ts != target_start:
                        fetched = await gamma.fetch_window(target_start)
                        if fetched is None:
                            fetched = await gamma.fetch_current_window()
                        if fetched is not None:
                            current_window = fetched
                            await btc.ensure_window_open(current_window.window_start_ts)
                            await clob.set_window(current_window)

                    if current_window is not None:
                        if not clob.is_connected and (now - last_rest_refresh) >= 3.0:
                            await asyncio.gather(
                                clob.refresh_rest_book(current_window.up_token_id),
                                clob.refresh_rest_book(current_window.down_token_id),
                                return_exceptions=True,
                            )
                            last_rest_refresh = now

                        snap = btc.snapshot(current_window.window_start_ts)
                        up_book = clob.get_book(Side.UP)
                        down_book = clob.get_book(Side.DOWN)
                        with self._lock:
                            self._snapshot = {
                                "window": current_window,
                                "btc": snap,
                                "up_book": up_book,
                                "down_book": down_book,
                                "ws_connected": clob.is_connected,
                                "feed_ready": snap is not None,
                                "updated_at": now,
                            }
                except Exception as exc:
                    logger.debug("LiveMarketMonitor tick error: %s", exc)

                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval_sec)
        finally:
            await clob.close()
            await btc.close()
            await gamma.close()


def build_dashboard_payload(
    data_dir: Path,
    explicit_db: str | None = None,
    requested_db_name: str | None = None,
    market_payload: dict[str, Any] | None = None,
    bankroll_usd: float | None = None,
) -> dict[str, Any]:
    """Assemble the complete JSON payload for the web dashboard (read-only)."""
    now = time.time()
    env_cfg = BotConfig.from_env()
    cfg_bankroll = bankroll_usd if bankroll_usd is not None else env_cfg.bankroll_usd
    cfg_daily_limit = abs(env_cfg.daily_loss_limit_usd)
    utc_day = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
    db_path, review_state = resolve_db_path(
        data_dir=data_dir,
        explicit_db=explicit_db,
        requested_db_name=requested_db_name,
    )
    available_dbs = _list_available_dbs(data_dir)
    active_db_raw = str(review_state.get("active_db") or "")
    active_db_name = Path(active_db_raw).name if active_db_raw else db_path.name
    selected_db_name = db_path.name
    is_following_active = selected_db_name == active_db_name

    last_reviewed = int(review_state.get("last_reviewed_rounds") or 0)
    review_interval = int(review_state.get("review_interval_rounds") or 30)
    next_review_target = last_reviewed + review_interval

    resolved_windows = 0
    total_windows = 0
    leaderboard: list[dict[str, Any]] = []
    equity_curves: dict[str, list[dict[str, Any]]] = {}
    recent_windows: list[dict[str, Any]] = []
    recent_fills: list[dict[str, Any]] = []
    recent_settlements: list[dict[str, Any]] = []

    conn = _connect_readonly(db_path)
    if conn is not None:
        try:
            has_windows = _table_exists(conn, "windows")
            has_fills = _table_exists(conn, "fills")
            has_settlements = _table_exists(conn, "settlements")

            if has_windows:
                counts = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total_w,
                        SUM(CASE WHEN winner IS NOT NULL THEN 1 ELSE 0 END) AS resolved_w
                    FROM windows
                    """
                ).fetchone()
                total_windows = int((counts["total_w"] if counts else 0) or 0)
                resolved_windows = int((counts["resolved_w"] if counts else 0) or 0)

                win_rows = conn.execute(
                    """
                    SELECT
                        w.slug,
                        w.title,
                        w.window_start_ts,
                        w.window_end_ts,
                        w.btc_open_price,
                        w.winner,
                        w.resolved_at,
                        COALESCE((SELECT COUNT(*) FROM fills f WHERE f.window_slug = w.slug), 0) AS fill_count
                    FROM windows w
                    ORDER BY w.window_start_ts DESC
                    LIMIT 20
                    """
                ).fetchall()
                recent_windows = [
                    {
                        "slug": str(r["slug"]),
                        "title": str(r["title"] or r["slug"]),
                        "window_start_ts": int(r["window_start_ts"] or 0),
                        "window_end_ts": int(r["window_end_ts"] or 0),
                        "btc_open_price": _safe_float(r["btc_open_price"]) if r["btc_open_price"] is not None else None,
                        "winner": str(r["winner"]) if r["winner"] is not None else None,
                        "resolved_at": _safe_float(r["resolved_at"]) if r["resolved_at"] is not None else None,
                        "fill_count": int(r["fill_count"] or 0),
                    }
                    for r in win_rows
                ]

            settlement_agg: dict[str, sqlite3.Row] = {}
            if has_settlements:
                for r in conn.execute(
                    """
                    SELECT
                        strategy_name,
                        COUNT(*) AS rounds,
                        SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END) AS wins,
                        SUM(payout - gross_cost) AS gross_pnl,
                        SUM(fees) AS total_fees,
                        SUM(net_pnl) AS net_pnl,
                        SUM(
                            CASE
                                WHEN strftime('%Y-%m-%d', settled_at, 'unixepoch') = ?
                                THEN net_pnl
                                ELSE 0.0
                            END
                        ) AS daily_pnl
                    FROM settlements
                    GROUP BY strategy_name
                    """,
                    (utc_day,),
                ).fetchall():
                    settlement_agg[str(r["strategy_name"])] = r

                curve_rows = conn.execute(
                    """
                    SELECT strategy_name, window_slug, net_pnl, settled_at
                    FROM settlements
                    ORDER BY settled_at ASC, id ASC
                    """
                ).fetchall()
                equity_stats: dict[str, dict[str, float]] = {}
                for cr in curve_rows:
                    sname = str(cr["strategy_name"])
                    pnl = _safe_float(cr["net_pnl"])
                    st = equity_stats.setdefault(
                        sname,
                        {
                            "cum": 0.0,
                            "peak": 0.0,
                            "max_dd": 0.0,
                            "sum_win": 0.0,
                            "sum_loss": 0.0,
                            "win_cnt": 0.0,
                            "loss_cnt": 0.0,
                        },
                    )
                    st["cum"] += pnl
                    if st["cum"] > st["peak"]:
                        st["peak"] = st["cum"]
                    dd = st["peak"] - st["cum"]
                    if dd > st["max_dd"]:
                        st["max_dd"] = dd
                    if pnl > 0:
                        st["sum_win"] += pnl
                        st["win_cnt"] += 1.0
                    else:
                        st["sum_loss"] += pnl
                        st["loss_cnt"] += 1.0

                    equity_curves.setdefault(sname, []).append(
                        {
                            "t": _safe_float(cr["settled_at"]),
                            "slug": str(cr["window_slug"]),
                            "pnl": round(pnl, 4),
                            "cum_pnl": round(st["cum"], 4),
                        }
                    )

                recent_s_rows = conn.execute(
                    """
                    SELECT strategy_name, window_slug, winner, up_shares, down_shares,
                           gross_cost, fees, payout, net_pnl, settled_at
                    FROM settlements
                    ORDER BY settled_at DESC, id DESC
                    LIMIT 25
                    """
                ).fetchall()
                recent_settlements = [
                    {
                        "strategy_name": str(r["strategy_name"]),
                        "window_slug": str(r["window_slug"]),
                        "winner": str(r["winner"]),
                        "up_shares": round(_safe_float(r["up_shares"]), 2),
                        "down_shares": round(_safe_float(r["down_shares"]), 2),
                        "gross_cost": round(_safe_float(r["gross_cost"]), 2),
                        "fees": round(_safe_float(r["fees"]), 2),
                        "payout": round(_safe_float(r["payout"]), 2),
                        "net_pnl": round(_safe_float(r["net_pnl"]), 2),
                        "settled_at": _safe_float(r["settled_at"]),
                    }
                    for r in recent_s_rows
                ]
            else:
                equity_stats = {}

            fill_counts: dict[str, tuple[int, int]] = {}
            open_pos_by_strat: dict[str, dict[str, float]] = {}
            if has_fills:
                has_action_col = "action" in {
                    r[1] for r in conn.execute("PRAGMA table_info(fills)").fetchall()
                }
                for r in conn.execute(
                    """
                    SELECT
                        strategy_name,
                        SUM(CASE WHEN is_maker = 1 THEN 1 ELSE 0 END) AS maker_fills,
                        SUM(CASE WHEN is_maker = 0 THEN 1 ELSE 0 END) AS taker_fills
                    FROM fills
                    GROUP BY strategy_name
                    """
                ).fetchall():
                    fill_counts[str(r["strategy_name"])] = (
                        int(r["maker_fills"] or 0),
                        int(r["taker_fills"] or 0),
                    )

                # Unsettled open positions (fills whose (strategy_name, window_slug) is not settled)
                if has_action_col:
                    open_sql = """
                    SELECT
                        f.strategy_name,
                        SUM(CASE WHEN f.side = 'UP' THEN (CASE WHEN f.action = 'SELL' THEN -f.shares ELSE f.shares END) ELSE 0.0 END) AS up_shares,
                        SUM(CASE WHEN f.side = 'DOWN' THEN (CASE WHEN f.action = 'SELL' THEN -f.shares ELSE f.shares END) ELSE 0.0 END) AS down_shares,
                        SUM(CASE WHEN f.action = 'SELL' THEN -(f.price * f.shares) + f.fee ELSE (f.price * f.shares) + f.fee END) AS total_cost
                    FROM fills f
                    WHERE NOT EXISTS (
                        SELECT 1 FROM settlements s
                        WHERE s.strategy_name = f.strategy_name
                          AND s.window_slug = f.window_slug
                    )
                    GROUP BY f.strategy_name
                    """
                else:
                    open_sql = """
                    SELECT
                        f.strategy_name,
                        SUM(CASE WHEN f.side = 'UP' THEN f.shares ELSE 0.0 END) AS up_shares,
                        SUM(CASE WHEN f.side = 'DOWN' THEN f.shares ELSE 0.0 END) AS down_shares,
                        SUM(f.price * f.shares + f.fee) AS total_cost
                    FROM fills f
                    WHERE NOT EXISTS (
                        SELECT 1 FROM settlements s
                        WHERE s.strategy_name = f.strategy_name
                          AND s.window_slug = f.window_slug
                    )
                    GROUP BY f.strategy_name
                    """
                open_rows = conn.execute(open_sql).fetchall()
                for r in open_rows:
                    open_pos_by_strat[str(r["strategy_name"])] = {
                        "up_shares": round(max(0.0, _safe_float(r["up_shares"])), 2),
                        "down_shares": round(max(0.0, _safe_float(r["down_shares"])), 2),
                        "cost": round(max(0.0, _safe_float(r["total_cost"])), 2),
                    }

                action_expr = "action" if has_action_col else "'BUY' AS action"
                recent_f_rows = conn.execute(
                    f"""
                    SELECT fill_id, strategy_name, window_slug, side, order_type,
                           price, shares, fee, is_maker, timestamp, reason, {action_expr}
                    FROM fills
                    ORDER BY timestamp DESC
                    LIMIT 25
                    """
                ).fetchall()
                recent_fills = [
                    {
                        "fill_id": str(r["fill_id"]),
                        "strategy_name": str(r["strategy_name"]),
                        "window_slug": str(r["window_slug"]),
                        "side": str(r["side"]),
                        "order_type": str(r["order_type"]),
                        "price": round(_safe_float(r["price"]), 4),
                        "shares": round(_safe_float(r["shares"]), 2),
                        "fee": round(_safe_float(r["fee"]), 4),
                        "is_maker": bool(r["is_maker"]),
                        "timestamp": _safe_float(r["timestamp"]),
                        "reason": str(r["reason"] or ""),
                        "action": str(r["action"] or "BUY"),
                    }
                    for r in recent_f_rows
                ]

            strat_names: set[str] = set(settlement_agg.keys()) | set(fill_counts.keys())
            if is_following_active:
                strat_names.update(DEFAULT_ACTIVE_STRATEGIES)

            live_status = _read_live_status(Path(data_dir))
            live_strats = live_status.get("strategies") if isinstance(live_status.get("strategies"), dict) else {}

            for sname in strat_names:
                sr = settlement_agg.get(sname)
                rounds = int(sr["rounds"] or 0) if sr is not None else 0
                wins = int(sr["wins"] or 0) if sr is not None else 0
                gross_pnl = _safe_float(sr["gross_pnl"]) if sr is not None else 0.0
                total_fees = _safe_float(sr["total_fees"]) if sr is not None else 0.0
                net_pnl = _safe_float(sr["net_pnl"]) if sr is not None else 0.0
                daily_pnl = _safe_float(sr["daily_pnl"]) if sr is not None else 0.0
                st_live = live_strats.get(sname) if isinstance(live_strats.get(sname), dict) else {}
                halted = bool(st_live["halted"]) if "halted" in st_live else (daily_pnl <= -cfg_daily_limit)
                m_fills, t_fills = fill_counts.get(sname, (0, 0))
                es = equity_stats.get(sname, {})
                sum_win = es.get("sum_win", 0.0)
                sum_loss = es.get("sum_loss", 0.0)
                win_cnt = es.get("win_cnt", 0.0)
                loss_cnt = es.get("loss_cnt", 0.0)
                pf = (sum_win / abs(sum_loss)) if sum_loss < -1e-9 else (99.9 if sum_win > 0 else 0.0)
                max_dd = es.get("max_dd", 0.0)
                open_pos = open_pos_by_strat.get(
                    sname,
                    {"up_shares": 0.0, "down_shares": 0.0, "cost": 0.0},
                )
                cash = cfg_bankroll + net_pnl - open_pos["cost"]
                skip_reason = str(st_live.get("last_skip_reason") or "")
                leaderboard.append(
                    {
                        "strategy_name": sname,
                        "rounds": rounds,
                        "wins": wins,
                        "win_rate": round((wins / rounds) * 100.0, 1) if rounds > 0 else 0.0,
                        "gross_pnl": round(gross_pnl, 2),
                        "total_fees": round(total_fees, 2),
                        "net_pnl": round(net_pnl, 2),
                        "profit_factor": round(pf, 2),
                        "max_drawdown": round(max_dd, 2),
                        "avg_win": round(sum_win / win_cnt, 2) if win_cnt > 0 else 0.0,
                        "avg_loss": round(sum_loss / loss_cnt, 2) if loss_cnt > 0 else 0.0,
                        "maker_fills": m_fills,
                        "taker_fills": t_fills,
                        "cash": round(cash, 2),
                        "daily_pnl": round(daily_pnl, 2),
                        "halted": halted,
                        "last_skip_reason": skip_reason,
                        "open_pos": open_pos,
                    }
                )
            leaderboard.sort(key=lambda row: (row["net_pnl"], row["rounds"]), reverse=True)
        finally:
            conn.close()

    if market_payload is None:
        market_payload = {
            "window": None,
            "btc": None,
            "up_book": _format_book_snapshot(None, None),
            "down_book": _format_book_snapshot(None, None),
            "ask_pair_sum": None,
            "ws_connected": False,
            "feed_ready": False,
        }

    return {
        "meta": {
            "version": str(review_state.get("version") or "v0.5"),
            "active_db": active_db_name,
            "selected_db": selected_db_name,
            "is_following_active": is_following_active,
            "available_dbs": available_dbs,
            "resolved_windows": resolved_windows,
            "total_windows": total_windows,
            "cumulative_resolved_windows": _count_cumulative_resolved_windows(data_dir),
            "last_reviewed_rounds": last_reviewed,
            "review_interval_rounds": review_interval,
            "next_review_target": next_review_target,
            "bot_running": _is_bot_running(),
            "server_time": round(now, 3),
        },
        "market": market_payload,
        "leaderboard": leaderboard,
        "equity_curves": equity_curves,
        "recent_windows": recent_windows,
        "recent_fills": recent_fills,
        "recent_settlements": recent_settlements,
        "calibration": _load_calibration_cached(Path(data_dir)),
    }


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Polymarket 5m BTC 即時監控面板</title>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #131a26;
    --panel-2: #182232;
    --border: #263248;
    --text: #e6edf7;
    --muted: #8b9bb4;
    --green: #22c55e;
    --green-dim: rgba(34, 197, 94, 0.14);
    --red: #ef4444;
    --red-dim: rgba(239, 68, 68, 0.14);
    --amber: #f59e0b;
    --amber-dim: rgba(245, 158, 11, 0.15);
    --cyan: #38bdf8;
    --cyan-dim: rgba(56, 189, 248, 0.14);
    --purple: #a78bfa;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 16px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang TC", "Microsoft JhengHei", sans-serif;
    font-size: 14px;
    line-height: 1.45;
  }
  .mono {
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-variant-numeric: tabular-nums;
  }
  .container { max-width: 1440px; margin: 0 auto; display: flex; flex-direction: column; gap: 14px; }
  .topbar {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 10px; padding: 12px 16px; background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 16px; }
  .badges { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .badge {
    display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px;
    border-radius: 999px; font-size: 12px; font-weight: 600; border: 1px solid var(--border); background: var(--panel-2);
  }
  .badge.ok { color: var(--green); background: var(--green-dim); border-color: rgba(34,197,94,0.35); }
  .badge.warn { color: var(--amber); background: var(--amber-dim); border-color: rgba(245,158,11,0.35); }
  .badge.err { color: var(--red); background: var(--red-dim); border-color: rgba(239,68,68,0.35); }
  .badge.info { color: var(--cyan); background: var(--cyan-dim); border-color: rgba(56,189,248,0.35); }
  .controls { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  select, button {
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 7px; padding: 6px 10px; font-size: 13px; cursor: pointer;
  }
  button:hover, select:hover { border-color: var(--cyan); }
  .grid-2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
  .grid-3 { display: grid; grid-template-columns: 1.4fr 1fr 1fr; gap: 14px; }
  @media (max-width: 1024px) { .grid-3, .grid-2 { grid-template-columns: 1fr; } }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px;
  }
  .card-title {
    display: flex; align-items: center; justify-content: space-between;
    font-size: 13px; font-weight: 700; color: var(--muted); text-transform: uppercase;
    letter-spacing: 0.04em; margin-bottom: 10px;
  }
  .market-head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 10px; }
  .market-title { font-size: 17px; font-weight: 700; color: var(--cyan); }
  .countdown { font-size: 28px; font-weight: 800; color: var(--amber); }
  .progress-wrap { margin: 10px 0 12px; }
  .progress-bar {
    position: relative; height: 10px; background: #0f1623; border-radius: 999px; overflow: hidden;
    border: 1px solid var(--border);
  }
  .progress-fill { height: 100%; background: linear-gradient(90deg, #64748b 0%, #38bdf8 30%, #22c55e 70%, #f59e0b 100%); transition: width 0.35s linear; }
  .phase-labels { display: flex; justify-content: space-between; font-size: 11px; color: var(--muted); margin-top: 4px; }
  .btc-stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
  @media (max-width: 640px) { .btc-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  .stat-box { background: var(--panel-2); border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px; }
  .stat-label { font-size: 11px; color: var(--muted); }
  .stat-val { font-size: 16px; font-weight: 700; margin-top: 2px; }
  .pos { color: var(--green); }
  .neg { color: var(--red); }
  .book-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin-bottom: 8px; }
  .asks-line { font-size: 12px; color: var(--muted); padding-top: 6px; border-top: 1px dashed var(--border); }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { padding: 8px 10px; text-align: left; border-bottom: 1px solid var(--border); white-space: nowrap; }
  th { color: var(--muted); font-weight: 600; font-size: 12px; }
  td.num, th.num { text-align: right; }
  tbody tr:hover { background: rgba(255,255,255,0.025); }
  .pill {
    display: inline-block; padding: 2px 7px; border-radius: 5px; font-size: 11px; font-weight: 700;
  }
  .pill.up { background: var(--green-dim); color: var(--green); }
  .pill.down { background: var(--red-dim); color: var(--red); }
  .pill.live { background: var(--amber-dim); color: var(--amber); }
  .pill.maker { background: var(--cyan-dim); color: var(--cyan); }
  .pill.taker { background: rgba(167,139,250,0.16); color: var(--purple); }
  .win-strip { display: flex; flex-wrap: wrap; gap: 6px; }
  .win-chip {
    display: inline-flex; align-items: center; gap: 6px; padding: 5px 9px;
    border-radius: 7px; background: var(--panel-2); border: 1px solid var(--border); font-size: 12px;
  }
  .chart-wrap { width: 100%; overflow: hidden; }
  .legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; margin-bottom: 8px; }
  .legend-item { display: inline-flex; align-items: center; gap: 6px; }
  .dot { width: 10px; height: 10px; border-radius: 50%; display: inline-block; }
  .muted { color: var(--muted); }
</style>
</head>
<body>
<div class="container">
  <div class="topbar">
    <div class="brand">
      <span>Polymarket 5m BTC 即時監控面板</span>
      <span id="version-badge" class="badge info mono">v0.5</span>
    </div>
    <div class="badges">
      <span id="live-badge" class="badge ok">● LIVE</span>
      <span id="bot-badge" class="badge">檢查機器人中…</span>
      <span id="ws-badge" class="badge">CLOB WS…</span>
      <span id="review-badge" class="badge info mono">已結算 0 / 下次檢討 30 輪</span>
      <span id="total-rounds-badge" class="badge mono">累計總輪數 0 輪</span>
    </div>
    <div class="controls">
      <label class="muted" for="db-select">資料庫：</label>
      <select id="db-select" class="mono">
        <option value="">自動跟隨最新 (active)</option>
      </select>
      <button id="pause-btn" type="button">暫停更新</button>
      <span id="last-sync" class="muted mono" style="font-size:12px;">--:--:--</span>
    </div>
  </div>

  <div class="grid-3">
    <div class="card">
      <div class="card-title">
        <span>當前 5 分鐘場次與 BTC Oracle</span>
        <span id="oracle-src" class="mono muted">-</span>
      </div>
      <div class="market-head">
        <div id="market-title" class="market-title">載入市場中…</div>
        <div id="countdown" class="countdown mono">--:--</div>
      </div>
      <div class="progress-wrap">
        <div class="progress-bar"><div id="progress-fill" class="progress-fill" style="width:0%"></div></div>
        <div class="phase-labels mono">
          <span>0s 開場暖機</span>
          <span>90s 策略進場區</span>
          <span>210s 尾盤 Sniper</span>
          <span>300s 結算</span>
        </div>
      </div>
      <div class="btc-stats">
        <div class="stat-box">
          <div class="stat-label">BTC 即時現貨</div>
          <div id="btc-spot" class="stat-val mono">-</div>
        </div>
        <div class="stat-box">
          <div class="stat-label">本輪開盤價</div>
          <div id="btc-open" class="stat-val mono">-</div>
        </div>
        <div class="stat-box">
          <div class="stat-label">60s TWAP</div>
          <div id="btc-twap" class="stat-val mono">-</div>
        </div>
        <div class="stat-box">
          <div class="stat-label">漲跌幅 (Delta)</div>
          <div id="btc-delta" class="stat-val mono">-</div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-title">
        <span>UP 盤口</span>
        <span id="pair-sum" class="mono muted">Pair Ask Sum: -</span>
      </div>
      <div class="book-grid">
        <div class="stat-box"><div class="stat-label">Best Bid</div><div id="up-bid" class="stat-val mono">-</div></div>
        <div class="stat-box"><div class="stat-label">Best Ask</div><div id="up-ask" class="stat-val mono">-</div></div>
        <div class="stat-box"><div class="stat-label">Spread</div><div id="up-spread" class="stat-val mono">-</div></div>
        <div class="stat-box"><div class="stat-label">模型 Fair Prob</div><div id="up-fair" class="stat-val mono">-</div></div>
        <div class="stat-box"><div class="stat-label">原始 Edge</div><div id="up-edge" class="stat-val mono">-</div></div>
        <div class="stat-box"><div class="stat-label">Mid</div><div id="up-mid" class="stat-val mono">-</div></div>
      </div>
      <div id="up-asks" class="asks-line mono">Top 3 Asks: -</div>
    </div>

    <div class="card">
      <div class="card-title">
        <span>DOWN 盤口</span>
        <span class="mono muted">唯讀即時監控</span>
      </div>
      <div class="book-grid">
        <div class="stat-box"><div class="stat-label">Best Bid</div><div id="dn-bid" class="stat-val mono">-</div></div>
        <div class="stat-box"><div class="stat-label">Best Ask</div><div id="dn-ask" class="stat-val mono">-</div></div>
        <div class="stat-box"><div class="stat-label">Spread</div><div id="dn-spread" class="stat-val mono">-</div></div>
        <div class="stat-box"><div class="stat-label">模型 Fair Prob</div><div id="dn-fair" class="stat-val mono">-</div></div>
        <div class="stat-box"><div class="stat-label">原始 Edge</div><div id="dn-edge" class="stat-val mono">-</div></div>
        <div class="stat-box"><div class="stat-label">Mid</div><div id="dn-mid" class="stat-val mono">-</div></div>
      </div>
      <div id="dn-asks" class="asks-line mono">Top 3 Asks: -</div>
    </div>
  </div>

  <div class="card">
    <div class="card-title">
      <span>策略排行榜（扣費後淨損益 / 完整指標）</span>
      <span id="db-info" class="mono muted">-</span>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>策略名稱</th>
            <th class="num">可用現金</th>
            <th class="num">淨損益 (Net)</th>
            <th class="num">毛損益 (Gross)</th>
            <th class="num">手續費</th>
            <th class="num">勝率</th>
            <th class="num">輪數 (勝/總)</th>
            <th class="num">PF</th>
            <th class="num">MaxDD</th>
            <th class="num">均賺 / 均賠</th>
            <th class="num">M/T 成交</th>
            <th class="num">未結算倉位 (U/D)</th>
          </tr>
        </thead>
        <tbody id="lb-body">
          <tr><td colspan="12" class="muted">載入中…</td></tr>
        </tbody>
      </table>
    </div>
  </div>

  <div class="grid-2">
    <div class="card">
      <div class="card-title">
        <span>累積淨損益曲線 (USD)</span>
        <span class="muted mono">依結算時間排序</span>
      </div>
      <div id="curve-legend" class="legend"></div>
      <div class="chart-wrap">
        <svg id="equity-svg" viewBox="0 0 640 220" width="100%" height="220" preserveAspectRatio="none"></svg>
      </div>
    </div>

    <div class="card">
      <div class="card-title">
        <span>最近 20 輪開獎結果</span>
        <span id="win-counts" class="mono muted">-</span>
      </div>
      <div id="win-strip" class="win-strip"></div>
    </div>
  </div>

  <div class="card">
    <div class="card-title">
      <span>模型校準分桶 (5% Bins) &amp; 幽靈單統計</span>
      <span id="cal-summary" class="mono muted">-</span>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>預測勝率區間</th>
            <th class="num">成交筆數</th>
            <th class="num">平均預測 p_hat</th>
            <th class="num">實際勝率</th>
            <th class="num">漂移 (實際-預測)</th>
          </tr>
        </thead>
        <tbody id="cal-body">
          <tr><td colspan="5" class="muted">尚無審計校準資料</td></tr>
        </tbody>
      </table>
    </div>
  </div>

  <div class="grid-2">
    <div class="card">
      <div class="card-title">
        <span>最新成交明細 (Recent Fills)</span>
        <span class="muted mono">最多顯示 25 筆</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>時間</th>
              <th>策略</th>
              <th>方向</th>
              <th>類型</th>
              <th class="num">價格</th>
              <th class="num">股數</th>
              <th class="num">手續費</th>
              <th>原因</th>
            </tr>
          </thead>
          <tbody id="fills-body">
            <tr><td colspan="8" class="muted">尚無成交紀錄</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <div class="card-title">
        <span>最新結算明細 (Recent Settlements)</span>
        <span class="muted mono">最多顯示 25 筆</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>時間</th>
              <th>策略</th>
              <th>結果</th>
              <th class="num">成本</th>
              <th class="num">派彩</th>
              <th class="num">手續費</th>
              <th class="num">淨損益</th>
            </tr>
          </thead>
          <tbody id="settle-body">
            <tr><td colspan="7" class="muted">尚無結算紀錄</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</div>

<script>
(function () {
  const COLORS = ["#22c55e", "#38bdf8", "#f59e0b", "#a78bfa", "#f472b6", "#94a3b8"];
  let paused = false;
  let selectedDb = "";
  let currentWindowEndTs = null;
  let currentWindowStartTs = null;

  const $ = (id) => document.getElementById(id);

  function fmtNum(v, digits = 2) {
    if (v === null || v === undefined || Number.isNaN(v)) return "-";
    return Number(v).toLocaleString("en-US", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function fmtSigned(v, prefix = "$") {
    if (v === null || v === undefined || Number.isNaN(v)) return "-";
    const n = Number(v);
    const sign = n >= 0 ? "+" : "-";
    return sign + prefix + Math.abs(n).toFixed(2);
  }

  function fmtTime(unixSec) {
    if (!unixSec) return "-";
    const d = new Date(unixSec * 1000);
    return d.toLocaleTimeString("zh-HK", { hour12: false });
  }

  function setValClass(el, val) {
    el.classList.remove("pos", "neg");
    if (val === null || val === undefined) return;
    if (val > 0) el.classList.add("pos");
    else if (val < 0) el.classList.add("neg");
  }

  function updateCountdown() {
    if (!currentWindowEndTs || !currentWindowStartTs) return;
    const nowSec = Date.now() / 1000;
    const rem = Math.max(0, Math.floor(currentWindowEndTs - nowSec));
    const mins = String(Math.floor(rem / 60)).padStart(2, "0");
    const secs = String(rem % 60).padStart(2, "0");
    $("countdown").textContent = `${mins}:${secs}`;
    const pct = Math.max(0, Math.min(100, ((nowSec - currentWindowStartTs) / 300) * 100));
    $("progress-fill").style.width = `${pct.toFixed(1)}%`;
  }

  function renderBook(prefix, book) {
    $(`${prefix}-bid`).textContent = book.best_bid !== null ? book.best_bid.toFixed(3) : "-";
    $(`${prefix}-ask`).textContent = book.best_ask !== null ? book.best_ask.toFixed(3) : "-";
    $(`${prefix}-spread`).textContent = book.spread !== null ? book.spread.toFixed(3) : "-";
    $(`${prefix}-fair`).textContent = book.fair_prob !== null ? book.fair_prob.toFixed(3) : "-";
    $(`${prefix}-mid`).textContent = book.mid !== null ? book.mid.toFixed(3) : "-";
    const edgeEl = $(`${prefix}-edge`);
    if (book.edge !== null && book.edge !== undefined) {
      edgeEl.textContent = (book.edge >= 0 ? "+" : "") + (book.edge * 100).toFixed(2) + "%";
      setValClass(edgeEl, book.edge);
    } else {
      edgeEl.textContent = "-";
      setValClass(edgeEl, null);
    }
    const asks = (book.top_asks || []).map((a) => `${a[0].toFixed(3)}x${Math.round(a[1])}`).join(", ");
    $(`${prefix}-asks`).textContent = `Top 3 Asks: ${asks || "-"}`;
  }

  function renderEquityChart(curves) {
    const svg = $("equity-svg");
    const legend = $("curve-legend");
    const names = Object.keys(curves || {});
    legend.innerHTML = "";
    if (!names.length) {
      svg.innerHTML = '<text x="320" y="110" text-anchor="middle" fill="#8b9bb4" font-size="13">等待第一筆結算後顯示損益曲線…</text>';
      return;
    }

    let minY = 0, maxY = 0, maxLen = 1;
    names.forEach((n) => {
      const pts = curves[n] || [];
      if (pts.length > maxLen) maxLen = pts.length;
      pts.forEach((p) => {
        if (p.cum_pnl < minY) minY = p.cum_pnl;
        if (p.cum_pnl > maxY) maxY = p.cum_pnl;
      });
    });
    const padY = Math.max(1, (maxY - minY) * 0.15);
    minY -= padY;
    maxY += padY;
    const W = 640, H = 220, PL = 48, PR = 18, PT = 16, PB = 22;
    const plotW = W - PL - PR;
    const plotH = H - PT - PB;
    const yScale = (y) => PT + ((maxY - y) / (maxY - minY || 1)) * plotH;
    const xScale = (i, len) => PL + (len <= 1 ? plotW : (i / (len - 1)) * plotW);

    let out = "";
    const y0 = yScale(0);
    out += `<line x1="${PL}" y1="${y0.toFixed(1)}" x2="${W - PR}" y2="${y0.toFixed(1)}" stroke="#334155" stroke-dasharray="4 4" />`;
    out += `<text x="4" y="${(PT + 10)}" fill="#8b9bb4" font-size="11">$${maxY.toFixed(1)}</text>`;
    out += `<text x="4" y="${(H - PB)}" fill="#8b9bb4" font-size="11">$${minY.toFixed(1)}</text>`;
    out += `<text x="4" y="${(y0 + 4).toFixed(1)}" fill="#94a3b8" font-size="11">$0</text>`;

    names.forEach((n, idx) => {
      const pts = curves[n] || [];
      if (!pts.length) return;
      const color = COLORS[idx % COLORS.length];
      const last = pts[pts.length - 1];
      legend.innerHTML += `<span class="legend-item mono"><span class="dot" style="background:${color}"></span>${n}: <b>${fmtSigned(last.cum_pnl)}</b></span>`;
      const coords = [[PL, yScale(0)]];
      pts.forEach((p, i) => {
        const x = PL + ((i + 1) / Math.max(1, pts.length)) * plotW;
        coords.push([x, yScale(p.cum_pnl)]);
      });
      const d = coords.map((c, i) => `${i === 0 ? "M" : "L"}${c[0].toFixed(1)},${c[1].toFixed(1)}`).join(" ");
      out += `<path d="${d}" fill="none" stroke="${color}" stroke-width="2.4" stroke-linejoin="round" />`;
      const end = coords[coords.length - 1];
      out += `<circle cx="${end[0].toFixed(1)}" cy="${end[1].toFixed(1)}" r="3.5" fill="${color}" />`;
    });
    svg.innerHTML = out;
  }

  function renderData(data) {
    const meta = data.meta || {};
    $("version-badge").textContent = meta.version || "v0.5";
    $("review-badge").textContent = `已結算 ${meta.resolved_windows || 0} / 下次檢討 ${meta.next_review_target || 30} 輪`;
    $("total-rounds-badge").textContent = `累計總輪數 ${meta.cumulative_resolved_windows || 0} 輪`;

    const botBadge = $("bot-badge");
    if (meta.bot_running) {
      botBadge.className = "badge ok";
      botBadge.textContent = "交易機器人運行中";
    } else {
      botBadge.className = "badge err";
      botBadge.textContent = "機器人未偵測";
    }

    const wsBadge = $("ws-badge");
    const mkt = data.market || {};
    if (mkt.ws_connected) {
      wsBadge.className = "badge ok";
      wsBadge.textContent = "CLOB WS 即時";
    } else {
      wsBadge.className = "badge warn";
      wsBadge.textContent = "CLOB REST 輪詢";
    }

    // Update DB dropdown options without losing user selection
    const sel = $("db-select");
    const avail = meta.available_dbs || [];
    const expectedVals = [""].concat(avail);
    const curVals = Array.from(sel.options).map((o) => o.value);
    if (JSON.stringify(curVals) !== JSON.stringify(expectedVals)) {
      sel.innerHTML = `<option value="">自動跟隨最新 (${meta.active_db || "active"})</option>` +
        avail.map((db) => `<option value="${db}">${db}</option>`).join("");
      sel.value = selectedDb;
    } else if (sel.options[0]) {
      sel.options[0].textContent = `自動跟隨最新 (${meta.active_db || "active"})`;
    }
    $("db-info").textContent = `目前檢視: ${meta.selected_db || "-"} (${meta.is_following_active ? "即時追蹤" : "歷史檔"})`;

    // Market & BTC
    if (mkt.window) {
      $("market-title").textContent = mkt.window.title || mkt.window.slug;
      currentWindowStartTs = mkt.window.window_start_ts;
      currentWindowEndTs = mkt.window.window_end_ts;
      updateCountdown();
    } else {
      $("market-title").textContent = "等待下一輪 5m BTC 市場…";
      currentWindowStartTs = null;
      currentWindowEndTs = null;
    }

    if (mkt.btc) {
      $("btc-spot").textContent = "$" + fmtNum(mkt.btc.spot, 2);
      $("btc-open").textContent = "$" + fmtNum(mkt.btc.window_open, 2);
      $("btc-twap").textContent = "$" + fmtNum(mkt.btc.twap_60s, 2);
      const dEl = $("btc-delta");
      dEl.textContent = (mkt.btc.delta_pct >= 0 ? "+" : "") + Number(mkt.btc.delta_pct).toFixed(3) + "%";
      setValClass(dEl, mkt.btc.delta_pct);
      $("oracle-src").textContent = mkt.btc.source || "-";
    }

    renderBook("up", mkt.up_book || {});
    renderBook("dn", mkt.down_book || {});
    $("pair-sum").textContent = `Pair Ask Sum: ${mkt.ask_pair_sum !== null && mkt.ask_pair_sum !== undefined ? mkt.ask_pair_sum.toFixed(3) : "-"}`;

    // Leaderboard
    const lb = data.leaderboard || [];
    $("lb-body").innerHTML = lb.length
      ? lb.map((r) => {
          const netCls = r.net_pnl > 0 ? "pos" : (r.net_pnl < 0 ? "neg" : "");
          const pfStr = r.profit_factor >= 99 ? "INF" : r.profit_factor.toFixed(2);
          const posStr = `${r.open_pos.up_shares.toFixed(1)} / ${r.open_pos.down_shares.toFixed(1)}`;
          const haltBadge = r.halted ? ' <span class="pill down" title="今日已觸發日止損">HALTED</span>' : '';
          const skipTag = r.last_skip_reason ? ` · 狀態:${r.last_skip_reason}` : '';
          const dayNote = typeof r.daily_pnl === "number" ? `<div class="muted" style="font-size:11px;">UTC今日: ${fmtSigned(r.daily_pnl)}${skipTag}</div>` : "";
          return `<tr>
            <td class="mono"><b>${r.strategy_name}</b>${haltBadge}${dayNote}</td>
            <td class="num mono">$${r.cash.toFixed(2)}</td>
            <td class="num mono ${netCls}"><b>${fmtSigned(r.net_pnl)}</b></td>
            <td class="num mono">${fmtSigned(r.gross_pnl)}</td>
            <td class="num mono">$${r.total_fees.toFixed(2)}</td>
            <td class="num mono">${r.win_rate.toFixed(1)}%</td>
            <td class="num mono">${r.wins}/${r.rounds}</td>
            <td class="num mono">${pfStr}</td>
            <td class="num mono">$${r.max_drawdown.toFixed(2)}</td>
            <td class="num mono">+$${r.avg_win.toFixed(2)} / $${Math.abs(r.avg_loss).toFixed(2)}</td>
            <td class="num mono">${r.maker_fills}/${r.taker_fills}</td>
            <td class="num mono">${posStr}</td>
          </tr>`;
        }).join("")
      : '<tr><td colspan="12" class="muted">尚無策略資料</td></tr>';

    // Equity chart
    renderEquityChart(data.equity_curves || {});

    // Recent windows strip
    const wins = data.recent_windows || [];
    $("win-counts").textContent = `已結算 ${meta.resolved_windows || 0} / 共 ${meta.total_windows || 0} 輪`;
    $("win-strip").innerHTML = wins.length
      ? wins.map((w) => {
          const pillCls = w.winner === "UP" ? "up" : (w.winner === "DOWN" ? "down" : "live");
          const label = w.winner || "LIVE";
          return `<div class="win-chip mono">
            <span>${fmtTime(w.window_start_ts).slice(0, 5)}</span>
            <span class="pill ${pillCls}">${label}</span>
            <span class="muted">${w.fill_count}f</span>
          </div>`;
        }).join("")
      : '<span class="muted">尚無場次紀錄</span>';

    // Recent fills
    const fills = data.recent_fills || [];
    $("fills-body").innerHTML = fills.length
      ? fills.map((f) => `<tr>
          <td class="mono">${fmtTime(f.timestamp)}</td>
          <td class="mono">${f.strategy_name}</td>
          <td><span class="pill ${f.side === "UP" ? "up" : "down"}">${f.side}</span></td>
          <td>${f.action === "SELL" ? '<span class="pill warn">SELL</span> ' : ''}<span class="pill ${f.is_maker ? "maker" : "taker"}">${f.is_maker ? "MAKER" : "TAKER"}</span></td>
          <td class="num mono">$${f.price.toFixed(3)}</td>
          <td class="num mono">${f.shares.toFixed(2)}</td>
          <td class="num mono">$${f.fee.toFixed(3)}</td>
          <td class="muted" style="max-width:220px;overflow:hidden;text-overflow:ellipsis;">${f.reason || "-"}</td>
        </tr>`).join("")
      : '<tr><td colspan="8" class="muted">尚無成交紀錄</td></tr>';

    // Recent settlements
    const settles = data.recent_settlements || [];
    $("settle-body").innerHTML = settles.length
      ? settles.map((s) => {
          const cls = s.net_pnl > 0 ? "pos" : (s.net_pnl < 0 ? "neg" : "");
          return `<tr>
            <td class="mono">${fmtTime(s.settled_at)}</td>
            <td class="mono">${s.strategy_name}</td>
            <td><span class="pill ${s.winner === "UP" ? "up" : "down"}">${s.winner}</span></td>
            <td class="num mono">$${s.gross_cost.toFixed(2)}</td>
            <td class="num mono">$${s.payout.toFixed(2)}</td>
            <td class="num mono">$${s.fees.toFixed(2)}</td>
            <td class="num mono ${cls}"><b>${fmtSigned(s.net_pnl)}</b></td>
          </tr>`;
        }).join("")
      : '<tr><td colspan="7" class="muted">尚無結算紀錄</td></tr>';

    // Calibration 5% bins
    const cal = data.calibration || {};
    const csum = cal.summary || {};
    const sc = cal.status_counts || {};
    const brierStr = csum.brier !== null && csum.brier !== undefined ? csum.brier.toFixed(4) : "-";
    $("cal-summary").textContent = `Brier: ${brierStr} | 成交: ${sc.FILLED || 0} | 滑價漏單: ${sc.UNFILLED_SLIPPED || 0} | 防接飛刀: ${sc.REJECTED_KNIFE || 0} | 反轉撤單: ${sc.REJECTED_REVERSAL || 0}`;
    const cbuckets = cal.buckets || [];
    $("cal-body").innerHTML = cbuckets.length
      ? cbuckets.map((b) => {
          const dCls = b.drift > 0 ? "pos" : (b.drift < 0 ? "neg" : "");
          return `<tr>
            <td class="mono">${b.bucket}</td>
            <td class="num mono">${b.count}</td>
            <td class="num mono">${(b.avg_p_hat * 100).toFixed(1)}%</td>
            <td class="num mono">${(b.actual_win_rate * 100).toFixed(1)}%</td>
            <td class="num mono ${dCls}">${(b.drift >= 0 ? "+" : "") + (b.drift * 100).toFixed(1)}%</td>
          </tr>`;
        }).join("")
      : '<tr><td colspan="5" class="muted">尚無審計校準資料</td></tr>';

    $("last-sync").textContent = "更新 " + fmtTime(meta.server_time || Date.now() / 1000);
  }

  async function refresh() {
    if (paused) return;
    const qs = selectedDb ? `?db=${encodeURIComponent(selectedDb)}` : "";
    try {
      const resp = await fetch(`/api/state${qs}`, { cache: "no-store" });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      renderData(data);
      const lb = $("live-badge");
      lb.className = "badge ok";
      lb.textContent = "● LIVE";
    } catch (err) {
      const lb = $("live-badge");
      lb.className = "badge err";
      lb.textContent = "連線中斷";
    }
  }

  $("db-select").addEventListener("change", (e) => {
    selectedDb = e.target.value;
    refresh();
  });

  $("pause-btn").addEventListener("click", () => {
    paused = !paused;
    $("pause-btn").textContent = paused ? "恢復更新" : "暫停更新";
    const lb = $("live-badge");
    if (paused) {
      lb.className = "badge warn";
      lb.textContent = "❚❚ 已暫停";
    } else {
      refresh();
    }
  });

  setInterval(updateCountdown, 1000);
  setInterval(refresh, 1500);
  refresh();
})();
</script>
</body>
</html>
"""


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def server_bind(self) -> None:
        # Skip HTTPServer.server_bind's blocking socket.getfqdn() lookup on macOS.
        import socketserver

        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class WebDashboardServer:
    """Thread-safe HTTP server serving the read-only live web dashboard."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8505,
        data_dir: str | Path = "data",
        explicit_db: str | None = None,
        enable_live_feeds: bool = True,
        bankroll_usd: float | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.data_dir = Path(data_dir).resolve()
        self.explicit_db = explicit_db
        self.enable_live_feeds = enable_live_feeds
        self.bankroll_usd = bankroll_usd

        self._monitor: LiveMarketMonitor | None = (
            LiveMarketMonitor() if enable_live_feeds else None
        )
        self._httpd = _ReusableThreadingHTTPServer((host, port), self._make_handler())
        self.actual_port: int = int(self._httpd.server_address[1])
        self._server_thread: threading.Thread | None = None

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        parent = self

        class DashboardHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                logger.debug("WebDashboard HTTP: " + format, *args)

            def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/health":
                    self._send_bytes(
                        HTTPStatus.OK,
                        "application/json; charset=utf-8",
                        b'{"ok":true}',
                    )
                    return

                if parsed.path == "/":
                    self._send_bytes(
                        HTTPStatus.OK,
                        "text/html; charset=utf-8",
                        DASHBOARD_HTML.encode("utf-8"),
                    )
                    return

                if parsed.path == "/api/calibration":
                    cal_payload = _load_calibration_cached(parent.data_dir)
                    self._send_bytes(
                        HTTPStatus.OK,
                        "application/json; charset=utf-8",
                        json.dumps(cal_payload, ensure_ascii=False).encode("utf-8"),
                    )
                    return

                if parsed.path == "/api/state":
                    qs = parse_qs(parsed.query)
                    db_param = qs.get("db", [None])[0]
                    market_payload = (
                        parent._monitor.get_market_payload()
                        if parent._monitor is not None
                        else None
                    )
                    try:
                        payload = build_dashboard_payload(
                            data_dir=parent.data_dir,
                            explicit_db=parent.explicit_db,
                            requested_db_name=db_param,
                            market_payload=market_payload,
                            bankroll_usd=parent.bankroll_usd,
                        )
                    except ValueError as exc:
                        err_body = json.dumps({"error": str(exc)}).encode("utf-8")
                        self._send_bytes(
                            HTTPStatus.BAD_REQUEST,
                            "application/json; charset=utf-8",
                            err_body,
                        )
                        return

                    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self._send_bytes(
                        HTTPStatus.OK,
                        "application/json; charset=utf-8",
                        body,
                    )
                    return

                self._send_bytes(
                    HTTPStatus.NOT_FOUND,
                    "application/json; charset=utf-8",
                    b'{"error":"not_found"}',
                )

        return DashboardHandler

    def start_background(self) -> None:
        if self._monitor is not None:
            self._monitor.start()
        if self._server_thread is None or not self._server_thread.is_alive():
            self._server_thread = threading.Thread(
                target=self._httpd.serve_forever,
                name="poly-btc5m-web-http",
                daemon=True,
            )
            self._server_thread.start()

    def serve_forever(self) -> None:
        if self._monitor is not None:
            self._monitor.start()
        try:
            self._httpd.serve_forever()
        finally:
            self.stop()

    def stop(self) -> None:
        with contextlib.suppress(Exception):
            self._httpd.shutdown()
        with contextlib.suppress(Exception):
            self._httpd.server_close()
        if self._monitor is not None:
            self._monitor.stop()


def serve_web_dashboard(
    host: str = "0.0.0.0",
    port: int = 8505,
    data_dir: str = "data",
    db_path: str | None = None,
    enable_live_feeds: bool = True,
) -> None:
    """Start the blocking Web Dashboard server until KeyboardInterrupt."""
    server = WebDashboardServer(
        host=host,
        port=port,
        data_dir=data_dir,
        explicit_db=db_path,
        enable_live_feeds=enable_live_feeds,
    )
    print(f"poly-btc5m Web Dashboard running on http://{host}:{server.actual_port}")
    print(f"  Local:     http://127.0.0.1:{server.actual_port}")
    print(f"  Data dir:  {os.path.abspath(data_dir)}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
