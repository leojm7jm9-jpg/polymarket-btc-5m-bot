"""Strategy (v0.7): Balanced Spot Fair-Value with tighter $0.65 ceiling & $8 window cap."""

from __future__ import annotations

from poly_btc5m.strategies.spot_fv import SpotFairValueStrategy


class SpotFairValueBalancedStrategy(SpotFairValueStrategy):
    """Drawdown-controlled variant of spot_fv_active: $0.38-$0.65, >=2.8% net edge, 0.32 Kelly, $8 cap."""

    name = "spot_fv_balanced"

    def __init__(self) -> None:
        super().__init__(
            min_ask=0.38,
            max_ask=0.65,
            min_net_edge=0.028,
            max_net_edge=0.16,
            max_spread=0.05,
            kelly_fraction=0.32,
            min_delta_pct=0.0005,
            open_warmup_sec=60.0,
            reentry_cooldown_sec=15.0,
            cooldown_sec=12.0,
            max_entries_per_window=2,
            max_window_spend_usd=8.0,
            z_scale=1.0,
            require_momentum_agree=True,
        )
