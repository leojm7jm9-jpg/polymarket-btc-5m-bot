"""Tests for the read-only Web Dashboard server and SQLite payload builder."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from poly_btc5m.models import Fill, MarketWindow, OrderType, Side
from poly_btc5m.storage import TradeStore
from poly_btc5m.web_dashboard import (
    WebDashboardServer,
    build_dashboard_payload,
    resolve_db_path,
)


def _seed_sample_data(data_dir: Path) -> Path:
    db_path = data_dir / "v05_paper.db"
    store = TradeStore(str(db_path))
    try:
        w1 = MarketWindow(
            slug="btc-updown-5m-1796350000",
            title="BTC 5m #1",
            condition_id="cid1",
            up_token_id="up1",
            down_token_id="dn1",
            window_start_ts=1796350000,
            window_end_ts=1796350300,
        )
        w2 = MarketWindow(
            slug="btc-updown-5m-1796350300",
            title="BTC 5m #2",
            condition_id="cid2",
            up_token_id="up2",
            down_token_id="dn2",
            window_start_ts=1796350300,
            window_end_ts=1796350600,
        )
        w3 = MarketWindow(
            slug="btc-updown-5m-1796350600",
            title="BTC 5m #3 (live)",
            condition_id="cid3",
            up_token_id="up3",
            down_token_id="dn3",
            window_start_ts=1796350600,
            window_end_ts=1796350900,
        )
        store.record_window(w1, btc_open_price=95000.0)
        store.record_window(w2, btc_open_price=95100.0)
        store.record_window(w3, btc_open_price=95200.0)
        store.mark_window_resolved(w1.slug, Side.UP, 1796350310.0)
        store.mark_window_resolved(w2.slug, Side.DOWN, 1796350610.0)

        # Round 1: spot_fv wins (+4.80 net)
        store.record_fill(
            Fill(
                fill_id="f1",
                order_id="o1",
                strategy_name="spot_fv",
                window_slug=w1.slug,
                side=Side.UP,
                order_type=OrderType.TAKER_IOC,
                price=0.50,
                shares=10.0,
                fee=0.20,
                is_maker=False,
                timestamp=1796350120.0,
                reason="fv edge",
            )
        )
        store.record_settlement(
            strategy_name="spot_fv",
            window_slug=w1.slug,
            winner=Side.UP,
            up_shares=10.0,
            down_shares=0.0,
            gross_cost=5.0,
            fees=0.20,
            payout=10.0,
            net_pnl=4.80,
            settled_at=1796350310.0,
        )

        # Round 2: spot_fv loses (-2.10 net)
        store.record_fill(
            Fill(
                fill_id="f2",
                order_id="o2",
                strategy_name="spot_fv",
                window_slug=w2.slug,
                side=Side.UP,
                order_type=OrderType.TAKER_IOC,
                price=0.50,
                shares=4.0,
                fee=0.10,
                is_maker=False,
                timestamp=1796350420.0,
                reason="fv edge",
            )
        )
        store.record_settlement(
            strategy_name="spot_fv",
            window_slug=w2.slug,
            winner=Side.DOWN,
            up_shares=4.0,
            down_shares=0.0,
            gross_cost=2.0,
            fees=0.10,
            payout=0.0,
            net_pnl=-2.10,
            settled_at=1796350610.0,
        )

        # Round 3 (unresolved): open position for spot_fv_strict
        store.record_fill(
            Fill(
                fill_id="f3",
                order_id="o3",
                strategy_name="spot_fv_strict",
                window_slug=w3.slug,
                side=Side.DOWN,
                order_type=OrderType.TAKER_IOC,
                price=0.60,
                shares=5.0,
                fee=0.12,
                is_maker=False,
                timestamp=1796350720.0,
                reason="strict entry",
            )
        )
    finally:
        store.close()

    (data_dir / "auto_review_state.json").write_text(
        json.dumps(
            {
                "active_db": "data/v05_paper.db",
                "version": "v0.5",
                "last_reviewed_rounds": 0,
                "review_interval_rounds": 30,
            }
        ),
        encoding="utf-8",
    )
    return db_path


def test_build_dashboard_payload_and_path_validation(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _seed_sample_data(data_dir)
    # Create an extra DB (with 1 shared slug + 1 unique slug) and a .bak file (bak must be excluded)
    extra_store = TradeStore(str(data_dir / "v04_paper.db"))
    try:
        extra_store.record_window(
            MarketWindow(
                slug="btc-updown-5m-1796350000",  # shared with v05_paper.db
                title="BTC 5m #1",
                condition_id="cid1",
                up_token_id="up1",
                down_token_id="dn1",
                window_start_ts=1796350000,
                window_end_ts=1796350300,
            ),
            btc_open_price=95000.0,
        )
        extra_store.mark_window_resolved("btc-updown-5m-1796350000", Side.UP, 1796350310.0)
        extra_store.record_window(
            MarketWindow(
                slug="btc-updown-5m-1796349700",  # unique to v04_paper.db
                title="BTC 5m #0",
                condition_id="cid0",
                up_token_id="up0",
                down_token_id="dn0",
                window_start_ts=1796349700,
                window_end_ts=1796350000,
            ),
            btc_open_price=94900.0,
        )
        extra_store.mark_window_resolved("btc-updown-5m-1796349700", Side.DOWN, 1796350010.0)
    finally:
        extra_store.close()
    (data_dir / "v05_paper.db.bak").write_text("bak", encoding="utf-8")

    payload = build_dashboard_payload(data_dir=data_dir, bankroll_usd=200.0)
    meta = payload["meta"]
    assert meta["version"] == "v0.5"
    assert meta["active_db"] == "v05_paper.db"
    assert meta["selected_db"] == "v05_paper.db"
    assert meta["is_following_active"] is True
    assert meta["resolved_windows"] == 2
    assert meta["total_windows"] == 3
    assert meta["cumulative_resolved_windows"] == 3
    assert "v05_paper.db" in meta["available_dbs"]
    assert "v05_paper.db.bak" not in meta["available_dbs"]

    lb_by_name = {r["strategy_name"]: r for r in payload["leaderboard"]}
    sf = lb_by_name["spot_fv"]
    assert sf["rounds"] == 2
    assert sf["wins"] == 1
    assert sf["win_rate"] == 50.0
    assert sf["net_pnl"] == 2.7
    assert sf["max_drawdown"] == 2.1
    assert sf["profit_factor"] == round(4.80 / 2.10, 2)
    assert sf["taker_fills"] == 2
    assert sf["maker_fills"] == 0

    strict = lb_by_name["spot_fv_strict"]
    assert strict["open_pos"]["down_shares"] == 5.0
    assert strict["open_pos"]["cost"] == 3.12
    assert strict["cash"] == round(200.0 - 3.12, 2)

    assert "spot_fv_managed" in lb_by_name
    assert "spot_fv_aggressive" in lb_by_name
    assert "spot_fv_balanced" in lb_by_name
    assert "spot_fv_balanced_compound" in lb_by_name
    assert "spot_fv_active" in lb_by_name
    assert "spot_fv_active_compound" in lb_by_name
    assert payload["recent_fills"][0]["action"] == "BUY"
    assert "daily_pnl" in sf and "halted" in sf and "last_skip_reason" in sf
    assert "calibration" in payload and "buckets" in payload["calibration"]
    assert sf["halted"] is False
    assert len(payload["equity_curves"]["spot_fv"]) == 2
    assert payload["equity_curves"]["spot_fv"][-1]["cum_pnl"] == 2.7
    assert len(payload["recent_windows"]) == 3
    assert len(payload["recent_fills"]) == 3
    assert len(payload["recent_settlements"]) == 2

    with pytest.raises(ValueError):
        resolve_db_path(data_dir, requested_db_name="../secret.db")
    with pytest.raises(ValueError):
        resolve_db_path(data_dir, requested_db_name="/etc/passwd")
    with pytest.raises(ValueError):
        resolve_db_path(data_dir, requested_db_name="missing.db")


def test_web_dashboard_http_endpoints(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _seed_sample_data(data_dir)

    server = WebDashboardServer(
        host="127.0.0.1",
        port=0,
        data_dir=data_dir,
        enable_live_feeds=False,
        bankroll_usd=200.0,
    )
    server.start_background()
    try:
        base_url = f"http://127.0.0.1:{server.actual_port}"
        with httpx.Client(timeout=5.0) as client:
            health = client.get(f"{base_url}/health")
            assert health.status_code == 200
            assert health.json() == {"ok": True}

            index = client.get(f"{base_url}/")
            assert index.status_code == 200
            assert "Polymarket 5m BTC 即時監控面板" in index.text
            assert "total-rounds-badge" in index.text
            assert "/api/state" in index.text

            state = client.get(f"{base_url}/api/state")
            assert state.status_code == 200
            body = state.json()
            for key in (
                "meta",
                "market",
                "leaderboard",
                "equity_curves",
                "recent_windows",
                "recent_fills",
                "recent_settlements",
            ):
                assert key in body

            bad = client.get(f"{base_url}/api/state?db=../evil.db")
            assert bad.status_code == 400
    finally:
        server.stop()
