"""Configuration management for the Polymarket 5m BTC trading bot."""

from __future__ import annotations

import os
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel, Field


class BotConfig(BaseModel):
    """Runtime configuration with strict paper/live defaults."""

    mode: Literal["paper", "live"] = "paper"
    bankroll_usd: float = Field(default=200.0, gt=0.0)
    max_per_window_usd: float = Field(default=10.0, gt=0.0)
    daily_loss_limit_usd: float = Field(default=25.0, gt=0.0)
    min_order_shares: float = Field(default=5.0, ge=1.0)
    strategies: list[str] = Field(
        default_factory=lambda: [
            "spot_fv_managed",
            "spot_fv_aggressive",
            "spot_fv_active",
            "spot_fv_balanced",
            "spot_fv",
        ]
    )
    db_path: str = "data/trades.db"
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
            "spot_fv_managed,spot_fv_aggressive,spot_fv_active,spot_fv_balanced,spot_fv",
        )
        strategies = [s.strip() for s in raw_strats.split(",") if s.strip()]

        mode_val = os.getenv("BOT_MODE", "paper").strip().lower()
        mode: Literal["paper", "live"] = "live" if mode_val == "live" else "paper"

        return cls(
            mode=mode,
            bankroll_usd=float(os.getenv("BANKROLL_USD", "200.0")),
            max_per_window_usd=float(os.getenv("MAX_PER_WINDOW_USD", "10.0")),
            daily_loss_limit_usd=float(os.getenv("DAILY_LOSS_LIMIT_USD", "25.0")),
            min_order_shares=float(os.getenv("MIN_ORDER_SHARES", "5.0")),
            strategies=strategies,
            db_path=os.getenv("DB_PATH", "data/trades.db"),
            sim_latency_ms=float(os.getenv("SIM_LATENCY_MS", "250.0")),
            sim_slippage_ticks=int(os.getenv("SIM_SLIPPAGE_TICKS", "1")),
            private_key=os.getenv("POLYMARKET_PRIVATE_KEY") or None,
            funder=os.getenv("POLYMARKET_FUNDER") or None,
            signature_type=int(os.getenv("POLYMARKET_SIGNATURE_TYPE", "0")),
            api_key=os.getenv("POLYMARKET_API_KEY") or None,
            api_secret=os.getenv("POLYMARKET_API_SECRET") or None,
            api_passphrase=os.getenv("POLYMARKET_API_PASSPHRASE") or None,
        )
