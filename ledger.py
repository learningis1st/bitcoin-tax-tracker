"""SQLite lot ledger.

Quantities and dollar amounts are stored as exact decimal text. Arithmetic
stays in Decimal. SQLite would otherwise coerce subtraction to float, and
these CSVs have quantities below one satoshi and cost bases past one cent.
"""

from __future__ import annotations

import csv
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
DB_PATH = REPO_DIR / "data" / "ledger.sqlite"
IMPORTS_DIR = REPO_DIR / "data" / "imports"

SATOSHI = Decimal("1e-8")
TOL = SATOSHI
# Smaller than one satoshi. Import matching uses TOL; sale math must not treat
# a one-sat sale as zero or swallow a one-sat remainder.
QTY_DUST = Decimal("1e-12")
CENT = Decimal("0.01")
EXPECTED_TABLES = {
    "lots": {"id", "acquired_on", "venue", "quantity", "cost_basis", "source_ref"},
    "disposals": {"id", "sold_on", "sold_at", "venue", "proceeds", "fees", "notes"},
    "allocations": {"disposal_id", "lot_id", "quantity", "cost_basis"},
}

EXCHANGE_MAP = {
    "cash-app": "Cash App",
    "coinbase": "Coinbase",
    "ftx-us": "FTX US",
    "gemini": "Gemini",
    "paypal": "PayPal",
    "strike": "Strike",
}

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS lots (
    id INTEGER PRIMARY KEY,
    acquired_on TEXT NOT NULL,
    venue TEXT NOT NULL,
    quantity TEXT NOT NULL,
    cost_basis TEXT NOT NULL,
    source_ref TEXT,
    UNIQUE (source_ref)
);

CREATE TABLE IF NOT EXISTS disposals (
    id INTEGER PRIMARY KEY,
    sold_on TEXT NOT NULL,
    sold_at TEXT NOT NULL,
    venue TEXT NOT NULL,
    proceeds TEXT NOT NULL,
    fees TEXT NOT NULL DEFAULT '0',
    notes TEXT
);

CREATE TABLE IF NOT EXISTS allocations (
    disposal_id INTEGER NOT NULL REFERENCES disposals(id),
    lot_id INTEGER NOT NULL REFERENCES lots(id),
    quantity TEXT NOT NULL,
    cost_basis TEXT NOT NULL,
    PRIMARY KEY (disposal_id, lot_id)
);

CREATE INDEX IF NOT EXISTS allocations_lot ON allocations(lot_id);
"""


class LedgerError(Exception):
    """A sale or import that would break the ledger."""


def D(value: object) -> Decimal:
    """Parse a CSV or database number without going through float."""
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value).strip().replace(",", ""))


def dec_str(value: Decimal) -> str:
    """Canonical decimal text. Avoids scientific notation for dust."""
    return format(value, "f")


def money_str(value: Decimal) -> str:
    """IRS-style dollars and cents, half-up, with thousands separators."""
    quantized = value.quantize(CENT, rounding=ROUND_HALF_UP)
    if quantized == 0:
        quantized = Decimal("0.00")
    return f"{quantized:,.2f}"


def dollar_str(value: Decimal, *, signed: bool = False) -> str:
    """Format dollars with any sign left of the dollar sign: -$12.34 or +$12.34."""
    text = money_str(value)
    if text.startswith("-"):
        return f"-${text[1:]}"
    return f"+${text}" if signed else f"${text}"


def qty_str(value: Decimal) -> str:
    """Quantity text used in a Form 8949 description."""
    text = dec_str(value)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def mmddyyyy(iso_date: str) -> str:
    return datetime.strptime(iso_date, "%Y-%m-%d").strftime("%m/%d/%Y")


def add_one_year(dt: datetime) -> datetime:
    """One calendar year later. Feb 29 lands on Feb 28."""
    try:
        return dt.replace(year=dt.year + 1)
    except ValueError:
        return dt.replace(year=dt.year + 1, day=28)


def is_long_term(acquired_on: str, sold_at: datetime) -> bool:
    """Long-term when the sale date is after the one-year anniversary.

    The holding period starts the day after acquisition and includes the
    sale date, so a sale on the anniversary has been held for one year and
    is short-term. The time of day is ignored.
    """
    acquired = datetime.strptime(acquired_on, "%Y-%m-%d")
    return sold_at.date() > add_one_year(acquired).date()


def parse_sold_at(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")


def connect(path: Path | None = None) -> sqlite3.Connection:
    if path is None:
        path = DB_PATH
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.isolation_level = "DEFERRED"
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def open_db(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection and guarantee it is closed on exit."""
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@dataclass(frozen=True)
class ImportRow:
    acquired_on: str
    venue: str
    quantity: Decimal
    cost_basis: Decimal
    source_ref: str | None
    completely_sold: bool


@dataclass(frozen=True)
class Lot:
    id: int
    acquired_on: str
    venue: str
    quantity: Decimal
    cost_basis: Decimal
    source_ref: str | None

@dataclass(frozen=True)
class AllocationDraft:
    lot_id: int
    quantity: Decimal
    cost_basis: Decimal


def _header_index(header: list[str], *names: str) -> int | None:
    folded = {cell.strip().lower(): i for i, cell in enumerate(header)}
    for name in names:
        if name.lower() in folded:
            return folded[name.lower()]
    return None


def parse_import_text(text: str, venue: str, source: str) -> list[ImportRow]:
    """Parse one exchange CSV. `source` is only used in errors."""
    text = text.removeprefix("\ufeff")
    reader = csv.reader(text.splitlines())
    try:
        header = next(reader)
    except StopIteration:
        return []
    if not header or not any(cell.strip() for cell in header):
        return []
    header[0] = header[0].lstrip("\ufeff")

    tx_i = _header_index(header, "Transaction ID")
    date_i = _header_index(header, "Date & time", "acquisition_date", "date_acquired")
    qty_i = _header_index(
        header,
        "Quantity Acquired (Bought, Received, etc)",
        "quantity",
        "amount_units",
        "amount",
    )
    basis_i = _header_index(
        header,
        "Cost Basis (incl. fees and/or spread) (USD)",
        "cost_basis",
    )
    sold_i = _header_index(header, "Completely Sold", "completely_sold")
    asset_i = _header_index(header, "Asset Acquired", "Asset name")
    if date_i is None or qty_i is None or basis_i is None:
        raise LedgerError(f"{source} is not an acquisition CSV (header: {header})")

    rows: list[ImportRow] = []
    for line_no, row in enumerate(reader, start=2):
        if not row or not any(cell.strip() for cell in row):
            continue
        try:
            if asset_i is not None and row[asset_i].strip() not in ("", "BTC"):
                continue
            acquired = row[date_i].strip().split("T")[0]
            quantity = D(row[qty_i])
            basis = D(row[basis_i])
        except (IndexError, ArithmeticError) as exc:
            raise LedgerError(f"{source}:{line_no}: {exc}") from exc
        # Require YYYY-MM-DD. A 10-character check rejects compact ISO dates like "20240101".
        try:
            if len(acquired) != 10 or acquired[4] != "-" or acquired[7] != "-":
                raise ValueError(acquired)
            date.fromisoformat(acquired)
        except ValueError as exc:
            raise LedgerError(f"{source}:{line_no}: bad date {acquired!r}") from exc
        if not quantity.is_finite() or quantity <= 0:
            raise LedgerError(f"{source}:{line_no}: quantity must be positive, got {quantity}")
        if not basis.is_finite() or basis < 0:
            raise LedgerError(f"{source}:{line_no}: cost basis must be non-negative, got {basis}")
        source_ref = row[tx_i].strip() if tx_i is not None and tx_i < len(row) else ""
        sold = False
        if sold_i is not None and sold_i < len(row):
            sold = row[sold_i].strip().lower() == "yes"
        if not sold and quantity < SATOSHI:
            raise LedgerError(
                f"{source}:{line_no}: open lot quantity must be at least 1 satoshi ({SATOSHI}), got {quantity}"
            )
        rows.append(
            ImportRow(
                acquired_on=acquired,
                venue=venue,
                quantity=quantity,
                cost_basis=basis,
                source_ref=source_ref or None,
                completely_sold=sold,
            )
        )
    return rows


def load_import_rows(imports_dir: Path | None = None) -> list[ImportRow]:
    if imports_dir is None:
        imports_dir = IMPORTS_DIR
    rows: list[ImportRow] = []
    for path in sorted(imports_dir.glob("*.csv")):
        venue = EXCHANGE_MAP.get(path.stem.lower(), path.stem.replace("-", " "))
        rows.extend(parse_import_text(path.read_text(encoding="utf-8-sig"), venue, str(path)))
    return rows


def insert_lot(conn: sqlite3.Connection, row: ImportRow) -> int:
    if not row.quantity.is_finite() or row.quantity < SATOSHI:
        raise LedgerError(
            f"lot quantity must be at least 1 satoshi ({SATOSHI}), got {row.quantity}"
        )
    if not row.cost_basis.is_finite() or row.cost_basis < 0:
        raise LedgerError(f"cost basis must be non-negative, got {row.cost_basis}")
    cur = conn.execute(
        """
        INSERT INTO lots (acquired_on, venue, quantity, cost_basis, source_ref)
        VALUES (?, ?, ?, ?, ?)
        """,
        (row.acquired_on, row.venue, dec_str(row.quantity), dec_str(row.cost_basis), row.source_ref),
    )
    return int(cur.lastrowid)


def _lot_state(conn: sqlite3.Connection, lot_id: int) -> tuple[str, Decimal, Decimal]:
    lot = conn.execute(
        "SELECT acquired_on, quantity, cost_basis FROM lots WHERE id = ?", (lot_id,)
    ).fetchone()
    if lot is None:
        raise LedgerError(f"lot {lot_id} does not exist")
    allocs = conn.execute(
        "SELECT quantity, cost_basis FROM allocations WHERE lot_id = ?", (lot_id,)
    ).fetchall()
    quantity = D(lot["quantity"]) - sum((D(a["quantity"]) for a in allocs), Decimal(0))
    basis = D(lot["cost_basis"]) - sum((D(a["cost_basis"]) for a in allocs), Decimal(0))
    return str(lot["acquired_on"]), quantity, basis


def insert_disposal(
    conn: sqlite3.Connection,
    *,
    sold_on: str,
    sold_at: str,
    venue: str,
    proceeds: Decimal,
    allocations: list[AllocationDraft],
    notes: str | None = None,
) -> int:
    """Write one sale and its lot allocations. Rolls back on any error."""
    if not allocations:
        raise LedgerError("a disposal needs at least one lot")
    if not proceeds.is_finite() or proceeds <= 0:
        raise LedgerError("proceeds must be positive")
    if len({a.lot_id for a in allocations}) != len(allocations):
        raise LedgerError("a lot can only appear once on a disposal")
    try:
        sold_day = datetime.strptime(sold_on, "%Y-%m-%d").date()
        sold_at_dt = parse_sold_at(sold_at)
    except ValueError as exc:
        raise LedgerError(f"invalid sale date/time: {exc}") from exc
    if sold_at_dt.date() != sold_day:
        raise LedgerError(f"sold_on ({sold_on}) does not match sold_at ({sold_at})")

    with conn:
        cur = conn.execute(
            """
            INSERT INTO disposals
                (sold_on, sold_at, venue, proceeds, fees, notes)
            VALUES (?, ?, ?, ?, '0', ?)
            """,
            (sold_on, sold_at, venue, dec_str(proceeds), notes),
        )
        disposal_id = int(cur.lastrowid)
        for draft in allocations:
            acquired_on, remaining_qty, remaining_basis = _lot_state(conn, draft.lot_id)
            acquired_day = datetime.strptime(acquired_on, "%Y-%m-%d").date()
            if sold_day < acquired_day:
                raise LedgerError(
                    f"lot {draft.lot_id}: sale date {sold_on} is before acquisition date {acquired_on}"
                )
            quantity = draft.quantity
            basis = draft.cost_basis
            if not quantity.is_finite() or quantity <= 0:
                raise LedgerError(f"lot {draft.lot_id}: allocation quantity must be positive")
            if not basis.is_finite() or basis < 0:
                raise LedgerError(f"lot {draft.lot_id}: allocation cost basis must be non-negative")
            if remaining_qty <= QTY_DUST:
                raise LedgerError(f"lot {draft.lot_id}: lot is already closed")
            if remaining_qty + QTY_DUST < quantity:
                raise LedgerError(
                    f"lot {draft.lot_id}: allocating {quantity} but only {remaining_qty} is open"
                )
            # A final slice takes whatever basis is left so the lot closes cleanly.
            if quantity >= remaining_qty - QTY_DUST:
                quantity = remaining_qty
                basis = remaining_basis
            elif basis > remaining_basis:
                basis = remaining_basis
            conn.execute(
                """
                INSERT INTO allocations (disposal_id, lot_id, quantity, cost_basis)
                VALUES (?, ?, ?, ?)
                """,
                (disposal_id, draft.lot_id, dec_str(quantity), dec_str(basis)),
            )
    return disposal_id


def load_open_lots(conn: sqlite3.Connection) -> list[Lot]:
    """Lots with a remaining quantity above one trillionth of a bitcoin."""
    lots = conn.execute(
        "SELECT id, acquired_on, venue, quantity, cost_basis, source_ref FROM lots ORDER BY id"
    ).fetchall()
    allocs = conn.execute(
        "SELECT lot_id, quantity, cost_basis FROM allocations"
    ).fetchall()
    taken_qty: dict[int, Decimal] = {}
    taken_basis: dict[int, Decimal] = {}
    for alloc in allocs:
        lot_id = int(alloc["lot_id"])
        taken_qty[lot_id] = taken_qty.get(lot_id, Decimal(0)) + D(alloc["quantity"])
        taken_basis[lot_id] = taken_basis.get(lot_id, Decimal(0)) + D(alloc["cost_basis"])

    open_lots: list[Lot] = []
    for lot in lots:
        lot_id = int(lot["id"])
        remaining_qty = D(lot["quantity"]) - taken_qty.get(lot_id, Decimal(0))
        remaining_basis = D(lot["cost_basis"]) - taken_basis.get(lot_id, Decimal(0))
        if remaining_qty < -QTY_DUST:
            raise LedgerError(f"lot {lot_id} is over-allocated")
        if remaining_qty > QTY_DUST:
            open_lots.append(
                Lot(
                    id=lot_id,
                    acquired_on=lot["acquired_on"],
                    venue=lot["venue"],
                    quantity=remaining_qty,
                    cost_basis=remaining_basis,
                    source_ref=lot["source_ref"],
                )
            )
    return open_lots


def allocations_for_lots(
    lots: list[Lot], *, quantity: Decimal | None = None
) -> list[AllocationDraft]:
    """Allocations for lots the user selected.

    Several lots are sold in full. One lot can be partial when `quantity` is
    smaller than the lot.
    """
    if not lots:
        raise LedgerError("Select at least one lot.")
    if len(lots) > 1:
        if quantity is not None:
            raise LedgerError("A partial quantity applies to one selected lot.")
        return [AllocationDraft(lot.id, lot.quantity, lot.cost_basis) for lot in lots]
    lot = lots[0]
    if quantity is None:
        return [AllocationDraft(lot.id, lot.quantity, lot.cost_basis)]
    if not quantity.is_finite() or quantity <= 0:
        raise LedgerError("Quantity must be positive.")
    if quantity > lot.quantity + QTY_DUST:
        raise LedgerError(f"Quantity {quantity} is larger than the open lot ({lot.quantity}).")
    if quantity >= lot.quantity - QTY_DUST:
        return [AllocationDraft(lot.id, lot.quantity, lot.cost_basis)]
    basis = lot.cost_basis * quantity / lot.quantity
    return [AllocationDraft(lot.id, quantity, basis)]


@dataclass(frozen=True)
class Sale:
    id: int
    sold_on: str
    venue: str
    proceeds: Decimal
    quantity: Decimal
    lot_count: int


def load_sales(conn: sqlite3.Connection) -> list[Sale]:
    """Recorded sales, newest first. Quantities are summed in Decimal."""
    disposals = conn.execute(
        """
        SELECT id, sold_on, venue, proceeds
        FROM disposals
        ORDER BY sold_on DESC, id DESC
        """
    ).fetchall()
    taken_qty: dict[int, Decimal] = {}
    lot_count: dict[int, int] = {}
    for alloc in conn.execute("SELECT disposal_id, quantity FROM allocations"):
        disposal_id = int(alloc["disposal_id"])
        taken_qty[disposal_id] = taken_qty.get(disposal_id, Decimal(0)) + D(alloc["quantity"])
        lot_count[disposal_id] = lot_count.get(disposal_id, 0) + 1
    return [
        Sale(
            id=int(row["id"]),
            sold_on=row["sold_on"],
            venue=row["venue"],
            proceeds=D(row["proceeds"]),
            quantity=taken_qty.get(int(row["id"]), Decimal(0)),
            lot_count=lot_count.get(int(row["id"]), 0),
        )
        for row in disposals
    ]


def revert_sale(conn: sqlite3.Connection, disposal_id: int) -> None:
    """Delete one sale. Its lots return to the open positions."""
    with conn:
        row = conn.execute(
            "SELECT id FROM disposals WHERE id = ?", (disposal_id,)
        ).fetchone()
        if row is None:
            raise LedgerError(f"Sale {disposal_id} does not exist.")
        conn.execute("DELETE FROM allocations WHERE disposal_id = ?", (disposal_id,))
        deleted = conn.execute("DELETE FROM disposals WHERE id = ?", (disposal_id,))
        if deleted.rowcount != 1:
            raise LedgerError(f"Sale {disposal_id} does not exist.")


def record_sale(
    conn: sqlite3.Connection,
    *,
    sold_on: date,
    venue: str,
    proceeds: Decimal,
    allocations: list[AllocationDraft],
) -> int:
    """Record a sale the user confirmed in the dashboard."""
    if not venue.strip():
        raise LedgerError("sale venue is required")
    # The form records a date. Noon only fills the stored timestamp.
    sold_at = datetime(sold_on.year, sold_on.month, sold_on.day, 12, 0, 0)
    return insert_disposal(
        conn,
        sold_on=sold_on.isoformat(),
        sold_at=sold_at.strftime("%Y-%m-%d %H:%M:%S"),
        venue=venue.strip(),
        proceeds=proceeds,
        allocations=allocations,
    )


@dataclass(frozen=True)
class FormRow:
    description: str
    date_acquired: str
    date_sold: str
    proceeds: Decimal
    cost_basis: Decimal
    gain: Decimal
    long_term: bool

    def as_csv(self) -> dict[str, str]:
        return {
            "(a) Description of Property": self.description,
            "(b) Date Acquired": self.date_acquired,
            "(c) Date Sold": self.date_sold,
            "(d) Proceeds (Sales Price)": money_str(self.proceeds),
            "(e) Cost Basis": money_str(self.cost_basis),
            "(h) Gain or (Loss)": money_str(self.gain),
        }


FORM_FIELDS = [
    "(a) Description of Property",
    "(b) Date Acquired",
    "(c) Date Sold",
    "(d) Proceeds (Sales Price)",
    "(e) Cost Basis",
    "(h) Gain or (Loss)",
]


def _split_cents(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Split `total` across rows pro-rata to `weights`, in exact cents.

    Largest remainder gives the leftover cents to the biggest fractions, so the
    parts add up to the rounded total instead of drifting a cent away from it.
    """
    total_weight = sum(weights, Decimal(0))
    if total_weight <= 0:
        return [Decimal(0)] * len(weights)
    total_cents = int((total.quantize(CENT, rounding=ROUND_HALF_UP) / CENT))
    sign = -1 if total_cents < 0 else 1
    abs_cents = abs(total_cents)
    cents: list[int] = []
    remainders: list[tuple[Decimal, Decimal, int]] = []
    for idx, weight in enumerate(weights):
        exact = Decimal(abs_cents) * weight / total_weight
        base = int(exact.to_integral_value(rounding=ROUND_DOWN))
        cents.append(base)
        remainders.append((exact - base, weight, -idx))
    shortfall = abs_cents - sum(cents)
    for _, _, neg_idx in sorted(remainders, reverse=True)[:shortfall]:
        cents[-neg_idx] += 1
    return [Decimal(sign * c) * CENT for c in cents]


def form_8949_rows(conn: sqlite3.Connection, *, year: int | None = None) -> list[FormRow]:
    """One Form 8949 row per allocation.

    Proceeds are split pro-rata by quantity and cost basis pro-rata to itself,
    both in whole cents, so every row satisfies (d) - (e) = (h) and each column
    adds up to the total printed under it.
    """
    query = """
        SELECT d.id AS disposal_id, d.sold_on, d.sold_at, d.proceeds,
               a.quantity AS alloc_qty, a.cost_basis AS alloc_basis,
               l.acquired_on
        FROM disposals d
        JOIN allocations a ON a.disposal_id = d.id
        JOIN lots l ON l.id = a.lot_id
        WHERE 1 = 1
    """
    params: list[object] = []
    if year is not None:
        query += " AND d.sold_on >= ? AND d.sold_on < ?"
        params.extend([f"{year:04d}-01-01", f"{year + 1:04d}-01-01"])
    query += " ORDER BY d.sold_on, d.id, l.acquired_on, l.id"

    grouped: dict[int, list[sqlite3.Row]] = {}
    order: list[int] = []
    for row in conn.execute(query, params):
        disposal_id = int(row["disposal_id"])
        if disposal_id not in grouped:
            grouped[disposal_id] = []
            order.append(disposal_id)
        grouped[disposal_id].append(row)

    form_rows: list[FormRow] = []
    for disposal_id in order:
        parts = grouped[disposal_id]
        quantities = [D(part["alloc_qty"]) for part in parts]
        total_qty = sum(quantities, Decimal(0))
        if total_qty <= 0:
            raise LedgerError(f"disposal {disposal_id} has no quantity")
        bases = [D(part["alloc_basis"]) for part in parts]
        part_proceeds = _split_cents(D(parts[0]["proceeds"]), quantities)
        part_bases = _split_cents(sum(bases, Decimal(0)), bases)
        sold_at = parse_sold_at(parts[0]["sold_at"])
        for part, quantity, proceeds, basis in zip(
            parts, quantities, part_proceeds, part_bases, strict=True
        ):
            form_rows.append(
                FormRow(
                    description=f"{qty_str(quantity)} BTC",
                    date_acquired=mmddyyyy(part["acquired_on"]),
                    date_sold=mmddyyyy(sold_at.date().isoformat()),
                    proceeds=proceeds,
                    cost_basis=basis,
                    gain=proceeds - basis,
                    long_term=is_long_term(part["acquired_on"], sold_at),
                )
            )
    return form_rows


def schema_issues(conn: sqlite3.Connection) -> list[str]:
    """Return human-readable schema mismatches against EXPECTED_TABLES."""
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    issues: list[str] = []
    for table, expected_cols in EXPECTED_TABLES.items():
        if table not in tables:
            issues.append(f"missing table '{table}'")
            continue
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        missing = sorted(expected_cols - columns)
        extra = sorted(columns - expected_cols)
        if missing:
            issues.append(f"table '{table}' missing columns: {', '.join(missing)}")
        if extra:
            issues.append(f"table '{table}' has unexpected columns: {', '.join(extra)}")
    return issues


def schema_is_current(conn: sqlite3.Connection) -> bool:
    """False for a missing ledger or one built from the archived git history."""
    return not schema_issues(conn)


def ledger_ready(path: Path | None = None) -> bool:
    """True when the ledger SQLite file exists and has the current schema."""
    db_path = DB_PATH if path is None else path
    if not db_path.exists():
        return False
    try:
        with open_db(db_path) as conn:
            return schema_is_current(conn)
    except sqlite3.DatabaseError:
        return False


def _import_matches_lot(row: ImportRow, lot: Lot) -> bool:
    return (
        lot.venue == row.venue
        and lot.acquired_on == row.acquired_on
        and abs(lot.quantity - row.quantity) <= TOL
        and abs(lot.cost_basis - row.cost_basis) <= TOL
    )


def _verify_ref_match(row: ImportRow, prior: Lot) -> None:
    if not _import_matches_lot(row, prior):
        raise LedgerError(
            f"import {row.source_ref} disagrees with lot {prior.id} "
            f"({row.venue} {row.acquired_on} {row.quantity} @ {row.cost_basis} vs "
            f"{prior.venue} {prior.acquired_on} {prior.quantity} @ {prior.cost_basis})"
        )


def upsert_imports(conn: sqlite3.Connection, rows: list[ImportRow]) -> tuple[int, int]:
    """Insert open acquisition rows that are not already lots.

    Rows marked completely sold are skipped. Those sales are already filed.
    Rows with a source_ref match on that ref first, then fall back one-for-one
    to unmatched ref-less lots by venue, date, quantity, and cost basis.
    Rows without a source_ref match against ref-less lots first, then fall
    back to unmatched ref-ful lots. Existing lots are never updated.
    """
    rows = [row for row in rows if not row.completely_sold]
    existing = [
        Lot(
            id=int(row["id"]),
            acquired_on=row["acquired_on"],
            venue=row["venue"],
            quantity=D(row["quantity"]),
            cost_basis=D(row["cost_basis"]),
            source_ref=row["source_ref"],
        )
        for row in conn.execute(
            "SELECT id, acquired_on, venue, quantity, cost_basis, source_ref FROM lots"
        )
    ]
    by_ref = {lot.source_ref: lot for lot in existing if lot.source_ref}
    unmatched_no_ref = [lot for lot in existing if not lot.source_ref]
    unmatched_with_ref = [lot for lot in existing if lot.source_ref]
    consumed_ids: set[int] = set()
    resolved = [False] * len(rows)
    inserted = 0
    matched = 0

    def _pop_match(pool: list[Lot], row: ImportRow) -> Lot | None:
        for i, lot in enumerate(pool):
            if lot.id not in consumed_ids and _import_matches_lot(row, lot):
                pool.pop(i)
                consumed_ids.add(lot.id)
                return lot
        return None

    with conn:
        # Claim exact source_ref matches first so ref-less rows cannot steal them.
        for idx, row in enumerate(rows):
            if not row.source_ref:
                continue
            prior = by_ref.get(row.source_ref)
            if prior is None:
                continue
            _verify_ref_match(row, prior)
            consumed_ids.add(prior.id)
            resolved[idx] = True
            matched += 1

        # Match ref-less rows against ref-less lots before cross-pool fallback.
        for idx, row in enumerate(rows):
            if resolved[idx] or row.source_ref:
                continue
            if _pop_match(unmatched_no_ref, row) is not None:
                resolved[idx] = True
                matched += 1

        for idx, row in enumerate(rows):
            if resolved[idx]:
                continue
            if row.source_ref:
                prior = by_ref.get(row.source_ref)
                if prior is not None:
                    _verify_ref_match(row, prior)
                    matched += 1
                    continue
                hit = _pop_match(unmatched_no_ref, row)
                if hit is not None:
                    by_ref[row.source_ref] = hit
                    matched += 1
                    continue
                lot_id = insert_lot(conn, row)
                inserted += 1
                by_ref[row.source_ref] = Lot(
                    id=lot_id,
                    acquired_on=row.acquired_on,
                    venue=row.venue,
                    quantity=row.quantity,
                    cost_basis=row.cost_basis,
                    source_ref=row.source_ref,
                )
                continue

            if _pop_match(unmatched_with_ref, row) is not None:
                matched += 1
            else:
                insert_lot(conn, row)
                inserted += 1
    return inserted, matched
