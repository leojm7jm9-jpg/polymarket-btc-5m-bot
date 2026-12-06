"""Core domain models for 5-minute BTC markets, orderbooks, orders, and positions."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal


class Side(str, Enum):
    """Binary outcome side of a 5-minute BTC Up/Down market."""

    UP = "UP"
    DOWN = "DOWN"

    @property
    def opposite(self) -> Side:
        return Side.DOWN if self == Side.UP else Side.UP


class OrderType(str, Enum):
    """Execution style supported by the simulator and live router."""

    MAKER_LIMIT = "MAKER_LIMIT"
    TAKER_IOC = "TAKER_IOC"


@dataclass(frozen=True)
class FeeSchedule:
    """Dynamic fee schedule parsed from Gamma market metadata."""

    rate: float = 0.05
    exponent: float = 1.0
    taker_only: bool = True
    rebate_rate: float = 0.2


@dataclass(frozen=True)
class MarketWindow:
    """Represents a single 300-second Polymarket BTC Up/Down binary window."""

    slug: str
    title: str
    condition_id: str
    up_token_id: str
    down_token_id: str
    window_start_ts: int
    window_end_ts: int
    order_min_size: float = 5.0
    tick_size: float = 0.01
    fee_schedule: FeeSchedule = field(default_factory=FeeSchedule)
    resolution_source: str = ""

    def token_for_side(self, side: Side) -> str:
        return self.up_token_id if side == Side.UP else self.down_token_id

    def side_for_token(self, token_id: str) -> Side | None:
        if token_id == self.up_token_id:
            return Side.UP
        if token_id == self.down_token_id:
            return Side.DOWN
        return None

    def remaining_seconds(self, now: float | None = None) -> float:
        ts = time.time() if now is None else now
        return max(0.0, float(self.window_end_ts) - ts)

    def elapsed_seconds(self, now: float | None = None) -> float:
        ts = time.time() if now is None else now
        return max(0.0, ts - float(self.window_start_ts))


@dataclass(frozen=True)
class PriceLevel:
    """Single aggregated price level in an orderbook."""

    price: float
    size: float


@dataclass
class OrderBook:
    """Normalized CLOB orderbook with strict sorting (bids desc, asks asc)."""

    token_id: str
    bids: list[PriceLevel] = field(default_factory=list)
    asks: list[PriceLevel] = field(default_factory=list)
    timestamp: float = field(default_factory=time.time)
    last_trade_price: float | None = None
    last_trade_ts: float | None = None

    def normalize(self) -> None:
        """Sort bids descending and asks ascending, filtering invalid levels."""
        self.bids = sorted(
            [lvl for lvl in self.bids if lvl.size > 0 and 0.0 < lvl.price < 1.0],
            key=lambda x: x.price,
            reverse=True,
        )
        self.asks = sorted(
            [lvl for lvl in self.asks if lvl.size > 0 and 0.0 < lvl.price < 1.0],
            key=lambda x: x.price,
        )

    @property
    def best_bid(self) -> float | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0].price if self.asks else None

    @property
    def mid_price(self) -> float | None:
        if self.best_bid is not None and self.best_ask is not None:
            return 0.5 * (self.best_bid + self.best_ask)
        return self.best_ask if self.best_ask is not None else self.best_bid

    @property
    def spread(self) -> float | None:
        if self.best_bid is not None and self.best_ask is not None:
            return max(0.0, self.best_ask - self.best_bid)
        return None

    def simulate_buy_depth(self, shares: float) -> tuple[float, float]:
        """Walk sorted asks to compute fillable shares and VWAP cost per share.

        Returns (filled_shares, vwap_price). If no ask liquidity exists, returns (0.0, 0.0).
        """
        if shares <= 0 or not self.asks:
            return 0.0, 0.0

        remaining = shares
        filled = 0.0
        total_cost = 0.0
        for lvl in self.asks:
            take = min(remaining, lvl.size)
            if take <= 0:
                continue
            filled += take
            total_cost += take * lvl.price
            remaining -= take
            if remaining <= 1e-9:
                break

        if filled <= 0:
            return 0.0, 0.0
        return filled, total_cost / filled

    def simulate_sell_depth(self, shares: float) -> tuple[float, float]:
        """Walk sorted bids (desc) to compute fillable shares and VWAP proceeds per share.

        Returns (filled_shares, vwap_price). If no bid liquidity exists, returns (0.0, 0.0).
        """
        if shares <= 0 or not self.bids:
            return 0.0, 0.0

        remaining = shares
        filled = 0.0
        total_proceeds = 0.0
        for lvl in self.bids:
            take = min(remaining, lvl.size)
            if take <= 0:
                continue
            filled += take
            total_proceeds += take * lvl.price
            remaining -= take
            if remaining <= 1e-9:
                break

        if filled <= 0:
            return 0.0, 0.0
        return filled, total_proceeds / filled


@dataclass(frozen=True)
class BtcSnapshot:
    """Real-time BTC spot/TWAP/volatility snapshot."""

    spot: float
    twap_60s: float
    window_open: float
    realized_vol_per_sqrt_sec: float
    source: str
    timestamp: float = field(default_factory=time.time)
    basis_offset: float = 0.0
    binance_velocity_10s_pct: float = 0.0
    momentum_60s_pct: float = 0.0
    vol_5m_per_sqrt_sec: float | None = None
    rsi_14: float | None = None
    bb_pct_b: float | None = None

    @property
    def delta_pct(self) -> float:
        if self.window_open <= 0:
            return 0.0
        return (self.spot - self.window_open) / self.window_open

    @property
    def twap_delta_pct(self) -> float:
        if self.window_open <= 0:
            return 0.0
        return (self.twap_60s - self.window_open) / self.window_open


@dataclass(frozen=True)
class OrderIntent:
    """Order placement request produced by a strategy."""

    strategy_name: str
    side: Side
    order_type: OrderType
    price: float
    shares: float
    reason: str = ""
    min_exec_price: float | None = None
    action: Literal["BUY", "SELL"] = "BUY"


@dataclass
class RestingOrder:
    """Open passive maker limit order resting on the virtual/live book."""

    order_id: str
    strategy_name: str
    window_slug: str
    side: Side
    price: float
    shares: float
    remaining_shares: float
    created_at: float
    reason: str = ""
    best_ask_at_place: float | None = None

    @property
    def notional(self) -> float:
        return self.price * self.remaining_shares


@dataclass(frozen=True)
class Fill:
    """Executed fill record."""

    fill_id: str
    order_id: str
    strategy_name: str
    window_slug: str
    side: Side
    order_type: OrderType
    price: float
    shares: float
    fee: float
    is_maker: bool
    timestamp: float
    reason: str = ""
    action: Literal["BUY", "SELL"] = "BUY"

    @property
    def notional(self) -> float:
        return self.price * self.shares

    @property
    def total_cash_out(self) -> float:
        return self.notional + self.fee


@dataclass
class WindowPosition:
    """Per-strategy inventory and cost basis inside one 5-minute window."""

    up_shares: float = 0.0
    up_cost: float = 0.0
    down_shares: float = 0.0
    down_cost: float = 0.0
    fees_paid: float = 0.0
    sell_proceeds: float = 0.0

    @property
    def avg_up_price(self) -> float | None:
        return (self.up_cost / self.up_shares) if self.up_shares > 1e-9 else None

    @property
    def avg_down_price(self) -> float | None:
        return (self.down_cost / self.down_shares) if self.down_shares > 1e-9 else None

    @property
    def pair_cost(self) -> float | None:
        if self.avg_up_price is not None and self.avg_down_price is not None:
            return self.avg_up_price + self.avg_down_price
        return None

    @property
    def total_spent(self) -> float:
        return self.up_cost + self.down_cost + self.fees_paid

    @property
    def total_shares(self) -> float:
        return self.up_shares + self.down_shares

    @property
    def has_activity(self) -> bool:
        return (
            self.total_shares > 1e-9
            or self.up_cost > 1e-9
            or self.down_cost > 1e-9
            or self.sell_proceeds > 1e-9
        )

    def apply_fill(self, fill: Fill) -> None:
        if fill.action == "SELL":
            if fill.side == Side.UP:
                self.up_shares = max(0.0, self.up_shares - fill.shares)
            else:
                self.down_shares = max(0.0, self.down_shares - fill.shares)
            self.sell_proceeds += fill.notional
        else:
            if fill.side == Side.UP:
                self.up_shares += fill.shares
                self.up_cost += fill.notional
            else:
                self.down_shares += fill.shares
                self.down_cost += fill.notional
        self.fees_paid += fill.fee

    def payout_for_winner(self, winner: Side) -> float:
        return self.up_shares if winner == Side.UP else self.down_shares


@dataclass
class StrategyState:
    """Runtime bankroll, PnL, and kill-switch state for a single strategy."""

    name: str
    initial_bankroll: float
    cash_balance: float
    realized_gross_pnl: float = 0.0
    total_fees: float = 0.0
    daily_realized_pnl: float = 0.0
    daily_utc_day: str = ""
    rounds_traded: int = 0
    rounds_won: int = 0
    maker_fills: int = 0
    taker_fills: int = 0
    halted: bool = False
    halt_reason: str = ""
    halt_until: float = 0.0
    halt_baseline_pnl: float = 0.0
    positions: dict[str, WindowPosition] = field(default_factory=dict)

    @property
    def net_pnl(self) -> float:
        return self.realized_gross_pnl - self.total_fees

    @property
    def win_rate(self) -> float:
        return (self.rounds_won / self.rounds_traded) if self.rounds_traded > 0 else 0.0

    @property
    def current_equity(self) -> float:
        """Total equity (cash + unsettled open position net cost basis), invariant mid-window."""
        open_net_cost = sum(
            p.up_cost + p.down_cost + p.fees_paid - p.sell_proceeds
            for p in self.positions.values()
        )
        return max(0.0, self.cash_balance + open_net_cost)

    def position_for(self, window_slug: str) -> WindowPosition:
        if window_slug not in self.positions:
            self.positions[window_slug] = WindowPosition()
        return self.positions[window_slug]


def round_to_tick(price: float, tick_size: float, mode: Literal["nearest", "down", "up"] = "nearest") -> float:
    """Round price to the nearest valid tick within [0.01, 0.99]."""
    tick = tick_size if tick_size > 0 else 0.01
    scaled = price / tick
    if mode == "down":
        q = math.floor(scaled + 1e-9)
    elif mode == "up":
        q = math.ceil(scaled - 1e-9)
    else:
        q = round(scaled)
    rounded = round(q * tick, 6)
    return min(0.99, max(0.01, rounded))
