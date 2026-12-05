"""Rich live terminal dashboard comparing strategies side-by-side."""

from __future__ import annotations

from rich.console import Console
from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from poly_btc5m.models import BtcSnapshot, MarketWindow, OrderBook, RestingOrder, StrategyState
from poly_btc5m.strategies.base import estimate_up_probability


class RichDashboard:
    """Builds Rich renderables for the live 5-minute BTC paper/live trading UI."""

    def __init__(self, console: Console | None = None) -> None:
        self.console = console or Console()

    def render(
        self,
        mode: str,
        window: MarketWindow | None,
        btc: BtcSnapshot | None,
        up_book: OrderBook | None,
        down_book: OrderBook | None,
        states: dict[str, StrategyState],
        resting_by_strategy: dict[str, list[RestingOrder]],
        recent_events: list[str],
        ws_connected: bool,
        now: float,
    ) -> Layout:
        layout = Layout()
        layout.split_column(
            Layout(name="header", size=5),
            Layout(name="books", size=9),
            Layout(name="leaderboard", size=13),
            Layout(name="events", size=8),
        )

        layout["header"].update(self._build_header(mode, window, btc, ws_connected, now))
        layout["books"].update(self._build_books(up_book, down_book, window, btc, now))
        layout["leaderboard"].update(self._build_leaderboard(states, resting_by_strategy, window))
        layout["events"].update(self._build_events(recent_events))
        return layout

    def _build_header(
        self,
        mode: str,
        window: MarketWindow | None,
        btc: BtcSnapshot | None,
        ws_connected: bool,
        now: float,
    ) -> Panel:
        if window is None:
            return Panel(f"Mode: {mode.upper()} | Waiting for active 5m BTC market...", title="poly-btc5m")

        rem = int(window.remaining_seconds(now))
        mins, secs = divmod(rem, 60)
        ws_badge = "[green]CLOB WS LIVE[/]" if ws_connected else "[yellow]CLOB REST/RECONNECT[/]"

        if btc is not None:
            delta = btc.delta_pct * 100.0
            delta_color = "green" if delta >= 0 else "red"
            btc_line = (
                f"BTC Spot: [bold]${btc.spot:,.2f}[/]  |  "
                f"60s TWAP: ${btc.twap_60s:,.2f}  |  "
                f"Open: ${btc.window_open:,.2f}  |  "
                f"[{delta_color}]Delta: {delta:+.3f}%[/]  ({btc.source})"
            )
        else:
            btc_line = "BTC Spot: [yellow]loading...[/]"

        text = Text.from_markup(
            f"[bold cyan]{window.title}[/]  |  "
            f"Countdown: [bold yellow]{mins:02d}:{secs:02d}[/]  |  "
            f"Mode: [bold]{mode.upper()}[/]  |  {ws_badge}\n"
            f"{btc_line}"
        )
        return Panel(text, title="Polymarket 5m BTC Up/Down")

    def _build_books(
        self,
        up_book: OrderBook | None,
        down_book: OrderBook | None,
        window: MarketWindow | None,
        btc: BtcSnapshot | None,
        now: float,
    ) -> Panel:
        table = Table(expand=True, show_header=True, header_style="bold magenta")
        table.add_column("Side", width=8)
        table.add_column("Best Bid", justify="right")
        table.add_column("Best Ask", justify="right")
        table.add_column("Mid", justify="right")
        table.add_column("Spread", justify="right")
        table.add_column("Fair Prob", justify="right")
        table.add_column("Top 3 Asks (px x sz)", justify="left")

        fair_up = estimate_up_probability(btc, window, now) if (btc and window) else 0.5
        for label, book, fv in (
            ("UP", up_book, fair_up),
            ("DOWN", down_book, 1.0 - fair_up),
        ):
            if book is None:
                table.add_row(label, "-", "-", "-", "-", f"{fv:.3f}", "-")
                continue
            asks_str = ", ".join(f"{lvl.price:.3f}x{lvl.size:.0f}" for lvl in book.asks[:3]) or "-"
            table.add_row(
                label,
                f"{book.best_bid:.3f}" if book.best_bid is not None else "-",
                f"{book.best_ask:.3f}" if book.best_ask is not None else "-",
                f"{book.mid_price:.3f}" if book.mid_price is not None else "-",
                f"{book.spread:.3f}" if book.spread is not None else "-",
                f"{fv:.3f}",
                asks_str,
            )

        pair_ask = (
            f"{up_book.best_ask + down_book.best_ask:.3f}"
            if (up_book and down_book and up_book.best_ask is not None and down_book.best_ask is not None)
            else "-"
        )
        return Panel(table, title=f"Live Orderbook (Ask Pair Sum: {pair_ask})")

    def _build_leaderboard(
        self,
        states: dict[str, StrategyState],
        resting_by_strategy: dict[str, list[RestingOrder]],
        window: MarketWindow | None,
    ) -> Panel:
        table = Table(expand=True, show_header=True, header_style="bold green")
        table.add_column("Strategy")
        table.add_column("Cash", justify="right")
        table.add_column("Net PnL", justify="right")
        table.add_column("Gross PnL", justify="right")
        table.add_column("Fees", justify="right")
        table.add_column("Win%", justify="right")
        table.add_column("Rounds", justify="right")
        table.add_column("M/T Fills", justify="right")
        table.add_column("Cur Window Pos (U/D)", justify="right")
        table.add_column("Status")

        ordered = sorted(states.values(), key=lambda s: s.net_pnl, reverse=True)
        for s in ordered:
            pos = s.positions.get(window.slug) if window else None
            pos_str = f"{pos.up_shares:.1f}/{pos.down_shares:.1f}" if pos else "0.0/0.0"
            open_cnt = len(resting_by_strategy.get(s.name, []))
            status = "[red]HALTED[/]" if s.halted else f"[green]ACTIVE[/] ({open_cnt} open)"
            net_color = "green" if s.net_pnl >= 0 else "red"
            table.add_row(
                s.name,
                f"${s.cash_balance:.2f}",
                f"[{net_color}]{s.net_pnl:+.2f}[/]",
                f"{s.realized_gross_pnl:+.2f}",
                f"${s.total_fees:.2f}",
                f"{s.win_rate * 100:.0f}%",
                str(s.rounds_traded),
                f"{s.maker_fills}/{s.taker_fills}",
                pos_str,
                status,
            )

        return Panel(table, title="Strategy Leaderboard (Post-Fee Net PnL)")

    def _build_events(self, events: list[str]) -> Panel:
        lines = events[-6:] if events else ["Waiting for trading signals and fills..."]
        return Panel("\n".join(lines), title="Recent Fills & Settlements")
