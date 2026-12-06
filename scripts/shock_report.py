#!/usr/bin/env python3
"""Offline Shock Playbook report generator for Polymarket BTC 5m."""

from __future__ import annotations

import argparse
import json

from poly_btc5m.shocks import compute_shock_report, format_shock_markdown, load_shock_jsonl


def main() -> int:
    parser = argparse.ArgumentParser(description="Polymarket BTC 5m Shock Playbook Reporter")
    parser.add_argument("--input", default="logs/shock_events.jsonl", help="Live shock JSONL path")
    parser.add_argument("--format", choices=("md", "json"), default="md", help="Output format")
    args = parser.parse_args()

    events = load_shock_jsonl(args.input)
    report = compute_shock_report(events)
    if args.format == "json":
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(format_shock_markdown(report, title="BTC 5m Live Shock Playbook"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
