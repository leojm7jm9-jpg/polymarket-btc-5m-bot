"""Compounding A/B control for spot_fv_balanced (4% equity, $5-$20 cap)."""

from __future__ import annotations

from poly_btc5m.strategies.spot_fv_balanced import SpotFairValueBalancedStrategy


class SpotFairValueBalancedCompoundStrategy(SpotFairValueBalancedStrategy):
    """Identical v0.9.3 entry/filters to spot_fv_balanced; sizing scales at 4% equity ($5-$20)."""

    name = "spot_fv_balanced_compound"

    def __init__(self) -> None:
        super().__init__()
        self.max_window_spend_usd = None
