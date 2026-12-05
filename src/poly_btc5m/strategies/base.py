"""Base classes and shared probability math for 5-minute BTC strategies."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from poly_btc5m.models import (
    BtcSnapshot,
    MarketWindow,
    OrderBook,
    OrderIntent,
    RestingOrder,
    Side,
    WindowPosition,
)


def norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution function."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def compute_up_z_and_prob(
    btc: BtcSnapshot,
    window: MarketWindow,
    now: float,
    z_scale: float = 1.0,
) -> tuple[float, float]:
    """Compute `(z_up, P(TWAP_end >= window_open))` using the shared spot->TWAP ramp."""
    if btc.window_open <= 0 or btc.spot <= 0:
        return 0.0, 0.5

    remaining = max(1.0, window.remaining_seconds(now))
    if remaining >= 90.0:
        twap_weight = 0.0
    else:
        twap_weight = min(0.85, max(0.0, (90.0 - remaining) / 90.0 * 0.85))
    effective_price = (1.0 - twap_weight) * btc.spot + twap_weight * btc.twap_60s

    sigma_t = max(1e-6, btc.realized_vol_per_sqrt_sec * math.sqrt(remaining))
    z = (math.log(effective_price / btc.window_open) / sigma_t) * z_scale
    z = max(-6.0, min(6.0, z))
    return z, min(0.99, max(0.01, norm_cdf(z)))


def estimate_up_probability(
    btc: BtcSnapshot,
    window: MarketWindow,
    now: float,
    z_scale: float = 1.0,
) -> float:
    """Digital-option probability P(TWAP_end >= window_open).

    Uses pure live spot early/mid-window and ramps toward 60s TWAP in the final 90s
    (matching Chainlink's 60s TWAP settlement window without early-window lag).
    """
    _, prob = compute_up_z_and_prob(btc, window, now, z_scale=z_scale)
    return prob


@dataclass(frozen=True)
class StrategyContext:
    """Immutable snapshot passed to each strategy on every evaluation tick."""

    now: float
    window: MarketWindow
    btc: BtcSnapshot
    up_book: OrderBook
    down_book: OrderBook
    position: WindowPosition
    resting_orders: list[RestingOrder]
    available_cash: float
    max_per_window_usd: float
    min_order_shares: float


@dataclass
class StrategyDecision:
    """Orders to submit and resting sides to cancel on this tick."""

    orders_to_place: list[OrderIntent] = field(default_factory=list)
    cancel_sides: list[Side] = field(default_factory=list)


class BaseStrategy(ABC):
    """Abstract interface implemented by every 5-minute BTC strategy."""

    name: str = "base"
    last_skip_reason: str = ""

    def _skip(self, reason: str) -> StrategyDecision:
        self.last_skip_reason = reason
        return StrategyDecision()

    @abstractmethod
    def evaluate(self, ctx: StrategyContext) -> StrategyDecision:
        """Compute desired order placements or cancellations."""

    def on_order_result(self, window_slug: str, filled: bool, now: float) -> None:
        """Optional callback notified after execution attempt so unfilled orders don't burn slots."""
