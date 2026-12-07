#!/usr/bin/env python3
"""Create or update the ledger from unsold rows in the exchange CSVs.

Sold rows in the CSVs are already filed and are ignored. An existing ledger
whose schema does not match the current version is never silently deleted:
the build refuses unless --replace is passed, which moves the old ledger to
a timestamped backup before rebuilding.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

import ledger  # noqa: E402


def _existing_counts(conn: sqlite3.Connection) -> tuple[int | None, int | None]:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    lots = None
    disposals = None
    if "lots" in tables:
        lots = int(conn.execute("SELECT COUNT(*) FROM lots").fetchone()[0])
    if "disposals" in tables:
        disposals = int(conn.execute("SELECT COUNT(*) FROM disposals").fetchone()[0])
    return lots, disposals


def _backup_db(db_path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = db_path.with_name(f"{db_path.name}.bak-{stamp}")
    counter = 1
    while candidate.exists():
        candidate = db_path.with_name(f"{db_path.name}.bak-{stamp}-{counter}")
        counter += 1
    db_path.rename(candidate)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            sidecar.rename(Path(f"{candidate}{suffix}"))
    return candidate


def _prepare_existing_db(*, replace: bool) -> Path | None:
    if not ledger.DB_PATH.exists():
        return None
    try:
        with ledger.open_db() as conn:
            issues = ledger.schema_issues(conn)
            if not issues:
                return None
            lot_count, disposal_count = _existing_counts(conn)
    except sqlite3.DatabaseError as exc:
        raise ledger.LedgerError(
            f"Cannot inspect existing ledger {ledger.DB_PATH}: {exc}. "
            "Refusing to modify or replace it."
        ) from exc

    if not replace:
        details = "; ".join(issues)
        contents: list[str] = []
        if disposal_count is not None:
            contents.append(f"{disposal_count} recorded sales")
        if lot_count is not None:
            contents.append(f"{lot_count} lots")
        summary = f" ({', '.join(contents)})" if contents else ""
        raise ledger.LedgerError(
            f"Existing ledger {ledger.DB_PATH}{summary} has an incompatible schema: {details}. "
            "Existing ledger was left untouched. Back it up or run "
            "`python3 scripts/build_ledger.py --replace` to move it to a backup and rebuild."
        )

    return _backup_db(ledger.DB_PATH)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Create or update the ledger from unsold exchange CSVs."
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Move a schema-mismatched ledger to a timestamped backup and rebuild.",
    )
    args = parser.parse_args([] if argv is None else argv)

    rows = ledger.load_import_rows()
    ignored = sum(1 for row in rows if row.completely_sold)
    backup_path = _prepare_existing_db(replace=args.replace)

    fresh = not ledger.DB_PATH.exists()
    with ledger.open_db() as conn:
        ledger.init_db(conn)
        inserted, matched = ledger.upsert_imports(conn, rows)
        total = conn.execute("SELECT COUNT(*) AS n FROM lots").fetchone()["n"]
        disposals = conn.execute("SELECT COUNT(*) AS n FROM disposals").fetchone()["n"]

    if backup_path is not None:
        print(f"Backed up incompatible ledger to {backup_path}.")
    if fresh:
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
        main(sys.argv[1:])
    except ledger.LedgerError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
