"""SQLite persistence layer for windows, orders, fills, settlements, and leaderboards."""

from __future__ import annotations

import csv
import os
import sqlite3
from dataclasses import dataclass
from typing import Any

from poly_btc5m.models import Fill, MarketWindow, OrderType, Side


@dataclass(frozen=True)
class LeaderboardRow:
    """Aggregated performance summary per strategy."""

    strategy_name: str
    rounds: int
    wins: int
    win_rate: float
    gross_pnl: float
    total_fees: float
    net_pnl: float
    maker_fills: int
    taker_fills: int
    profit_factor: float = 0.0
    max_drawdown: float = 0.0
    avg_win: float = 0.0
    avg_loss: float = 0.0


class TradeStore:
    """Lightweight SQLite store tracking every simulated and live round."""

    def __init__(self, db_path: str = "data/trades.db") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            parent = os.path.dirname(db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(db_path)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        cur.executescript(
            """
            PRAGMA journal_mode=WAL;

            CREATE TABLE IF NOT EXISTS windows (
                slug TEXT PRIMARY KEY,
                title TEXT,
                condition_id TEXT,
                up_token_id TEXT,
                down_token_id TEXT,
                window_start_ts INTEGER,
                window_end_ts INTEGER,
                btc_open_price REAL,
                winner TEXT,
                resolved_at REAL
            );

            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                strategy_name TEXT NOT NULL,
                window_slug TEXT NOT NULL,
                side TEXT NOT NULL,
                order_type TEXT NOT NULL,
                price REAL NOT NULL,
                shares REAL NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL,
                reason TEXT
            );

            CREATE TABLE IF NOT EXISTS fills (
                fill_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                strategy_name TEXT NOT NULL,
                window_slug TEXT NOT NULL,
                side TEXT NOT NULL,
                order_type TEXT NOT NULL,
                price REAL NOT NULL,
                shares REAL NOT NULL,
                fee REAL NOT NULL,
                is_maker INTEGER NOT NULL,
                timestamp REAL NOT NULL,
                reason TEXT
            );

            CREATE TABLE IF NOT EXISTS settlements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                strategy_name TEXT NOT NULL,
                window_slug TEXT NOT NULL,
                winner TEXT NOT NULL,
                up_shares REAL NOT NULL,
                down_shares REAL NOT NULL,
                gross_cost REAL NOT NULL,
                fees REAL NOT NULL,
                payout REAL NOT NULL,
                net_pnl REAL NOT NULL,
                settled_at REAL NOT NULL,
                UNIQUE(strategy_name, window_slug)
            );

            CREATE INDEX IF NOT EXISTS idx_orders_window ON orders(window_slug);
            CREATE INDEX IF NOT EXISTS idx_orders_strat_ts ON orders(strategy_name, created_at);
            CREATE INDEX IF NOT EXISTS idx_fills_window ON fills(window_slug);
            CREATE INDEX IF NOT EXISTS idx_fills_strat_ts ON fills(strategy_name, timestamp);
            CREATE INDEX IF NOT EXISTS idx_settlements_strat_ts ON settlements(strategy_name, settled_at);
            """
        )
        self._conn.commit()
        for tbl in ("orders", "fills"):
            cols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
            if "action" not in cols:
                self._conn.execute(f"ALTER TABLE {tbl} ADD COLUMN action TEXT NOT NULL DEFAULT 'BUY'")
        self._conn.commit()

    def record_window(self, window: MarketWindow, btc_open_price: float | None = None) -> None:
        self._conn.execute(
            """
            INSERT INTO windows (slug, title, condition_id, up_token_id, down_token_id, window_start_ts, window_end_ts, btc_open_price)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(slug) DO UPDATE SET
                btc_open_price = COALESCE(windows.btc_open_price, excluded.btc_open_price)
            """,
            (
                window.slug,
                window.title,
                window.condition_id,
                window.up_token_id,
                window.down_token_id,
                window.window_start_ts,
                window.window_end_ts,
                btc_open_price,
            ),
        )
        self._conn.commit()

    def mark_window_resolved(self, slug: str, winner: Side, resolved_at: float) -> None:
        self._conn.execute(
            "UPDATE windows SET winner = ?, resolved_at = ? WHERE slug = ?",
            (winner.value, resolved_at, slug),
        )
        self._conn.commit()

    def record_order(
        self,
        order_id: str,
        strategy_name: str,
        window_slug: str,
        side: Side,
        order_type: OrderType,
        price: float,
        shares: float,
        status: str,
        created_at: float,
        reason: str = "",
        action: str = "BUY",
    ) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO orders
            (order_id, strategy_name, window_slug, side, order_type, price, shares, status, created_at, updated_at, reason, action)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                strategy_name,
                window_slug,
                side.value,
                order_type.value,
                price,
                shares,
                status,
                created_at,
                created_at,
                reason,
                action,
            ),
        )
        self._conn.commit()

    def update_order_status(self, order_id: str, status: str, updated_at: float) -> None:
        self._conn.execute(
            "UPDATE orders SET status = ?, updated_at = ? WHERE order_id = ?",
            (status, updated_at, order_id),
        )
        self._conn.commit()

    def record_fill(self, fill: Fill) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO fills
            (fill_id, order_id, strategy_name, window_slug, side, order_type, price, shares, fee, is_maker, timestamp, reason, action)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fill.fill_id,
                fill.order_id,
                fill.strategy_name,
                fill.window_slug,
                fill.side.value,
                fill.order_type.value,
                fill.price,
                fill.shares,
                fill.fee,
                1 if fill.is_maker else 0,
                fill.timestamp,
                fill.reason,
                fill.action,
            ),
        )
        self._conn.commit()

    def record_settlement(
        self,
        strategy_name: str,
        window_slug: str,
        winner: Side,
        up_shares: float,
        down_shares: float,
        gross_cost: float,
        fees: float,
        payout: float,
        net_pnl: float,
        settled_at: float,
    ) -> None:
        self._conn.execute(
            """
            INSERT OR REPLACE INTO settlements
            (strategy_name, window_slug, winner, up_shares, down_shares, gross_cost, fees, payout, net_pnl, settled_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                strategy_name,
                window_slug,
                winner.value,
                up_shares,
                down_shares,
                gross_cost,
                fees,
                payout,
                net_pnl,
                settled_at,
            ),
        )
        self._conn.commit()

    def get_leaderboard(self) -> list[LeaderboardRow]:
        """Compute historical per-strategy PnL, fee, win-rate, and fill breakdown."""
        settlement_rows = self._conn.execute(
            """
            SELECT
                strategy_name,
                COUNT(*) AS rounds,
                SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END) AS wins,
                SUM(payout - gross_cost) AS gross_pnl,
                SUM(fees) AS total_fees,
                SUM(net_pnl) AS net_pnl
            FROM settlements
            GROUP BY strategy_name
            """
        ).fetchall()

        fill_counts = {
            r["strategy_name"]: (int(r["maker_fills"] or 0), int(r["taker_fills"] or 0))
            for r in self._conn.execute(
                """
                SELECT
                    strategy_name,
                    SUM(CASE WHEN is_maker = 1 THEN 1 ELSE 0 END) AS maker_fills,
                    SUM(CASE WHEN is_maker = 0 THEN 1 ELSE 0 END) AS taker_fills
                FROM fills
                GROUP BY strategy_name
                """
            ).fetchall()
        }

        # Compute chronological Profit Factor, Max Drawdown, and Avg Win/Loss
        equity_stats: dict[str, dict[str, float]] = {}
        curve_rows = self._conn.execute(
            "SELECT strategy_name, net_pnl FROM settlements ORDER BY settled_at ASC, id ASC"
        ).fetchall()
        for cr in curve_rows:
            sname = str(cr["strategy_name"])
            pnl = float(cr["net_pnl"] or 0.0)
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

        by_name: dict[str, LeaderboardRow] = {}
        for r in settlement_rows:
            name = r["strategy_name"]
            rounds = int(r["rounds"] or 0)
            wins = int(r["wins"] or 0)
            m_fills, t_fills = fill_counts.get(name, (0, 0))
            es = equity_stats.get(name, {})
            sum_win = es.get("sum_win", 0.0)
            sum_loss = es.get("sum_loss", 0.0)
            win_cnt = es.get("win_cnt", 0.0)
            loss_cnt = es.get("loss_cnt", 0.0)
            pf = (sum_win / abs(sum_loss)) if sum_loss < -1e-9 else (99.9 if sum_win > 0 else 0.0)
            by_name[name] = LeaderboardRow(
                strategy_name=name,
                rounds=rounds,
                wins=wins,
                win_rate=(wins / rounds) if rounds > 0 else 0.0,
                gross_pnl=float(r["gross_pnl"] or 0.0),
                total_fees=float(r["total_fees"] or 0.0),
                net_pnl=float(r["net_pnl"] or 0.0),
                maker_fills=m_fills,
                taker_fills=t_fills,
                profit_factor=pf,
                max_drawdown=es.get("max_dd", 0.0),
                avg_win=(sum_win / win_cnt) if win_cnt > 0 else 0.0,
                avg_loss=(sum_loss / loss_cnt) if loss_cnt > 0 else 0.0,
            )

        # Include strategies that have fills even before first settlement
        for name, (m_fills, t_fills) in fill_counts.items():
            if name not in by_name:
                by_name[name] = LeaderboardRow(
                    strategy_name=name,
                    rounds=0,
                    wins=0,
                    win_rate=0.0,
                    gross_pnl=0.0,
                    total_fees=0.0,
                    net_pnl=0.0,
                    maker_fills=m_fills,
                    taker_fills=t_fills,
                )

        return sorted(by_name.values(), key=lambda x: x.net_pnl, reverse=True)

    def export_csv(self, output_path: str) -> int:
        """Export all fills to a CSV file. Returns number of exported rows."""
        rows = self._conn.execute(
            "SELECT * FROM fills ORDER BY timestamp ASC"
        ).fetchall()
        with open(output_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            headers = (
                list(rows[0].keys())
                if rows
                else [
                    "fill_id",
                    "order_id",
                    "strategy_name",
                    "window_slug",
                    "side",
                    "order_type",
                    "price",
                    "shares",
                    "fee",
                    "is_maker",
                    "timestamp",
                    "reason",
                    "action",
                ]
            )
            writer.writerow(headers)
            for r in rows:
                writer.writerow([r[col] for col in headers])
        return len(rows)

    def load_strategy_history(self, strategy_name: str, utc_day: str) -> dict[str, float | int]:
        """Load cumulative and current-UTC-day settlement/fill stats for a strategy."""
        s_row = self._conn.execute(
            """
            SELECT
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
                ) AS daily_realized_pnl,
                MAX(
                    CASE
                        WHEN strftime('%Y-%m-%d', settled_at, 'unixepoch') = ?
                        THEN settled_at
                        ELSE 0.0
                    END
                ) AS last_daily_settled_at
            FROM settlements
            WHERE strategy_name = ?
            """,
            (utc_day, utc_day, strategy_name),
        ).fetchone()

        f_row = self._conn.execute(
            """
            SELECT
                SUM(CASE WHEN is_maker = 1 THEN 1 ELSE 0 END) AS maker_fills,
                SUM(CASE WHEN is_maker = 0 THEN 1 ELSE 0 END) AS taker_fills
            FROM fills
            WHERE strategy_name = ?
            """,
            (strategy_name,),
        ).fetchone()

        return {
            "rounds": int((s_row["rounds"] if s_row else 0) or 0),
            "wins": int((s_row["wins"] if s_row else 0) or 0),
            "gross_pnl": float((s_row["gross_pnl"] if s_row else 0.0) or 0.0),
            "total_fees": float((s_row["total_fees"] if s_row else 0.0) or 0.0),
            "net_pnl": float((s_row["net_pnl"] if s_row else 0.0) or 0.0),
            "daily_realized_pnl": float((s_row["daily_realized_pnl"] if s_row else 0.0) or 0.0),
            "last_daily_settled_at": float((s_row["last_daily_settled_at"] if s_row else 0.0) or 0.0),
            "maker_fills": int((f_row["maker_fills"] if f_row else 0) or 0),
            "taker_fills": int((f_row["taker_fills"] if f_row else 0) or 0),
        }

    def get_unsettled_window_positions(self, cutoff_ts: int) -> list[dict[str, Any]]:
        """Return windows (ending at or before cutoff) missing resolution, with unsettled per-strategy fills."""
        win_rows = self._conn.execute(
            """
            SELECT slug, title, condition_id, up_token_id, down_token_id, window_start_ts, window_end_ts
            FROM windows
            WHERE window_end_ts <= ? AND winner IS NULL
            ORDER BY window_start_ts ASC
            """,
            (cutoff_ts,),
        ).fetchall()

        results: list[dict[str, Any]] = []
        for w in win_rows:
            slug = str(w["slug"])
            fill_rows = self._conn.execute(
                """
                SELECT
                    f.strategy_name AS strategy_name,
                    SUM(CASE WHEN f.side = 'UP' THEN (CASE WHEN f.action = 'SELL' THEN -f.shares ELSE f.shares END) ELSE 0.0 END) AS up_shares,
                    SUM(CASE WHEN f.side = 'UP' AND f.action != 'SELL' THEN f.price * f.shares ELSE 0.0 END) AS up_cost,
                    SUM(CASE WHEN f.side = 'DOWN' THEN (CASE WHEN f.action = 'SELL' THEN -f.shares ELSE f.shares END) ELSE 0.0 END) AS down_shares,
                    SUM(CASE WHEN f.side = 'DOWN' AND f.action != 'SELL' THEN f.price * f.shares ELSE 0.0 END) AS down_cost,
                    SUM(CASE WHEN f.action = 'SELL' THEN f.price * f.shares ELSE 0.0 END) AS sell_proceeds,
                    SUM(f.fee) AS fees_paid
                FROM fills f
                WHERE f.window_slug = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM settlements s
                      WHERE s.strategy_name = f.strategy_name AND s.window_slug = f.window_slug
                  )
                GROUP BY f.strategy_name
                """,
                (slug,),
            ).fetchall()

            positions: dict[str, dict[str, float]] = {}
            for r in fill_rows:
                positions[str(r["strategy_name"])] = {
                    "up_shares": max(0.0, float(r["up_shares"] or 0.0)),
                    "up_cost": float(r["up_cost"] or 0.0),
                    "down_shares": max(0.0, float(r["down_shares"] or 0.0)),
                    "down_cost": float(r["down_cost"] or 0.0),
                    "sell_proceeds": float(r["sell_proceeds"] or 0.0),
                    "fees_paid": float(r["fees_paid"] or 0.0),
                }
            results.append(
                {
                    "slug": slug,
                    "title": str(w["title"] or slug),
                    "condition_id": str(w["condition_id"] or ""),
                    "up_token_id": str(w["up_token_id"] or ""),
                    "down_token_id": str(w["down_token_id"] or ""),
                    "window_start_ts": int(w["window_start_ts"]),
                    "window_end_ts": int(w["window_end_ts"]),
                    "positions": positions,
                }
            )
        return results

    def list_resolved_windows(self) -> list[tuple[str, str]]:
        """Return (slug, winner) for every window the bot has already resolved."""
        rows = self._conn.execute(
            "SELECT slug, winner FROM windows WHERE winner IS NOT NULL ORDER BY window_start_ts ASC"
        ).fetchall()
        return [(str(r["slug"]), str(r["winner"])) for r in rows]

    def correct_window_winner(self, slug: str, winner: Side) -> int:
        """Overwrite a window's winner and recompute payout/net PnL of its settlements.

        Returns the number of settlement rows updated.
        """
        self._conn.execute("UPDATE windows SET winner = ? WHERE slug = ?", (winner.value, slug))
        cur = self._conn.execute(
            """
            UPDATE settlements
            SET winner = ?,
                payout = (CASE WHEN ? = 'UP' THEN up_shares ELSE down_shares END) + COALESCE((
                    SELECT SUM(price * shares) FROM fills
                    WHERE fills.window_slug = settlements.window_slug
                      AND fills.strategy_name = settlements.strategy_name
                      AND fills.action = 'SELL'
                ), 0.0),
                net_pnl = (CASE WHEN ? = 'UP' THEN up_shares ELSE down_shares END) + COALESCE((
                    SELECT SUM(price * shares) FROM fills
                    WHERE fills.window_slug = settlements.window_slug
                      AND fills.strategy_name = settlements.strategy_name
                      AND fills.action = 'SELL'
                ), 0.0) - gross_cost - fees
            WHERE window_slug = ?
            """,
            (winner.value, winner.value, winner.value, slug),
        )
        self._conn.commit()
        return cur.rowcount
