#!/usr/bin/env python3
"""Create or update the ledger from unsold rows in the exchange CSVs.

Sold rows in the CSVs are already filed and are ignored. A ledger left over
from the git-history import is replaced.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

import ledger  # noqa: E402


def main() -> None:
    rows = ledger.load_import_rows()
    ignored = sum(1 for row in rows if row.completely_sold)
    replaced = False
    if ledger.DB_PATH.exists() and not ledger.ledger_ready():
        ledger.DB_PATH.unlink()
        replaced = True

    fresh = not ledger.DB_PATH.exists()
    with ledger.open_db() as conn:
        ledger.init_db(conn)
        inserted, matched = ledger.upsert_imports(conn, rows)
        total = conn.execute("SELECT COUNT(*) AS n FROM lots").fetchone()["n"]
        disposals = conn.execute("SELECT COUNT(*) AS n FROM disposals").fetchone()["n"]

    if fresh or replaced:
        print(
            f"Started a new ledger with {inserted} open lots. "
            f"Ignored {ignored} sold import rows."
        )
    else:
        print(f"Inserted {inserted} lots, matched {matched} already in the ledger ({total} total).")
    if disposals:
        print(f"{disposals} sales are recorded in this ledger.")


if __name__ == "__main__":
    try:
        main()
    except ledger.LedgerError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
