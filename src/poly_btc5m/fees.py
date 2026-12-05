"""Polymarket dynamic crypto taker & zero-fee maker fee calculations."""

from __future__ import annotations

from poly_btc5m.models import FeeSchedule


def taker_fee_per_share(price: float, schedule: FeeSchedule) -> float:
    """Compute Polymarket dynamic taker fee per share at execution price p.

    Formula: rate * (p * (1 - p)) ** exponent
    """
    p = min(0.999, max(0.001, float(price)))
    base = max(0.0, p * (1.0 - p))
    return float(schedule.rate) * (base ** float(schedule.exponent))


def calculate_fee(
    shares: float,
    price: float,
    is_maker: bool,
    schedule: FeeSchedule,
) -> float:
    """Calculate total USDC fee for an order fill.

    Resting maker limit orders pay 0.0 when `taker_only` is True.
    """
    if shares <= 0.0:
        return 0.0
    if is_maker and schedule.taker_only:
        return 0.0
    return float(shares) * taker_fee_per_share(price, schedule)
