from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from poly_btc5m.audit import (
    AuditLogger,
    calc_audit_fee_usd,
    compute_audit_report,
    format_audit_markdown,
    load_jsonl,
    time_bucket_for_elapsed,
)
from poly_btc5m.feeds.btc_spot import BtcSpotFeed


def test_btc_spot_audit_telemetry() -> None:
    feed = BtcSpotFeed()
    base = 1796350000.0
    for i in range(20):
        feed._on_usd_tick("coinbase", 90000.0 + i * 5.0, base + i, "coinbase-ws")
        feed._on_usd_tick("kraken", 90009.0 + i * 5.0, base + i, "kraken-ws")
    tel = feed.get_audit_telemetry(base + 19)
    assert tel["sigma_5m_shadow"] is not None and tel["sigma_5m_shadow"] > 0.0
    assert tel["exchange_spread_bps"] is not None and tel["exchange_spread_bps"] > 0.0
    health = feed.pop_exchange_health()
    assert health["coinbase"]["disconnects"] == 0


def test_compute_up_z_and_prob_consistency() -> None:
    from poly_btc5m.models import BtcSnapshot, MarketWindow
    from poly_btc5m.strategies.base import compute_up_z_and_prob, estimate_up_probability, norm_cdf

    win = MarketWindow(
        slug="btc-updown-5m-1700000000",
        title="t",
        condition_id="c",
        up_token_id="u",
        down_token_id="d",
        window_start_ts=1700000000,
        window_end_ts=1700000300,
    )
    btc = BtcSnapshot(
        spot=95150.0,
        twap_60s=95050.0,
        window_open=95000.0,
        realized_vol_per_sqrt_sec=0.0003,
        source="usd-median(3)",
        timestamp=1700000120.0,
    )
    z_up, p_up = compute_up_z_and_prob(btc, win, 1700000120.0, z_scale=1.05)
    assert p_up == pytest.approx(estimate_up_probability(btc, win, 1700000120.0, z_scale=1.05))
    assert p_up == pytest.approx(min(0.99, max(0.01, norm_cdf(z_up))))


def test_time_bucket_mapping() -> None:
    assert time_bucket_for_elapsed(0.0) == "0-60s"
    assert time_bucket_for_elapsed(59.9) == "0-60s"
    assert time_bucket_for_elapsed(60.0) == "60-120s"
    assert time_bucket_for_elapsed(120.0) == "120-180s"
    assert time_bucket_for_elapsed(180.0) == "180-240s"
    assert time_bucket_for_elapsed(240.0) == "240-300s"
    assert time_bucket_for_elapsed(299.9) == "240-300s"


def test_audit_logger_append_and_fault_isolation(tmp_path: Path) -> None:
    logger = AuditLogger(tmp_path / "logs")
    assert logger.log_signal({"round_id": "r1", "status": "FILLED"}) is True
    assert logger.log_signal({"round_id": "r2", "status": "UNFILLED_SLIPPED"}) is True
    assert logger.log_round({"round_id": "r1", "polymarket_winner": "UP"}) is True

    sigs = load_jsonl(logger.signals_path)
    rnds = load_jsonl(logger.rounds_path)
    assert len(sigs) == 2
    assert sigs[0]["round_id"] == "r1"
    assert sigs[1]["status"] == "UNFILLED_SLIPPED"
    assert len(rnds) == 1
    assert rnds[0]["polymarket_winner"] == "UP"

    # Write failure must never raise into caller
    with patch.object(Path, "open", side_effect=OSError("disk full")):
        assert logger.log_signal({"round_id": "r3"}) is False
        assert logger.log_round({"round_id": "r3"}) is False


def test_compute_audit_report_ghost_oracle_buckets_calibration() -> None:
    rounds = [
        {
            "round_id": "r1",
            "market_slug": "r1",
            "internal_predicted_winner": "UP",
            "internal_margin_bps": 1.2,
            "polymarket_winner": "UP",
            "basis_usd": None,
            "direction_mismatch": False,
        },
        {
            "round_id": "r2",
            "market_slug": "r2",
            "internal_predicted_winner": "UP",
            "internal_margin_bps": 2.5,
            "polymarket_winner": "DOWN",
            "basis_usd": 12.0,
            "direction_mismatch": True,
        },
        {
            "round_id": "r3",
            "market_slug": "r3",
            "internal_predicted_winner": "DOWN",
            "internal_margin_bps": 4.0,
            "polymarket_winner": "UP",
            "basis_usd": -4.0,
            "direction_mismatch": True,
        },
    ]

    signals = [
        # r1: FILLED UP wins, attempt 1, bucket 60-120s
        {
            "event_ts_ms": 1000,
            "round_id": "r1",
            "strategy": "spot_fv_active",
            "attempt_index": 1,
            "time_bucket": "60-120s",
            "status": "FILLED",
            "side": "UP",
            "signal_ask": 0.55,
            "post_delay_ask": 0.56,
            "fill_price": 0.57,
            "intended_shares": 10.0,
            "fee_usd": calc_audit_fee_usd(10.0, 0.57),
            "p_hat": 0.65,
        },
        # r2: FILLED UP loses due to oracle mismatch (win -> loss), attempt 2, bucket 180-240s
        {
            "event_ts_ms": 2000,
            "round_id": "r2",
            "strategy": "spot_fv_active",
            "attempt_index": 2,
            "time_bucket": "180-240s",
            "status": "FILLED",
            "side": "UP",
            "signal_ask": 0.60,
            "post_delay_ask": 0.61,
            "fill_price": 0.62,
            "intended_shares": 10.0,
            "fee_usd": calc_audit_fee_usd(10.0, 0.62),
            "p_hat": 0.70,
        },
        # r3: FILLED UP wins due to oracle mismatch (loss -> win), attempt 1, bucket 240-300s
        {
            "event_ts_ms": 3000,
            "round_id": "r3",
            "strategy": "spot_fv_active",
            "attempt_index": 1,
            "time_bucket": "240-300s",
            "status": "FILLED",
            "side": "UP",
            "signal_ask": 0.45,
            "post_delay_ask": 0.46,
            "fill_price": 0.47,
            "intended_shares": 10.0,
            "fee_usd": calc_audit_fee_usd(10.0, 0.47),
            "p_hat": 0.55,
        },
        # r1: UNFILLED_SLIPPED UP (would have won)
        {
            "event_ts_ms": 1500,
            "round_id": "r1",
            "strategy": "spot_fv_active",
            "attempt_index": 1,
            "time_bucket": "120-180s",
            "status": "UNFILLED_SLIPPED",
            "side": "UP",
            "signal_ask": 0.50,
            "post_delay_ask": 0.54,
            "fill_price": None,
            "intended_shares": 10.0,
            "p_hat": 0.60,
        },
    ]

    rep = compute_audit_report(signals, rounds)
    t1 = rep["table1_execution"]["spot_fv_active"]
    assert t1["FILLED"]["count"] == 3
    assert t1["FILLED"]["wins"] == 2
    assert t1["UNFILLED_SLIPPED"]["count"] == 1
    assert t1["hypo_at_signal_ask"]["count"] == 1
    assert t1["hypo_at_signal_ask"]["net_pnl"] == pytest.approx(
        10.0 - 10.0 * 0.50 - calc_audit_fee_usd(10.0, 0.50)
    )
    assert t1["hypo_at_post_delay_ask"]["net_pnl"] == pytest.approx(
        10.0 - 10.0 * 0.55 - calc_audit_fee_usd(10.0, 0.55)
    )

    split = rep["table1_attempt_split"]["spot_fv_active"]
    assert split["attempt_1"]["count"] == 2
    assert split["attempt_1"]["wins"] == 2
    assert split["attempt_retry"]["count"] == 1
    assert split["attempt_retry"]["wins"] == 0

    oracle = rep["table2_oracle"]
    assert oracle["total_rounds"] == 3
    assert oracle["mismatch_count"] == 2
    assert oracle["margin_bps_min"] == pytest.approx(2.5)
    assert oracle["margin_bps_max"] == pytest.approx(4.0)
    assert oracle["flipped_win_to_loss"] == 1
    assert oracle["flipped_loss_to_win"] == 1
    assert oracle["basis_usd"]["count"] == 2
    assert oracle["basis_usd"]["mean"] == pytest.approx(4.0)

    t3 = rep["table3_time_buckets"]["spot_fv_active"]
    assert t3["60-120s"]["count"] == 1
    assert t3["180-240s"]["count"] == 1
    assert t3["240-300s"]["count"] == 1

    cal = rep["table4_calibration"]["spot_fv_active"]["overall"]
    assert cal["count"] == 3
    assert cal["actual_win_rate"] == pytest.approx(2 / 3)
    assert cal["avg_p_hat"] == pytest.approx((0.65 + 0.70 + 0.55) / 3)

    from poly_btc5m.audit import compute_calibration_bins

    bins_rep = compute_calibration_bins(signals, rounds, bin_width=0.05)
    assert bins_rep["summary"]["total_filled"] == 3
    assert bins_rep["status_counts"]["UNFILLED_SLIPPED"] == 1
    assert len(bins_rep["buckets"]) == 3

    md = format_audit_markdown(rep)
    assert "## 1. 成交單 vs. 幽靈單" in md
    assert "## 2. 預言機基差與翻盤率統計" in md
    assert "## 3. 進場秒數區間表現" in md
    assert "## 4. 校準漂移檢查" in md
