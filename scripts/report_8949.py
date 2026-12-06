#!/usr/bin/env python3
"""Print Form 8949 Part I and Part II for one tax year from the ledger."""

from __future__ import annotations

import argparse
import csv
import sys
from decimal import Decimal
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

import ledger  # noqa: E402


def print_section(title: str, rows: list[ledger.FormRow]) -> None:
    print(f"\n{'-' * 70}")
    print(f"  {title}")
    print(f"{'-' * 70}")
    if not rows:
        print("  No transactions in this category.\n")
        return
    print()
    writer = csv.DictWriter(sys.stdout, fieldnames=ledger.FORM_FIELDS)
    writer.writeheader()
    writer.writerows(row.as_csv() for row in rows)
    print()


def print_bucket(label: str, rows: list[ledger.FormRow]) -> tuple[Decimal, Decimal, Decimal]:
    proceeds = sum((row.proceeds for row in rows), Decimal(0))
    basis = sum((row.cost_basis for row in rows), Decimal(0))
    gain = sum((row.gain for row in rows), Decimal(0))
    print(f"  {label}:")
    print(f"    Rows:             {len(rows)}")
    print(f"    Total Proceeds:   {ledger.dollar_str(proceeds)}")
    print(f"    Total Cost Basis: {ledger.dollar_str(basis)}")
    print(f"    Net Gain/(Loss):  {ledger.dollar_str(gain)}")
    return proceeds, basis, gain


def main() -> None:
    parser = argparse.ArgumentParser(description="Print Form 8949 rows for a tax year.")
    parser.add_argument("--year", type=int, required=True)
    args = parser.parse_args()
    if not ledger.DB_PATH.exists():
        print("ERROR: No ledger. Run `make build` first.", file=sys.stderr)
        sys.exit(1)

    with ledger.open_db() as conn:
        rows = ledger.form_8949_rows(conn, year=args.year)

    short_term = [row for row in rows if not row.long_term]
    long_term = [row for row in rows if row.long_term]
    print("=" * 70)
    print(f"  Cryptocurrency Capital Gains — {args.year}")
    print("  (IRS Form 8949 Part I & Part II)")
    print("=" * 70)
    print_section(f"FORM 8949 PART I — SHORT-TERM (HELD <= 1 YEAR) — {args.year}", short_term)
    print_section(f"FORM 8949 PART II — LONG-TERM (HELD > 1 YEAR) — {args.year}", long_term)
    print("=" * 70)
    print("  TAX SUMMARY")
    print("=" * 70)
    short_proceeds, short_basis, short_gain = print_bucket("SHORT-TERM (PART I)", short_term)
    print()
    long_proceeds, long_basis, long_gain = print_bucket("LONG-TERM (PART II)", long_term)
    print("-" * 70)
    print("  TOTAL CONSOLIDATED:")
    print(f"    Total Rows:        {len(rows)}")
    print(f"    Total Proceeds:    {ledger.dollar_str(short_proceeds + long_proceeds)}")
    print(f"    Total Cost Basis:  {ledger.dollar_str(short_basis + long_basis)}")
    print(f"    Total Gain/(Loss): {ledger.dollar_str(short_gain + long_gain)}")
    print("=" * 70)


if __name__ == "__main__":
    main()
