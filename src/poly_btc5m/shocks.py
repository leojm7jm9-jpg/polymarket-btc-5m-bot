"""Fault-isolated live & offline market-shock telemetry collector and empirical playbook reporter (BTC 5m)."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
from typing import Any

from poly_btc5m.audit import load_jsonl, time_bucket_for_elapsed
from poly_btc5m.models import BtcSnapshot, MarketWindow, OrderBook, Side

logger = logging.getLogger(__name__)

SHOCK_TYPES: tuple[str, ...] = (
    "FLASH_PUMP",
    "FLASH_DUMP",
    "WHIPSAW_REVERSAL",
    "VOL_STORM_SPIKE",
    "BOOK_LIQUIDITY_SHOCK",
    "VENUE_DIVERGENCE",
    "TWAP_SPOT_DIVERGENCE",
)

HORIZONS_SEC: tuple[int, ...] = (5, 15, 30, 60)


@dataclass
class _OpenShock:
    event_id: str
    shock_type: str
    direction: str
    slug: str
    window_start_ts: int
    window_end_ts: int
    trigger_ts: float
    elapsed_sec: float
    remaining_sec: float
    time_bucket: str
    trigger_spot: float
    trigger_delta_pct: float
    trigger_twap_delta_pct: float
    trigger_dir_ask: float | None
    trigger_dir_bid: float | None
    severity_bps: float
    pre_shock: dict[str, Any]
    horizons: dict[int, dict[str, float | None]] = field(default_factory=dict)
    mfe_bps: float = 0.0
    mae_bps: float = 0.0
    reason: str = ""

    def to_record(
        self,
        *,
        status: str,
        winner: Side | None = None,
        strategy_pnls: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        dir_won: bool | None = None
        outcome_regime = "NEUTRAL"
        if winner is not None and self.direction in ("UP", "DOWN"):
            dir_won = (self.direction == winner.value)
            outcome_regime = "CONTINUATION" if dir_won else "MEAN_REVERSION"

        return {
            "event_id": self.event_id,
            "shock_type": self.shock_type,
            "direction": self.direction,
            "status": status,
            "slug": self.slug,
            "window_start_ts": self.window_start_ts,
            "window_end_ts": self.window_end_ts,
            "trigger_ts": round(self.trigger_ts, 3),
            "elapsed_sec": round(self.elapsed_sec, 2),
            "remaining_sec": round(self.remaining_sec, 2),
            "time_bucket": self.time_bucket,
            "trigger_spot": round(self.trigger_spot, 2),
            "trigger_delta_bps": round(self.trigger_delta_pct * 10000.0, 2),
            "trigger_twap_delta_bps": round(self.trigger_twap_delta_pct * 10000.0, 2),
            "trigger_dir_ask": self.trigger_dir_ask,
            "trigger_dir_bid": self.trigger_dir_bid,
            "severity_bps": round(self.severity_bps, 2),
            "pre_shock": self.pre_shock,
            "horizons": {str(k): v for k, v in sorted(self.horizons.items())},
            "mfe_bps": round(self.mfe_bps, 2),
            "mae_bps": round(self.mae_bps, 2),
            "winner": winner.value if winner is not None else None,
            "shock_direction_won": dir_won,
            "outcome_regime": outcome_regime,
            "strategy_pnls": strategy_pnls or {},
            "reason": self.reason,
        }


class ShockEventCollector:
    """Detects sudden BTC market shocks, tracks +5s/+15s/+30s/+60s follow-through, and binds outcomes."""

    def __init__(
        self,
        log_path: str | Path = "logs/shock_events.jsonl",
        cooldown_sec: float = 20.0,
        persist: bool = True,
    ) -> None:
        self.log_path = Path(log_path)
        self.cooldown_sec = max(1.0, float(cooldown_sec))
        self.persist = persist

        self._baseline: dict[str, deque[tuple[float, float, float | None]]] = {}
        self._window_extremes: dict[str, list[float]] = {}
        self._last_trigger_ts: dict[tuple[str, str], float] = {}
        self._open_events: list[_OpenShock] = []
        self._recent_shocks: deque[dict[str, Any]] = deque(maxlen=15)
        self.resolved_records: list[dict[str, Any]] = []
        self._seq: int = 0

    def _append_record(self, rec: dict[str, Any]) -> None:
        self.resolved_records.append(rec)
        if len(self.resolved_records) > 5000:
            self.resolved_records = self.resolved_records[-2500:]
        if not self.persist:
            return
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception as exc:
            logger.warning("BTC shock JSONL write failed (%s): %s", self.log_path, exc)

    def _prune_old_state(self, active_slug: str) -> None:
        if len(self._baseline) > 20:
            for k in list(self._baseline.keys())[:-10]:
                if k != active_slug:
                    self._baseline.pop(k, None)
                    self._window_extremes.pop(k, None)
        if len(self._last_trigger_ts) > 200:
            for k in list(self._last_trigger_ts.keys())[:-100]:
                if k[0] != active_slug:
                    self._last_trigger_ts.pop(k, None)

    @staticmethod
    def _dir_book(direction: str, up_book: OrderBook, down_book: OrderBook) -> OrderBook:
        return down_book if direction == "DOWN" else up_book

    def _update_open_events(
        self,
        now: float,
        slug: str,
        snap: BtcSnapshot,
        up_book: OrderBook,
        down_book: OrderBook,
    ) -> None:
        for ev in self._open_events:
            if ev.slug != slug:
                continue
            dt = now - ev.trigger_ts
            if dt <= 0.0 or ev.trigger_spot <= 0.0:
                continue

            raw_ret_bps = ((snap.spot - ev.trigger_spot) / ev.trigger_spot) * 10000.0
            sign = 1.0 if ev.direction == "UP" else (-1.0 if ev.direction == "DOWN" else 0.0)
            signed_bps = raw_ret_bps * sign if sign != 0.0 else raw_ret_bps

            if sign != 0.0:
                ev.mfe_bps = max(ev.mfe_bps, signed_bps)
                ev.mae_bps = min(ev.mae_bps, signed_bps)
            else:
                ev.mfe_bps = max(ev.mfe_bps, abs(raw_ret_bps))
                ev.mae_bps = min(ev.mae_bps, -abs(raw_ret_bps))

            dbk = self._dir_book(ev.direction, up_book, down_book)
            for h in HORIZONS_SEC:
                if h not in ev.horizons and dt >= float(h):
                    ask_d = (
                        round(dbk.best_ask - ev.trigger_dir_ask, 4)
                        if (dbk.best_ask is not None and ev.trigger_dir_ask is not None)
                        else None
                    )
                    bid_d = (
                        round(dbk.best_bid - ev.trigger_dir_bid, 4)
                        if (dbk.best_bid is not None and ev.trigger_dir_bid is not None)
                        else None
                    )
                    ev.horizons[h] = {
                        "spot_ret_bps": round(signed_bps, 2),
                        "dir_ask_delta": ask_d,
                        "dir_bid_delta": bid_d,
                    }

    def _flush_expired(self, now: float) -> None:
        kept: list[_OpenShock] = []
        for ev in self._open_events:
            if (now - ev.window_end_ts) > 600.0:
                self._append_record(ev.to_record(status="EXPIRED_UNRESOLVED"))
            else:
                kept.append(ev)
        if len(kept) > 250:
            for dropped in kept[:-250]:
                self._append_record(dropped.to_record(status="OVERFLOW_DROPPED"))
            kept = kept[-250:]
        self._open_events = kept

    def on_tick(
        self,
        now: float,
        window: MarketWindow,
        snap: BtcSnapshot,
        up_book: OrderBook,
        down_book: OrderBook,
        *,
        exchange_spread_bps: float | None = None,
    ) -> list[dict[str, Any]]:
        """Inspect current tick, update open shock horizons, and record any newly detected shocks."""
        triggered_summaries: list[dict[str, Any]] = []
        try:
            slug = window.slug
            buf = self._baseline.setdefault(slug, deque(maxlen=40))
            if not buf or (now - buf[-1][0]) >= 0.9:
                buf.append((now, snap.spot, up_book.mid_price))

            cur_d = snap.delta_pct
            ext = self._window_extremes.get(slug)
            if ext is None:
                ext = [cur_d, cur_d]
                self._window_extremes[slug] = ext
            else:
                ext[0] = max(ext[0], cur_d)
                ext[1] = min(ext[1], cur_d)
            max_d, min_d = ext[0], ext[1]

            self._update_open_events(now, slug, snap, up_book, down_book)

            spot_5s_ago = next((px for t, px, _ in reversed(buf) if (now - t) >= 4.5), None)
            spot_15s_ago = next((px for t, px, _ in reversed(buf) if (now - t) >= 14.0), None)
            mid_3s_ago = next((m for t, _, m in reversed(buf) if (now - t) >= 2.5 and m is not None), None)

            up_top3_usd = sum(lvl.price * lvl.size for lvl in up_book.asks[:3])
            dn_top3_usd = sum(lvl.price * lvl.size for lvl in down_book.asks[:3])
            min_top3_usd = min(up_top3_usd, dn_top3_usd)

            candidates: list[tuple[str, str, float, str]] = []

            # 1 & 2. Flash Pump / Flash Dump
            v10 = snap.binance_velocity_10s_pct
            m60 = snap.momentum_60s_pct
            if v10 >= 0.0010 or m60 >= 0.0025:
                candidates.append(
                    ("FLASH_PUMP", "UP", max(v10, m60) * 10000.0, f"bn_v10={v10*100:+.2f}%,m60={m60*100:+.2f}%")
                )
            elif v10 <= -0.0010 or m60 <= -0.0025:
                candidates.append(
                    ("FLASH_DUMP", "DOWN", max(-v10, -m60) * 10000.0, f"bn_v10={v10*100:+.2f}%,m60={m60*100:+.2f}%")
                )

            # 3. Whipsaw Reversal
            if (max_d >= 0.0012 and (max_d - cur_d) >= 0.0015) or (
                max_d >= 0.0010 and cur_d <= -0.0006
            ):
                candidates.append(
                    ("WHIPSAW_REVERSAL", "DOWN", (max_d - cur_d) * 10000.0, f"peak={max_d*100:+.2f}%->cur={cur_d*100:+.2f}%")
                )
            elif (min_d <= -0.0012 and (cur_d - min_d) >= 0.0015) or (
                min_d <= -0.0010 and cur_d >= 0.0006
            ):
                candidates.append(
                    ("WHIPSAW_REVERSAL", "UP", (cur_d - min_d) * 10000.0, f"trough={min_d*100:+.2f}%->cur={cur_d*100:+.2f}%")
                )

            # 4. Volatility Storm Spike
            v5m = snap.vol_5m_per_sqrt_sec
            v60m = snap.realized_vol_per_sqrt_sec
            vol_ratio = (v5m / v60m) if (v5m is not None and v60m > 0) else None
            if (v5m is not None and v5m >= 0.00042) or (vol_ratio is not None and vol_ratio >= 2.2):
                sev = (v5m * 10000.0) if v5m is not None else 0.0
                candidates.append(
                    ("VOL_STORM_SPIKE", "NEUTRAL", sev, f"v5m={v5m:.5f},ratio={vol_ratio:.2f}" if vol_ratio else f"v5m={v5m:.5f}")
                )

            # 5. CLOB Liquidity / Reprice Shock
            up_spr = up_book.spread or 0.0
            dn_spr = down_book.spread or 0.0
            mid_jump = (
                abs(up_book.mid_price - mid_3s_ago)
                if (up_book.mid_price is not None and mid_3s_ago is not None)
                else 0.0
            )
            if max(up_spr, dn_spr) >= 0.06 or min_top3_usd < 15.0 or mid_jump >= 0.12:
                candidates.append(
                    (
                        "BOOK_LIQUIDITY_SHOCK",
                        "NEUTRAL",
                        max(up_spr, dn_spr, mid_jump) * 100.0,
                        f"max_spr={max(up_spr, dn_spr):.2f},min_d3=${min_top3_usd:.1f},mid_j={mid_jump:.2f}",
                    )
                )

            # 6. Venue / Basis Divergence
            basis_bps = (abs(snap.basis_offset) / snap.spot * 10000.0) if snap.spot > 0 else 0.0
            ex_spr = exchange_spread_bps or 0.0
            if ex_spr >= 15.0 or basis_bps >= 15.0:
                candidates.append(
                    ("VENUE_DIVERGENCE", "NEUTRAL", max(ex_spr, basis_bps), f"ex_spr={ex_spr:.1f}bps,basis={basis_bps:.1f}bps")
                )

            # 7. Late-Window TWAP vs Spot Divergence
            rem = window.remaining_seconds(now)
            twap_d = snap.twap_delta_pct
            twap_gap = cur_d - twap_d
            if rem <= 90.0 and (
                (cur_d * twap_d < 0 and abs(twap_gap) >= 0.0008) or abs(twap_gap) >= 0.0015
            ):
                dir_t = "UP" if cur_d > twap_d else "DOWN"
                candidates.append(
                    ("TWAP_SPOT_DIVERGENCE", dir_t, abs(twap_gap) * 10000.0, f"spot_d={cur_d*10000:+.1f}bps,twap_d={twap_d*10000:+.1f}bps")
                )

            elapsed = window.elapsed_seconds(now)
            tb = time_bucket_for_elapsed(elapsed)
            for shock_type, direction, sev_bps, reason in candidates:
                key = (slug, shock_type)
                last_ts = self._last_trigger_ts.get(key)
                if last_ts is not None and (now - last_ts) < self.cooldown_sec:
                    continue
                self._last_trigger_ts[key] = now
                self._seq += 1

                dbk = self._dir_book(direction, up_book, down_book)
                pre_shock = {
                    "spot_5s_ago": spot_5s_ago,
                    "spot_15s_ago": spot_15s_ago,
                    "rsi_14": round(snap.rsi_14, 2) if snap.rsi_14 is not None else None,
                    "bb_pct_b": round(snap.bb_pct_b, 3) if snap.bb_pct_b is not None else None,
                    "vol_5m": snap.vol_5m_per_sqrt_sec,
                    "vol_60m": snap.realized_vol_per_sqrt_sec,
                    "up_spread": round(up_spr, 4),
                    "dn_spread": round(dn_spr, 4),
                    "min_top3_depth_usd": round(min_top3_usd, 2),
                }
                ev = _OpenShock(
                    event_id=f"{slug}:{shock_type}:{self._seq}",
                    shock_type=shock_type,
                    direction=direction,
                    slug=slug,
                    window_start_ts=window.window_start_ts,
                    window_end_ts=window.window_end_ts,
                    trigger_ts=now,
                    elapsed_sec=elapsed,
                    remaining_sec=rem,
                    time_bucket=tb,
                    trigger_spot=snap.spot,
                    trigger_delta_pct=cur_d,
                    trigger_twap_delta_pct=twap_d,
                    trigger_dir_ask=dbk.best_ask,
                    trigger_dir_bid=dbk.best_bid,
                    severity_bps=sev_bps,
                    pre_shock=pre_shock,
                    reason=reason,
                )
                self._open_events.append(ev)
                summary = {
                    "ts": round(now, 1),
                    "slug": slug,
                    "type": shock_type,
                    "dir": direction,
                    "sev_bps": round(sev_bps, 1),
                    "bucket": tb,
                    "reason": reason,
                }
                self._recent_shocks.append(summary)
                triggered_summaries.append(summary)

            self._flush_expired(now)
            self._prune_old_state(slug)
        except Exception as exc:
            logger.debug("BTC ShockEventCollector.on_tick skipped: %s", exc)
        return triggered_summaries

    def on_window_resolved(
        self,
        window_slug: str,
        winner: Side,
        strategy_pnls: dict[str, float] | None = None,
    ) -> int:
        flushed = 0
        try:
            kept: list[_OpenShock] = []
            for ev in self._open_events:
                if ev.slug == window_slug:
                    self._append_record(
                        ev.to_record(status="RESOLVED", winner=winner, strategy_pnls=strategy_pnls)
                    )
                    flushed += 1
                else:
                    kept.append(ev)
            self._open_events = kept
        except Exception as exc:
            logger.debug("BTC ShockEventCollector.on_window_resolved skipped: %s", exc)
        return flushed

    def recent_summary(self, limit: int = 10) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        return list(self._recent_shocks)[-limit:]

    def close(self) -> None:
        try:
            for ev in self._open_events:
                self._append_record(ev.to_record(status="SHUTDOWN_UNRESOLVED"))
            self._open_events.clear()
        except Exception:
            pass


def compute_shock_report(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate shock JSONL records into 3 empirical tables: by_type, by_time_bucket, by_strategy_regime."""
    by_type_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_bucket_rows: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    by_strat_rows: dict[tuple[str, str], list[float]] = defaultdict(list)

    for ev in events:
        st = str(ev.get("shock_type") or "UNKNOWN")
        tb = str(ev.get("time_bucket") or "unknown")
        by_type_rows[st].append(ev)
        by_bucket_rows[(st, tb)].append(ev)
        spnls = ev.get("strategy_pnls") or {}
        if isinstance(spnls, dict):
            for sname, pnl in spnls.items():
                by_strat_rows[(st, str(sname))].append(float(pnl))

    def _avg(vals: list[float]) -> float | None:
        return round(sum(vals) / len(vals), 2) if vals else None

    by_type: dict[str, dict[str, Any]] = {}
    for st in sorted(by_type_rows):
        rows = by_type_rows[st]
        resolved = [r for r in rows if r.get("status") == "RESOLVED"]
        dir_resolved = [r for r in resolved if r.get("shock_direction_won") is not None]
        cont_wins = sum(1 for r in dir_resolved if r.get("shock_direction_won") is True)
        h_vals: dict[int, list[float]] = {h: [] for h in HORIZONS_SEC}
        ask_5_vals: list[float] = []
        ask_15_vals: list[float] = []
        mfe_vals: list[float] = []
        mae_vals: list[float] = []
        for r in rows:
            if r.get("mfe_bps") is not None:
                mfe_vals.append(float(r["mfe_bps"]))
            if r.get("mae_bps") is not None:
                mae_vals.append(float(r["mae_bps"]))
            hs = r.get("horizons") or {}
            for h in HORIZONS_SEC:
                hd = hs.get(str(h))
                if isinstance(hd, dict) and hd.get("spot_ret_bps") is not None:
                    h_vals[h].append(float(hd["spot_ret_bps"]))
            if isinstance(hs.get("5"), dict) and hs["5"].get("dir_ask_delta") is not None:
                ask_5_vals.append(float(hs["5"]["dir_ask_delta"]))
            if isinstance(hs.get("15"), dict) and hs["15"].get("dir_ask_delta") is not None:
                ask_15_vals.append(float(hs["15"]["dir_ask_delta"]))

        by_type[st] = {
            "count": len(rows),
            "resolved": len(resolved),
            "directional_resolved": len(dir_resolved),
            "continuation_win_rate": round(cont_wins / len(dir_resolved), 4) if dir_resolved else None,
            "avg_ret_5s_bps": _avg(h_vals[5]),
            "avg_ret_15s_bps": _avg(h_vals[15]),
            "avg_ret_30s_bps": _avg(h_vals[30]),
            "avg_ret_60s_bps": _avg(h_vals[60]),
            "avg_mfe_bps": _avg(mfe_vals),
            "avg_mae_bps": _avg(mae_vals),
            "avg_ask_delta_5s": round(sum(ask_5_vals) / len(ask_5_vals), 4) if ask_5_vals else None,
            "avg_ask_delta_15s": round(sum(ask_15_vals) / len(ask_15_vals), 4) if ask_15_vals else None,
        }

    by_time_bucket: list[dict[str, Any]] = []
    for (st, tb), rows in sorted(by_bucket_rows.items()):
        dir_resolved = [
            r for r in rows if r.get("status") == "RESOLVED" and r.get("shock_direction_won") is not None
        ]
        cont_wins = sum(1 for r in dir_resolved if r.get("shock_direction_won") is True)
        by_time_bucket.append(
            {
                "shock_type": st,
                "time_bucket": tb,
                "count": len(rows),
                "directional_resolved": len(dir_resolved),
                "continuation_win_rate": round(cont_wins / len(dir_resolved), 4) if dir_resolved else None,
            }
        )

    by_strategy_regime: list[dict[str, Any]] = []
    for (st, sname), pnls in sorted(by_strat_rows.items()):
        wins = sum(1 for p in pnls if p > 0)
        by_strategy_regime.append(
            {
                "shock_type": st,
                "strategy_name": sname,
                "rounds": len(pnls),
                "wins": wins,
                "win_rate": round(wins / len(pnls), 4) if pnls else 0.0,
                "net_pnl": round(sum(pnls), 2),
            }
        )

    return {
        "total_events": len(events),
        "by_type": by_type,
        "by_time_bucket": by_time_bucket,
        "by_strategy_regime": by_strategy_regime,
    }


def format_shock_markdown(report: dict[str, Any], title: str = "BTC 5m Shock Playbook Report") -> str:
    lines: list[str] = [f"# {title}", f"Total Shock Events: {report.get('total_events', 0)}", ""]
    lines.append("## 1. Shock Taxonomy & Post-Shock Follow-Through")
    lines.append(
        "| Shock Type | Count | Dir Resolved | Cont. Win% | +5s bps | +15s bps | +30s bps | +60s bps | MFE bps | MAE bps | Ask +5s | Ask +15s |"
    )
    lines.append("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for st, row in sorted((report.get("by_type") or {}).items()):
        cwr = f"{row['continuation_win_rate']*100:.1f}%" if row["continuation_win_rate"] is not None else "-"
        def _f(v: Any, fmt: str = "+.1f") -> str:
            return format(v, fmt) if v is not None else "-"
        lines.append(
            f"| `{st}` | {row['count']} | {row['directional_resolved']} | {cwr} | "
            f"{_f(row['avg_ret_5s_bps'])} | {_f(row['avg_ret_15s_bps'])} | "
            f"{_f(row['avg_ret_30s_bps'])} | {_f(row['avg_ret_60s_bps'])} | "
            f"{_f(row['avg_mfe_bps'])} | {_f(row['avg_mae_bps'])} | "
            f"{_f(row['avg_ask_delta_5s'], '+.3f')} | {_f(row['avg_ask_delta_15s'], '+.3f')} |"
        )

    lines.append("")
    lines.append("## 2. Strategy Performance Under Each Shock Regime")
    lines.append("| Shock Type | Strategy | Trades | Wins | Win% | Net PnL |")
    lines.append("| :--- | :--- | ---: | ---: | ---: | ---: |")
    for r in sorted(
        report.get("by_strategy_regime") or [],
        key=lambda x: (x["shock_type"], -x["net_pnl"]),
    ):
        lines.append(
            f"| `{r['shock_type']}` | `{r['strategy_name']}` | {r['rounds']} | {r['wins']} | "
            f"{r['win_rate']*100:.1f}% | ${r['net_pnl']:+.2f} |"
        )
    return "\n".join(lines) + "\n"


def load_shock_jsonl(path: str | Path) -> list[dict[str, Any]]:
    return load_jsonl(path)
