"""Strategy (v0.9.2): Aggressive Spot Fair-Value Momentum variant (spot_fv_aggressive)."""

from __future__ import annotations

from poly_btc5m.strategies.spot_fv import SpotFairValueStrategy


class SpotFairValueAggressiveStrategy(SpotFairValueStrategy):
    """High-frequency aggressive variant: 45s warmup, $0.35-$0.76, >=2.0% edge, 0.55 Kelly, up to 3 entries."""

    name = "spot_fv_aggressive"

    def __init__(self) -> None:
        super().__init__(
            min_ask=0.35,
            max_ask=0.76,
            min_net_edge=0.020,
            max_net_edge=0.18,
            max_spread=0.06,
            kelly_fraction=0.55,
            min_delta_pct=0.00035,
            open_warmup_sec=45.0,
            reentry_cooldown_sec=10.0,
            cooldown_sec=10.0,
            max_entries_per_window=3,
            max_attempts_per_window=6,
            z_scale=1.05,
            require_momentum_agree=True,
        )
