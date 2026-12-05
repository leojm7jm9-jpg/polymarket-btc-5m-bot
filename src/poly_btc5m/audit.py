from __future__ import annotations

import json
import logging
import math
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TIME_BUCKETS: tuple[tuple[float, str], ...] = (
    (60.0, "0-60s"),
    (120.0, "60-120s"),
    (180.0, "120-180s"),
    (240.0, "180-240s"),
)


def time_bucket_for_elapsed(elapsed_sec: float) -> str:
    """Map round-elapsed seconds into standardized 60s audit buckets."""
    for upper, label in TIME_BUCKETS:
        if elapsed_sec < upper:
            return label
    return "240-300s"


def calc_audit_fee_usd(shares: float, price: float) -> float:
    """Compute taker fee via `shares * 0.05 * (p * (1 - p))`."""
    if shares <= 0 or not (0.0 < price < 1.0):
        return 0.0
    return shares * 0.05 * (price * (1.0 - price))


class AuditLogger:
    """Fault-isolated append-only JSONL logger for signals and round settlements."""

    def __init__(self, log_dir: str | Path = "logs") -> None:
        self.log_dir = Path(log_dir)
        self.signals_path = self.log_dir / "audit_signals.jsonl"
        self.rounds_path = self.log_dir / "audit_rounds.jsonl"

    def _append_jsonl(self, path: Path, record: dict[str, Any]) -> bool:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            return True
        except Exception as exc:
            logger.warning("Audit JSONL write failed (%s): %s", path, exc)
            return False

    def log_signal(self, record: dict[str, Any]) -> bool:
        """Append a signal/order-attempt audit record without raising."""
        return self._append_jsonl(self.signals_path, record)

    def log_round(self, record: dict[str, Any]) -> bool:
        """Append a settled-round audit record without raising."""
        return self._append_jsonl(self.rounds_path, record)


def load_jsonl(path: str | Path) -> list[dict[str, Any]]:
    """Load JSONL records, skipping blank or malformed lines."""
    p = Path(path)
    if not p.exists():
        return []
    rows: list[dict[str, Any]] = []
    with p.open("r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows.append(obj)
            except json.JSONDecodeError:
                continue
    return rows


def _pnl_for_trade(side: str, winner: str, price: float, shares: float, fee_usd: float) -> tuple[bool, float, float]:
    won = side == winner
    payout = shares if won else 0.0
    net = payout - (shares * price) - fee_usd
    return won, price, net


def _profit_factor(pnls: list[float]) -> float | None:
    gross_win = sum(p for p in pnls if p > 0)
    gross_loss = abs(sum(p for p in pnls if p < 0))
    if gross_loss <= 1e-12:
        return None if gross_win <= 1e-12 else float("inf")
    return gross_win / gross_loss


def _summarize_trades(records: list[tuple[bool, float, float]]) -> dict[str, Any]:
    """Summarize `(won, buy_price, net_pnl)` tuples."""
    n = len(records)
    if n == 0:
        return {"count": 0, "wins": 0, "win_rate": None, "avg_price": None, "net_pnl": 0.0, "pf": None}
    wins = sum(1 for w, _, _ in records if w)
    pnls = [pnl for _, _, pnl in records]
    prices = [px for _, px, _ in records]
    return {
        "count": n,
        "wins": wins,
        "win_rate": wins / n,
        "avg_price": sum(prices) / n,
        "net_pnl": sum(pnls),
        "pf": _profit_factor(pnls),
    }


def _calibration_stats(items: list[tuple[bool, float]]) -> dict[str, Any]:
    n = len(items)
    if n == 0:
        return {
            "count": 0,
            "actual_win_rate": None,
            "avg_p_hat": None,
            "drift": None,
            "brier": None,
            "log_loss": None,
        }
    actual_wr = sum(1.0 if y else 0.0 for y, _ in items) / n
    avg_p = sum(p for _, p in items) / n
    brier = sum(((1.0 if y else 0.0) - p) ** 2 for y, p in items) / n
    eps = 1e-6
    ll = -sum(
        (math.log(max(eps, min(1.0 - eps, p))) if y else math.log(max(eps, min(1.0 - eps, 1.0 - p))))
        for y, p in items
    ) / n
    return {
        "count": n,
        "actual_win_rate": actual_wr,
        "avg_p_hat": avg_p,
        "drift": actual_wr - avg_p,
        "brier": brier,
        "log_loss": ll,
    }


def compute_audit_report(
    signals: list[dict[str, Any]],
    rounds: list[dict[str, Any]],
) -> dict[str, Any]:
    """Correlate `audit_signals` with `audit_rounds` and compute the 4 audit tables."""
    rounds_by_id: dict[str, dict[str, Any]] = {}
    for r in rounds:
        rid = r.get("round_id") or r.get("market_slug")
        if rid:
            rounds_by_id[str(rid)] = r

    strategies = sorted({str(s.get("strategy", "")) for s in signals if s.get("strategy")})

    # Table 1: Filled vs Ghost + UNFILLED_SLIPPED counterfactuals + attempt_index split
    statuses = ("FILLED", "UNFILLED_SLIPPED", "REJECTED_KNIFE", "REJECTED_REVERSAL")
    table1_by_strategy: dict[str, dict[str, Any]] = {}
    attempt_split: dict[str, dict[str, dict[str, Any]]] = {}

    for strat in strategies:
        strat_sigs = [s for s in signals if s.get("strategy") == strat]
        status_map: dict[str, Any] = {}
        for st in statuses:
            rows: list[tuple[bool, float, float]] = []
            for s in strat_sigs:
                if s.get("status") != st:
                    continue
                rid = str(s.get("round_id") or s.get("market_slug") or "")
                rnd = rounds_by_id.get(rid)
                if not rnd or not rnd.get("polymarket_winner"):
                    continue
                winner = str(rnd["polymarket_winner"])
                side = str(s.get("side", ""))
                shares = float(s.get("intended_shares") or 0.0)
                if shares <= 0:
                    continue
                if st == "FILLED":
                    px = float(s.get("fill_price") or s.get("signal_ask") or 0.0)
                    fee = float(s.get("fee_usd") if s.get("fee_usd") is not None else calc_audit_fee_usd(shares, px))
                else:
                    px = s.get("signal_ask")
                    if px is None:
                        continue
                    px = float(px)
                    fee = calc_audit_fee_usd(shares, px)
                if px <= 0:
                    continue
                rows.append(_pnl_for_trade(side, winner, px, shares, fee))
            status_map[st] = _summarize_trades(rows)

        # UNFILLED_SLIPPED dual counterfactuals
        hypo_sig_rows: list[tuple[bool, float, float]] = []
        hypo_post_rows: list[tuple[bool, float, float]] = []
        for s in strat_sigs:
            if s.get("status") != "UNFILLED_SLIPPED":
                continue
            rid = str(s.get("round_id") or s.get("market_slug") or "")
            rnd = rounds_by_id.get(rid)
            if not rnd or not rnd.get("polymarket_winner"):
                continue
            winner = str(rnd["polymarket_winner"])
            side = str(s.get("side", ""))
            shares = float(s.get("intended_shares") or 0.0)
            if shares <= 0:
                continue
            sig_ask = s.get("signal_ask")
            if sig_ask is not None and float(sig_ask) > 0:
                px1 = float(sig_ask)
                hypo_sig_rows.append(_pnl_for_trade(side, winner, px1, shares, calc_audit_fee_usd(shares, px1)))
            post_ask = s.get("post_delay_ask")
            if post_ask is not None and float(post_ask) > 0:
                px2 = min(0.99, float(post_ask) + 0.01)
                hypo_post_rows.append(_pnl_for_trade(side, winner, px2, shares, calc_audit_fee_usd(shares, px2)))

        status_map["hypo_at_signal_ask"] = _summarize_trades(hypo_sig_rows)
        status_map["hypo_at_post_delay_ask"] = _summarize_trades(hypo_post_rows)
        table1_by_strategy[strat] = status_map

        # attempt_index == 1 vs >= 2 (on FILLED trades)
        first_rows: list[tuple[bool, float, float]] = []
        retry_rows: list[tuple[bool, float, float]] = []
        for s in strat_sigs:
            if s.get("status") != "FILLED":
                continue
            rid = str(s.get("round_id") or s.get("market_slug") or "")
            rnd = rounds_by_id.get(rid)
            if not rnd or not rnd.get("polymarket_winner"):
                continue
            winner = str(rnd["polymarket_winner"])
            side = str(s.get("side", ""))
            shares = float(s.get("intended_shares") or 0.0)
            px = float(s.get("fill_price") or s.get("signal_ask") or 0.0)
            if shares <= 0 or px <= 0:
                continue
            fee = float(s.get("fee_usd") if s.get("fee_usd") is not None else calc_audit_fee_usd(shares, px))
            item = _pnl_for_trade(side, winner, px, shares, fee)
            if int(s.get("attempt_index") or 1) == 1:
                first_rows.append(item)
            else:
                retry_rows.append(item)
        attempt_split[strat] = {
            "attempt_1": _summarize_trades(first_rows),
            "attempt_retry": _summarize_trades(retry_rows),
        }

    # Table 2: Oracle Basis & Mismatch
    resolved_rounds = [r for r in rounds_by_id.values() if r.get("polymarket_winner")]
    mismatched_rounds = [r for r in resolved_rounds if bool(r.get("direction_mismatch"))]
    mismatch_margins = sorted(
        float(r["internal_margin_bps"])
        for r in mismatched_rounds
        if r.get("internal_margin_bps") is not None
    )
    mismatch_slugs = {str(r.get("round_id") or r.get("market_slug")) for r in mismatched_rounds}

    flipped_win_to_loss = 0
    flipped_loss_to_win = 0
    for s in signals:
        if s.get("status") != "FILLED":
            continue
        rid = str(s.get("round_id") or s.get("market_slug") or "")
        if rid not in mismatch_slugs:
            continue
        rnd = rounds_by_id[rid]
        side = str(s.get("side", ""))
        internal_w = str(rnd.get("internal_predicted_winner") or "")
        poly_w = str(rnd.get("polymarket_winner") or "")
        if side == internal_w and side != poly_w:
            flipped_win_to_loss += 1
        elif side != internal_w and side == poly_w:
            flipped_loss_to_win += 1

    basis_vals = [float(r["basis_usd"]) for r in resolved_rounds if r.get("basis_usd") is not None]
    basis_stats: dict[str, Any] | None = None
    if basis_vals:
        s_vals = sorted(basis_vals)
        p95_idx = min(len(s_vals) - 1, max(0, int(math.ceil(0.95 * len(s_vals)) - 1)))
        basis_stats = {
            "count": len(s_vals),
            "mean": statistics.mean(s_vals),
            "std": statistics.pstdev(s_vals) if len(s_vals) > 1 else 0.0,
            "p95": s_vals[p95_idx],
            "max": max(s_vals),
        }

    oracle_stats = {
        "total_rounds": len(resolved_rounds),
        "mismatch_count": len(mismatched_rounds),
        "mismatch_rate": (len(mismatched_rounds) / len(resolved_rounds)) if resolved_rounds else 0.0,
        "margin_bps_min": mismatch_margins[0] if mismatch_margins else None,
        "margin_bps_median": statistics.median(mismatch_margins) if mismatch_margins else None,
        "margin_bps_max": mismatch_margins[-1] if mismatch_margins else None,
        "flipped_win_to_loss": flipped_win_to_loss,
        "flipped_loss_to_win": flipped_loss_to_win,
        "basis_usd": basis_stats,
    }

    # Table 3: Time-Bucket Breakdown
    buckets_order = ("0-60s", "60-120s", "120-180s", "180-240s", "240-300s")
    time_buckets: dict[str, dict[str, Any]] = {}
    for strat in strategies:
        bmap: dict[str, Any] = {}
        for b in buckets_order:
            b_rows: list[tuple[bool, float, float]] = []
            p_hats: list[float] = []
            for s in signals:
                if s.get("strategy") != strat or s.get("status") != "FILLED":
                    continue
                if s.get("time_bucket") != b:
                    continue
                rid = str(s.get("round_id") or s.get("market_slug") or "")
                rnd = rounds_by_id.get(rid)
                if not rnd or not rnd.get("polymarket_winner"):
                    continue
                winner = str(rnd["polymarket_winner"])
                side = str(s.get("side", ""))
                shares = float(s.get("intended_shares") or 0.0)
                px = float(s.get("fill_price") or s.get("signal_ask") or 0.0)
                if shares <= 0 or px <= 0:
                    continue
                fee = float(s.get("fee_usd") if s.get("fee_usd") is not None else calc_audit_fee_usd(shares, px))
                b_rows.append(_pnl_for_trade(side, winner, px, shares, fee))
                if s.get("p_hat") is not None:
                    p_hats.append(float(s["p_hat"]))
            summary = _summarize_trades(b_rows)
            summary["avg_p_hat"] = (sum(p_hats) / len(p_hats)) if p_hats else None
            bmap[b] = summary
        time_buckets[strat] = bmap

    # Table 4: Calibration Drift
    calibration: dict[str, dict[str, Any]] = {}
    for strat in strategies:
        items: list[tuple[bool, float]] = []
        filled_sigs = [
            s for s in signals
            if s.get("strategy") == strat and s.get("status") == "FILLED"
        ]
        filled_sigs.sort(key=lambda x: int(x.get("event_ts_ms") or 0))
        for s in filled_sigs:
            rid = str(s.get("round_id") or s.get("market_slug") or "")
            rnd = rounds_by_id.get(rid)
            if not rnd or not rnd.get("polymarket_winner") or s.get("p_hat") is None:
                continue
            won = str(s.get("side", "")) == str(rnd["polymarket_winner"])
            items.append((won, float(s["p_hat"])))
        calibration[strat] = {
            "overall": _calibration_stats(items),
            "last_50": _calibration_stats(items[-50:]),
        }

    return {
        "strategies": strategies,
        "table1_execution": table1_by_strategy,
        "table1_attempt_split": attempt_split,
        "table2_oracle": oracle_stats,
        "table3_time_buckets": time_buckets,
        "table4_calibration": calibration,
    }


def compute_calibration_bins(
    signals: list[dict[str, Any]],
    rounds: list[dict[str, Any]],
    bin_width: float = 0.05,
) -> dict[str, Any]:
    """Compute 5%-bin predicted-vs-actual calibration and ghost-order summary for the Web UI."""
    rounds_by_id: dict[str, dict[str, Any]] = {}
    for r in rounds:
        rid = r.get("round_id") or r.get("market_slug")
        if rid:
            rounds_by_id[str(rid)] = r

    status_counts: dict[str, int] = defaultdict(int)
    all_items: list[tuple[bool, float]] = []
    bins_map: dict[int, list[tuple[bool, float]]] = defaultdict(list)

    for s in signals:
        st = str(s.get("status") or "")
        if st:
            status_counts[st] += 1
        if st != "FILLED" or s.get("p_hat") is None:
            continue
        rid = str(s.get("round_id") or s.get("market_slug") or "")
        rnd = rounds_by_id.get(rid)
        if not rnd or not rnd.get("polymarket_winner"):
            continue
        p_hat = max(0.0, min(0.9999, float(s["p_hat"])))
        won = str(s.get("side", "")) == str(rnd["polymarket_winner"])
        all_items.append((won, p_hat))
        b_idx = int((p_hat + 1e-9) / bin_width)
        bins_map[b_idx].append((won, p_hat))

    step_pct = int(round(bin_width * 100))
    buckets: list[dict[str, Any]] = []
    for b_idx in sorted(bins_map):
        items = bins_map[b_idx]
        lo = b_idx * step_pct
        hi = lo + step_pct
        avg_p = sum(p for _, p in items) / len(items)
        actual_wr = sum(1.0 if y else 0.0 for y, _ in items) / len(items)
        buckets.append(
            {
                "bucket": f"{lo}-{hi}%",
                "count": len(items),
                "avg_p_hat": round(avg_p, 4),
                "actual_win_rate": round(actual_wr, 4),
                "drift": round(actual_wr - avg_p, 4),
            }
        )

    summary = _calibration_stats(all_items)
    return {
        "buckets": buckets,
        "summary": {
            "total_filled": summary["count"],
            "actual_win_rate": round(summary["actual_win_rate"], 4) if summary["actual_win_rate"] is not None else None,
            "avg_p_hat": round(summary["avg_p_hat"], 4) if summary["avg_p_hat"] is not None else None,
            "drift": round(summary["drift"], 4) if summary["drift"] is not None else None,
            "brier": round(summary["brier"], 4) if summary["brier"] is not None else None,
            "log_loss": round(summary["log_loss"], 4) if summary["log_loss"] is not None else None,
        },
        "status_counts": {
            "FILLED": status_counts.get("FILLED", 0),
            "UNFILLED_SLIPPED": status_counts.get("UNFILLED_SLIPPED", 0),
            "REJECTED_KNIFE": status_counts.get("REJECTED_KNIFE", 0),
            "REJECTED_REVERSAL": status_counts.get("REJECTED_REVERSAL", 0),
            "REJECTED_OTHER": status_counts.get("REJECTED_OTHER", 0),
        },
    }


def _fmt_pct(val: float | None) -> str:
    return "-" if val is None else f"{val * 100:.1f}%"


def _fmt_num(val: float | None, fmt: str = ".3f") -> str:
    if val is None:
        return "-"
    if math.isinf(val):
        return "inf"
    return format(val, fmt)


def format_audit_markdown(report: dict[str, Any]) -> str:
    """Render the 4-table audit report as clean Markdown."""
    lines: list[str] = ["# Polymarket BTC 5m Audit Report", ""]
    strategies: list[str] = report.get("strategies", [])

    # Table 1
    lines.append("## 1. 成交單 vs. 幽靈單（成交逆向選擇診斷）")
    lines.append("")
    lines.append("| Strategy | Status / Counterfactual | Count | Win% | Avg Price | Net PnL | PF |")
    lines.append("|---|---|---:|---:|---:|---:|---:|")
    t1 = report.get("table1_execution", {})
    for strat in strategies:
        smap = t1.get(strat, {})
        for key in (
            "FILLED",
            "UNFILLED_SLIPPED",
            "hypo_at_signal_ask",
            "hypo_at_post_delay_ask",
            "REJECTED_KNIFE",
            "REJECTED_REVERSAL",
        ):
            st = smap.get(key, {})
            lines.append(
                f"| {strat} | {key} | {st.get('count', 0)} | {_fmt_pct(st.get('win_rate'))} "
                f"| {_fmt_num(st.get('avg_price'), '.3f')} | {_fmt_num(st.get('net_pnl'), '+.2f')} "
                f"| {_fmt_num(st.get('pf'), '.2f')} |"
            )

    lines.append("")
    lines.append("### 首次嘗試 (`attempt_index == 1`) vs. 重試單 (`attempt_index >= 2`)")
    lines.append("")
    lines.append("| Strategy | Attempt | Count | Win% | Net PnL | PF |")
    lines.append("|---|---|---:|---:|---:|---:|")
    split = report.get("table1_attempt_split", {})
    for strat in strategies:
        for key, label in (("attempt_1", "attempt_index == 1"), ("attempt_retry", "attempt_index >= 2")):
            st = split.get(strat, {}).get(key, {})
            lines.append(
                f"| {strat} | {label} | {st.get('count', 0)} | {_fmt_pct(st.get('win_rate'))} "
                f"| {_fmt_num(st.get('net_pnl'), '+.2f')} | {_fmt_num(st.get('pf'), '.2f')} |"
            )

    # Table 2
    lines.append("")
    lines.append("## 2. 預言機基差與翻盤率統計")
    lines.append("")
    t2 = report.get("table2_oracle", {})
    lines.append(f"- Resolved Rounds: **{t2.get('total_rounds', 0)}**")
    lines.append(
        f"- Direction Mismatch: **{t2.get('mismatch_count', 0)}** "
        f"({_fmt_pct(t2.get('mismatch_rate'))})"
    )
    lines.append(
        f"- Mismatch `internal_margin_bps` (min / median / max): "
        f"{_fmt_num(t2.get('margin_bps_min'), '.2f')} / "
        f"{_fmt_num(t2.get('margin_bps_median'), '.2f')} / "
        f"{_fmt_num(t2.get('margin_bps_max'), '.2f')}"
    )
    lines.append(
        f"- Flipped `FILLED` trades: Win->Loss **{t2.get('flipped_win_to_loss', 0)}**, "
        f"Loss->Win **{t2.get('flipped_loss_to_win', 0)}**"
    )
    basis = t2.get("basis_usd")
    if basis:
        lines.append(
            f"- `basis_usd` (n={basis['count']}): Mean={basis['mean']:+.2f}, "
            f"Std={basis['std']:.2f}, P95={basis['p95']:.2f}, Max={basis['max']:.2f}"
        )
    else:
        lines.append("- `basis_usd`: `null` (Gamma API does not expose Chainlink final price)")

    # Table 3
    lines.append("")
    lines.append("## 3. 進場秒數區間表現（Time-Bucket Breakdown）")
    lines.append("")
    lines.append("| Strategy | Time Bucket | Fills | Win% | Avg p_hat | Avg Price | Net PnL | PF |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
    t3 = report.get("table3_time_buckets", {})
    for strat in strategies:
        for b in ("60-120s", "120-180s", "180-240s", "240-300s", "0-60s"):
            st = t3.get(strat, {}).get(b, {})
            if b == "0-60s" and st.get("count", 0) == 0:
                continue
            lines.append(
                f"| {strat} | {b} | {st.get('count', 0)} | {_fmt_pct(st.get('win_rate'))} "
                f"| {_fmt_pct(st.get('avg_p_hat'))} | {_fmt_num(st.get('avg_price'), '.3f')} "
                f"| {_fmt_num(st.get('net_pnl'), '+.2f')} | {_fmt_num(st.get('pf'), '.2f')} |"
            )

    # Table 4
    lines.append("")
    lines.append("## 4. 校準漂移檢查（Calibration Drift）")
    lines.append("")
    lines.append("| Strategy | Window | Fills | Actual Win% | Avg p_hat | Drift (Win% - p_hat) | Brier | Log-Loss |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|")
    t4 = report.get("table4_calibration", {})
    for strat in strategies:
        for wkey, wlabel in (("overall", "Overall"), ("last_50", "Last 50")):
            c = t4.get(strat, {}).get(wkey, {})
            drift = c.get("drift")
            drift_str = "-" if drift is None else f"{drift * 100:+.1f}%"
            lines.append(
                f"| {strat} | {wlabel} | {c.get('count', 0)} | {_fmt_pct(c.get('actual_win_rate'))} "
                f"| {_fmt_pct(c.get('avg_p_hat'))} | {drift_str} "
                f"| {_fmt_num(c.get('brier'), '.4f')} | {_fmt_num(c.get('log_loss'), '.4f')} |"
            )

    return "\n".join(lines) + "\n"
