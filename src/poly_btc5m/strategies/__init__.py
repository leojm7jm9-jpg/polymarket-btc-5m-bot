"""Strategy registry."""

from __future__ import annotations

from poly_btc5m.strategies.base import BaseStrategy
from poly_btc5m.strategies.gabagool_hedge import GabagoolHedgeStrategy
from poly_btc5m.strategies.gabagool_maker import GabagoolMakerStrategy
from poly_btc5m.strategies.late_sniper import LateSniperStrategy
from poly_btc5m.strategies.lead_lag_burst import LeadLagBurstStrategy
from poly_btc5m.strategies.maker_quote import MakerQuoteStrategy
from poly_btc5m.strategies.spot_fv import SpotFairValueStrategy
from poly_btc5m.strategies.spot_fv_active import SpotFairValueActiveStrategy
from poly_btc5m.strategies.spot_fv_active_compound import SpotFairValueActiveCompoundStrategy
from poly_btc5m.strategies.spot_fv_aggressive import SpotFairValueAggressiveStrategy
from poly_btc5m.strategies.spot_fv_balanced import SpotFairValueBalancedStrategy
from poly_btc5m.strategies.spot_fv_balanced_compound import SpotFairValueBalancedCompoundStrategy
from poly_btc5m.strategies.spot_fv_maker import SpotFairValueMakerStrategy
from poly_btc5m.strategies.spot_fv_managed import SpotFairValueManagedStrategy
from poly_btc5m.strategies.spot_fv_managed_v2 import SpotFairValueManagedV2Strategy
from poly_btc5m.strategies.spot_fv_strict import SpotFairValueStrictStrategy

STRATEGY_REGISTRY: dict[str, type[BaseStrategy]] = {
    SpotFairValueStrategy.name: SpotFairValueStrategy,
    SpotFairValueActiveStrategy.name: SpotFairValueActiveStrategy,
    SpotFairValueActiveCompoundStrategy.name: SpotFairValueActiveCompoundStrategy,
    SpotFairValueAggressiveStrategy.name: SpotFairValueAggressiveStrategy,
    SpotFairValueBalancedStrategy.name: SpotFairValueBalancedStrategy,
    SpotFairValueBalancedCompoundStrategy.name: SpotFairValueBalancedCompoundStrategy,
    SpotFairValueManagedStrategy.name: SpotFairValueManagedStrategy,
    SpotFairValueManagedV2Strategy.name: SpotFairValueManagedV2Strategy,
    SpotFairValueStrictStrategy.name: SpotFairValueStrictStrategy,
    SpotFairValueMakerStrategy.name: SpotFairValueMakerStrategy,
    GabagoolHedgeStrategy.name: GabagoolHedgeStrategy,
    GabagoolMakerStrategy.name: GabagoolMakerStrategy,
    LateSniperStrategy.name: LateSniperStrategy,
    LeadLagBurstStrategy.name: LeadLagBurstStrategy,
    MakerQuoteStrategy.name: MakerQuoteStrategy,
}


def build_strategies(names: list[str]) -> list[BaseStrategy]:
    """Instantiate configured strategies by name."""
    built: list[BaseStrategy] = []
    for name in names:
        cls = STRATEGY_REGISTRY.get(name)
        if cls is None:
            raise ValueError(
                f"Unknown strategy '{name}'. Available: {', '.join(sorted(STRATEGY_REGISTRY))}"
            )
        built.append(cls())
    return built


__all__ = [
    "BaseStrategy",
    "GabagoolHedgeStrategy",
    "GabagoolMakerStrategy",
    "LateSniperStrategy",
    "LeadLagBurstStrategy",
    "MakerQuoteStrategy",
    "SpotFairValueActiveStrategy",
    "SpotFairValueActiveCompoundStrategy",
    "SpotFairValueAggressiveStrategy",
    "SpotFairValueBalancedStrategy",
    "SpotFairValueBalancedCompoundStrategy",
    "SpotFairValueMakerStrategy",
    "SpotFairValueManagedStrategy",
    "SpotFairValueManagedV2Strategy",
    "SpotFairValueStrategy",
    "SpotFairValueStrictStrategy",
    "STRATEGY_REGISTRY",
    "build_strategies",
]
