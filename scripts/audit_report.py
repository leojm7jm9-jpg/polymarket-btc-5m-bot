#!/usr/bin/env python3
"""One-click offline audit report generator for Polymarket BTC 5m JSONL logs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from poly_btc5m.audit import compute_audit_report, format_audit_markdown, load_jsonl


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Polymarket BTC 5m offline audit report.")
    parser.add_argument("--signals", default="logs/audit_signals.jsonl", help="Path to audit_signals.jsonl")
    parser.add_argument("--rounds", default="logs/audit_rounds.jsonl", help="Path to audit_rounds.jsonl")
    parser.add_argument("--format", choices=("md", "json"), default="md", help="Output format")
    parser.add_argument("--output", default=None, help="Optional output file path")
    args = parser.parse_args()

    signals = load_jsonl(args.signals)
    rounds = load_jsonl(args.rounds)
    report = compute_audit_report(signals, rounds)

    if args.format == "json":
        rendered = json.dumps(report, indent=2, ensure_ascii=False)
    else:
        rendered = format_audit_markdown(report)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="" if rendered.endswith("\n") else "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
