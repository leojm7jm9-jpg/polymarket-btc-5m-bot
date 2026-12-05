"""Strategy (v0.9.3): Aggressive Spot Fair-Value Momentum variant (spot_fv_aggressive)."""

from __future__ import annotations

from poly_btc5m.strategies.spot_fv import SpotFairValueStrategy


class SpotFairValueAggressiveStrategy(SpotFairValueStrategy):
    """v0.9.3 Aggressive variant: 75s warmup, $0.45-$0.65, >=2.2% edge, 0.50 Kelly, up to 3 entries, vol_5m<0.00045."""

    name = "spot_fv_aggressive"

    def __init__(self) -> None:
        super().__init__(
            min_ask=0.45,
            max_ask=0.65,
            min_net_edge=0.022,
            max_net_edge=0.16,
            max_spread=0.05,
            kelly_fraction=0.50,
            min_delta_pct=0.0004,
            open_warmup_sec=75.0,
            reentry_cooldown_sec=10.0,
            cooldown_sec=10.0,
            max_entries_per_window=3,
            max_attempts_per_window=6,
            z_scale=1.0,
            require_momentum_agree=True,
            max_vol_5m=0.00045,
            min_fair_prob=0.52,
        )
