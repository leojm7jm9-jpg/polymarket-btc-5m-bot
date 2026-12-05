"""Strategy 2 (v0.9.3): Active Spot Fair-Value Momentum variant (spot_fv_active)."""

from __future__ import annotations

from poly_btc5m.strategies.spot_fv import SpotFairValueStrategy


class SpotFairValueActiveStrategy(SpotFairValueStrategy):
    """v0.9.3 A/B variant: 60s warmup, $0.45-$0.65, >=2.8% net edge, 0.40 Kelly, vol_5m<0.00045, p_hat>=0.52."""

    name = "spot_fv_active"

    def __init__(self) -> None:
        super().__init__(
            min_ask=0.45,
            max_ask=0.65,
            min_net_edge=0.028,
            max_net_edge=0.16,
            max_spread=0.05,
            kelly_fraction=0.40,
            min_delta_pct=0.0005,
            open_warmup_sec=60.0,
            reentry_cooldown_sec=15.0,
            cooldown_sec=12.0,
            max_entries_per_window=2,
            z_scale=1.0,
            require_momentum_agree=True,
            max_vol_5m=0.00045,
            min_fair_prob=0.52,
        )
