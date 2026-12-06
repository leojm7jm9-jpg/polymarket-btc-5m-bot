"""Configuration management for the Polymarket 5m BTC trading bot."""

from __future__ import annotations

import os
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field


class CompoundingRule(BaseModel):
    """Capped equity-proportional per-window sizing rule for compounding A/B strategies."""

    equity_pct: float = Field(gt=0.0, le=0.25)
    min_window_usd: float = Field(default=5.0, gt=0.0)
    max_window_usd: float = Field(default=25.0, gt=0.0)


DEFAULT_COMPOUNDING_RULES: dict[str, CompoundingRule] = {
    "spot_fv_balanced_compound": CompoundingRule(
        equity_pct=0.04, min_window_usd=5.0, max_window_usd=20.0
    ),
    "spot_fv_active_compound": CompoundingRule(
        equity_pct=0.05, min_window_usd=5.0, max_window_usd=25.0
    ),
}


class BotConfig(BaseModel):
    """Runtime configuration with strict paper/live defaults."""

    mode: Literal["paper", "live"] = "paper"
    bankroll_usd: float = Field(default=200.0, gt=0.0)
    max_per_window_usd: float = Field(default=10.0, gt=0.0)
    daily_loss_limit_usd: float = Field(default=25.0, gt=0.0)
    halt_cooldown_sec: float = Field(default=5400.0, ge=0.0)
    extreme_daily_loss_multiplier: float = Field(default=2.0, ge=1.0)
    min_order_shares: float = Field(default=5.0, ge=1.0)
    strategies: list[str] = Field(
        default_factory=lambda: [
            "spot_fv_managed",
            "spot_fv_aggressive",
            "spot_fv_active",
            "spot_fv_active_compound",
            "spot_fv_balanced",
            "spot_fv_balanced_compound",
            "spot_fv",
        ]
    )
    compounding_rules: dict[str, CompoundingRule] = Field(
        default_factory=lambda: dict(DEFAULT_COMPOUNDING_RULES)
    )
    db_path: str = "data/trades.db"
    ticks_path: str = "data/btc5m_ticks_v09.jsonl"
    record_ticks: bool = True
    loop_interval_sec: float = Field(default=1.0, ge=0.2)
    tui_refresh_hz: float = Field(default=2.0, gt=0.0)
    sim_latency_ms: float = Field(default=250.0, ge=0.0)
    sim_slippage_ticks: int = Field(default=1, ge=0)

    # Live credentials (only required in live mode)
    private_key: str | None = None
    funder: str | None = None
    signature_type: int = 0
    api_key: str | None = None
    api_secret: str | None = None
    api_passphrase: str | None = None

    @classmethod
    def from_env(cls, env_file: str | None = ".env") -> BotConfig:
        """Load configuration from environment variables and optional .env file."""
        if env_file and os.path.exists(env_file):
            load_dotenv(env_file, override=False)

        raw_strats = os.getenv(
            "STRATEGIES",
            "spot_fv_managed,spot_fv_aggressive,spot_fv_active,spot_fv_active_compound,spot_fv_balanced,spot_fv_balanced_compound,spot_fv",
        )
        strategies = [s.strip() for s in raw_strats.split(",") if s.strip()]

        mode_val = os.getenv("BOT_MODE", "paper").strip().lower()
        mode: Literal["paper", "live"] = "live" if mode_val == "live" else "paper"

        return cls(
            mode=mode,
            bankroll_usd=float(os.getenv("BANKROLL_USD", "200.0")),
            max_per_window_usd=float(os.getenv("MAX_PER_WINDOW_USD", "10.0")),
            daily_loss_limit_usd=float(os.getenv("DAILY_LOSS_LIMIT_USD", "25.0")),
            halt_cooldown_sec=float(os.getenv("HALT_COOLDOWN_SEC", "5400.0")),
            extreme_daily_loss_multiplier=float(os.getenv("EXTREME_DAILY_LOSS_MULTIPLIER", "2.0")),
            min_order_shares=float(os.getenv("MIN_ORDER_SHARES", "5.0")),
            strategies=strategies,
            db_path=os.getenv("DB_PATH", "data/trades.db"),
            ticks_path=os.getenv("TICKS_PATH", "data/btc5m_ticks_v09.jsonl"),
            record_ticks=os.getenv("RECORD_TICKS", "true").strip().lower() not in {"0", "false", "no"},
            sim_latency_ms=float(os.getenv("SIM_LATENCY_MS", "250.0")),
            sim_slippage_ticks=int(os.getenv("SIM_SLIPPAGE_TICKS", "1")),
            private_key=os.getenv("POLYMARKET_PRIVATE_KEY") or None,
            funder=os.getenv("POLYMARKET_FUNDER") or None,
            signature_type=int(os.getenv("POLYMARKET_SIGNATURE_TYPE", "0")),
            api_key=os.getenv("POLYMARKET_API_KEY") or None,
            api_secret=os.getenv("POLYMARKET_API_SECRET") or None,
            api_passphrase=os.getenv("POLYMARKET_API_PASSPHRASE") or None,
        )
