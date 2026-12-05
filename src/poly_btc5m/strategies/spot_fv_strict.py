"""Strategy 2 (v0.4): High-Conviction Single-Shot Spot Fair-Value (spot_fv_strict)."""

from __future__ import annotations

from poly_btc5m.strategies.spot_fv import SpotFairValueStrategy


class SpotFairValueStrictStrategy(SpotFairValueStrategy):
    """Conservative A/B variant of spot_fv: 60s warmup, $0.42-$0.65, >=6% net edge, 1 shot/window."""

    name = "spot_fv_strict"

    def __init__(self) -> None:
        super().__init__(
            min_ask=0.45,
            max_ask=0.72,
            min_net_edge=0.045,
            min_delta_pct=0.0010,
            open_warmup_sec=120.0,
            reentry_cooldown_sec=30.0,
            cooldown_sec=20.0,
            max_entries_per_window=1,
        )
