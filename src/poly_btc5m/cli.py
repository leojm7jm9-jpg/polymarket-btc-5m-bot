"""Command-line entry point for poly-btc5m."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time

from rich.console import Console
from rich.table import Table

from poly_btc5m.calibrate import run_calibration
from poly_btc5m.config import BotConfig
from poly_btc5m.feeds.btc_spot import BtcSpotFeed
from poly_btc5m.feeds.clob_ws import ClobOrderBookFeed
from poly_btc5m.feeds.gamma import GammaClient
from poly_btc5m.fees import taker_fee_per_share
from poly_btc5m.models import Side
from poly_btc5m.runner import BotRunner
from poly_btc5m.storage import TradeStore
from poly_btc5m.web_dashboard import serve_web_dashboard


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="poly-btc5m",
        description="Polymarket 5-minute BTC Up/Down auto-trading & paper simulator",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("check-feeds", help="Verify live Gamma, CLOB book, feeSchedule, and BTC feeds")

    run_p = sub.add_parser("run", help="Run the multi-strategy paper or single-strategy live bot")
    run_p.add_argument("--mode", choices=["paper", "live"], default=None)
    run_p.add_argument("--strategy", action="append", dest="strategies", default=None)
    run_p.add_argument("--bankroll", type=float, default=None)
    run_p.add_argument("--max-per-window", type=float, default=None)
    run_p.add_argument("--daily-loss-limit", type=float, default=None)
    run_p.add_argument("--db-path", default=None)
    run_p.add_argument("--no-tui", action="store_true", help="Disable Rich live terminal UI")
    run_p.add_argument("--duration-seconds", type=float, default=None, help="Auto-stop after N seconds")
    run_p.add_argument("--sim-latency-ms", type=float, default=None, help="Paper execution latency in ms")
    run_p.add_argument("--sim-slippage-ticks", type=int, default=None, help="Paper taker slippage in ticks")
    run_p.add_argument("--yes", action="store_true", help="Skip interactive confirmation in live mode")

    rep_p = sub.add_parser("report", help="Show SQLite strategy leaderboard")
    rep_p.add_argument("--db-path", default="data/trades.db")
    rep_p.add_argument("--export-csv", default=None, help="Optional path to export fills as CSV")

    rec_p = sub.add_parser(
        "reconcile", help="Re-check settled windows against official Gamma results and fix mismatches"
    )
    rec_p.add_argument("--db-path", default="data/trades.db")

    web_p = sub.add_parser(
        "web", help="Run a read-only real-time Web Dashboard (for Mac & Windows 11 LAN/Tailscale)"
    )
    web_p.add_argument("--host", default="0.0.0.0")
    web_p.add_argument("--port", type=int, default=8505)
    web_p.add_argument("--db-path", default=None, help="Optional explicit SQLite DB path")
    web_p.add_argument("--data-dir", default="data", help="Directory containing SQLite DBs")
    web_p.add_argument("--no-feeds", action="store_true", help="Disable live exchange/CLOB polling")

    cal_p = sub.add_parser(
        "calibrate", help="Run walk-forward historical probability calibration and local DB replay"
    )
    cal_p.add_argument("--days", type=int, default=14)
    cal_p.add_argument("--data-dir", default="data")
    cal_p.add_argument("--refresh", action="store_true", help="Force refresh cached 1m candles")
    return parser


async def _cmd_reconcile(db_path: str) -> int:
    console = Console()
    store = TradeStore(db_path)
    gamma = GammaClient()
    try:
        resolved = store.list_resolved_windows()
        fixed = 0
        unknown = 0
        for slug, recorded in resolved:
            try:
                official = await gamma.fetch_resolution(slug)
            except Exception as exc:
                console.print(f"[yellow]Skip {slug}: {exc}[/]")
                unknown += 1
                continue
            if official is None:
                unknown += 1
                continue
            if official.value != recorded:
                rows = store.correct_window_winner(slug, official)
                fixed += 1
                console.print(
                    f"[red]FIXED[/] {slug}: {recorded} -> {official.value} ({rows} settlement rows updated)"
                )
        console.print(
            f"Checked {len(resolved)} windows: {fixed} corrected, {unknown} not yet official/unreachable."
        )
        return 0
    finally:
        await gamma.close()
        store.close()


async def _cmd_check_feeds() -> int:
    console = Console()
    gamma = GammaClient()
    clob = ClobOrderBookFeed()
    btc = BtcSpotFeed()
    try:
        window = await gamma.fetch_current_window()
        if window is None:
            console.print("[red]Could not discover an active btc-updown-5m window on Gamma.[/]")
            return 1

        await btc.start()
        await btc.ensure_window_open(window.window_start_ts)
        up_book = await clob.refresh_rest_book(window.up_token_id)
        down_book = await clob.refresh_rest_book(window.down_token_id)
        snap = btc.snapshot(window.window_start_ts)

        console.print(f"[bold cyan]Market:[/] {window.title} ({window.slug})")
        console.print(
            f"[bold]Tick:[/] {window.tick_size} | [bold]Min Shares:[/] {window.order_min_size} | "
            f"[bold]Fee Schedule:[/] rate={window.fee_schedule.rate}, exp={window.fee_schedule.exponent}, "
            f"taker_only={window.fee_schedule.taker_only}"
        )
        console.print(f"[bold]Taker Fee @ $0.50:[/] ${taker_fee_per_share(0.50, window.fee_schedule):.4f}/share")
        if snap:
            console.print(
                f"[bold]BTC:[/] spot=${snap.spot:,.2f} | open=${snap.window_open:,.2f} | "
                f"60s TWAP=${snap.twap_60s:,.2f} | source={snap.source}"
            )
        for label, bk in ((Side.UP.value, up_book), (Side.DOWN.value, down_book)):
            if bk:
                console.print(
                    f"[bold]{label} Book:[/] best_bid={bk.best_bid} | best_ask={bk.best_ask} | "
                    f"levels=({len(bk.bids)} bids / {len(bk.asks)} asks)"
                )
        return 0
    finally:
        await clob.close()
        await btc.close()
        await gamma.close()


def _cmd_report(db_path: str, export_csv: str | None) -> int:
    console = Console()
    store = TradeStore(db_path)
    try:
        rows = store.get_leaderboard()
        table = Table(title=f"Polymarket 5m BTC Leaderboard ({db_path})")
        table.add_column("Strategy")
        table.add_column("Rounds", justify="right")
        table.add_column("Wins", justify="right")
        table.add_column("Win Rate", justify="right")
        table.add_column("Gross PnL", justify="right")
        table.add_column("Fees", justify="right")
        table.add_column("Net PnL", justify="right")
        table.add_column("PF", justify="right")
        table.add_column("MaxDD", justify="right")
        table.add_column("Maker/Taker Fills", justify="right")

        for r in rows:
            pf_str = f"{r.profit_factor:.2f}" if r.profit_factor < 99.0 else "INF"
            table.add_row(
                r.strategy_name,
                str(r.rounds),
                str(r.wins),
                f"{r.win_rate * 100:.1f}%",
                f"${r.gross_pnl:+.2f}",
                f"${r.total_fees:.2f}",
                f"${r.net_pnl:+.2f}",
                pf_str,
                f"${r.max_drawdown:.2f}",
                f"{r.maker_fills}/{r.taker_fills}",
            )
        console.print(table)
        if not rows:
            console.print("[yellow]No fills or settlements recorded yet.[/]")
        if export_csv:
            cnt = store.export_csv(export_csv)
            console.print(f"Exported {cnt} fills to {export_csv}")
        return 0
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "check-feeds":
        return asyncio.run(_cmd_check_feeds())

    if args.command == "report":
        return _cmd_report(args.db_path, args.export_csv)

    if args.command == "reconcile":
        return asyncio.run(_cmd_reconcile(args.db_path))

    if args.command == "web":
        serve_web_dashboard(
            host=args.host,
            port=args.port,
            data_dir=args.data_dir,
            db_path=args.db_path,
            enable_live_feeds=not args.no_feeds,
        )
        return 0

    if args.command == "calibrate":
        from pathlib import Path

        report = run_calibration(
            days=args.days,
            data_dir=Path(args.data_dir),
            refresh=args.refresh,
        )
        Console().print_json(data=report)
        return 0

    if args.command == "run":
        cfg = BotConfig.from_env()
        if args.mode is not None:
            cfg.mode = args.mode
        if args.strategies is not None:
            cfg.strategies = args.strategies
        if args.bankroll is not None:
            cfg.bankroll_usd = args.bankroll
        if args.max_per_window is not None:
            cfg.max_per_window_usd = args.max_per_window
        if args.daily_loss_limit is not None:
            cfg.daily_loss_limit_usd = args.daily_loss_limit
        if args.db_path is not None:
            cfg.db_path = args.db_path
        if args.sim_latency_ms is not None:
            cfg.sim_latency_ms = args.sim_latency_ms
        if args.sim_slippage_ticks is not None:
            cfg.sim_slippage_ticks = args.sim_slippage_ticks

        runner = BotRunner(cfg, skip_live_confirm=args.yes)
        try:
            asyncio.run(runner.run(use_tui=not args.no_tui, duration_seconds=args.duration_seconds))
        except KeyboardInterrupt:
            return 0
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
