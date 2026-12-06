"""Compounding A/B control for spot_fv_active (5% equity, $5-$25 cap)."""

from __future__ import annotations

from poly_btc5m.strategies.spot_fv_active import SpotFairValueActiveStrategy


class SpotFairValueActiveCompoundStrategy(SpotFairValueActiveStrategy):
    """Identical v0.9.3 entry/filters to spot_fv_active; sizing scales at 5% equity ($5-$25)."""

    name = "spot_fv_active_compound"
