from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import ledger


class FormattingAndDatesTests(unittest.TestCase):
    def test_decimal_and_dollar_formatting(self) -> None:
        self.assertEqual(ledger.D("1,234.50"), Decimal("1234.50"))
        self.assertEqual(ledger.dec_str(Decimal("1e-10")), "0.0000000001")
        self.assertEqual(ledger.qty_str(Decimal("0.01500000")), "0.015")
        self.assertEqual(ledger.qty_str(Decimal("0.00000000")), "0")
        self.assertEqual(ledger.money_str(Decimal("-0.001")), "0.00")
        self.assertEqual(ledger.money_str(Decimal("0.005")), "0.01")
        self.assertEqual(ledger.money_str(Decimal("0.015")), "0.02")
        self.assertEqual(ledger.money_str(Decimal("0.025")), "0.03")
        self.assertEqual(ledger.money_str(Decimal("-0.005")), "-0.01")
        self.assertEqual(ledger.money_str(Decimal("-0.025")), "-0.03")
        self.assertEqual(ledger.dollar_str(Decimal("1234.5")), "$1,234.50")
        self.assertEqual(ledger.dollar_str(Decimal("-1234.5")), "-$1,234.50")
        self.assertEqual(ledger.dollar_str(Decimal("1234.5"), signed=True), "+$1,234.50")
        self.assertEqual(ledger.dollar_str(Decimal("-0.001"), signed=True), "+$0.00")

    def test_holding_period_anniversary_and_leap_day(self) -> None:
        self.assertEqual(
            ledger.add_one_year(datetime(2024, 2, 29, 10, 0)),
            datetime(2025, 2, 28, 10, 0),
        )
        # Held on exact 1-year anniversary is short-term; day after is long-term.
        self.assertFalse(ledger.is_long_term("2025-06-15", datetime(2026, 6, 15, 23, 59, 59)))
        self.assertTrue(ledger.is_long_term("2025-06-15", datetime(2026, 6, 16, 0, 0, 0)))


class ImportAndSchemaTests(unittest.TestCase):
    def test_parse_example_formats(self) -> None:
        examples_dir = ledger.REPO_DIR / "examples" / "imports"
        rows = ledger.load_import_rows(examples_dir)
        venues = [row.venue for row in rows]
        self.assertIn("Coinbase", venues)
        self.assertIn("Strike", venues)
        self.assertIn("custom exchange", venues)
        # ETH row in coinbase.csv should be skipped.
        self.assertEqual(sum(1 for row in rows if row.source_ref == "tx-example-003"), 0)
        # Completely sold row is still parsed with completely_sold=True.
        sold_row = next(row for row in rows if row.source_ref == "tx-example-001")
        self.assertTrue(sold_row.completely_sold)

    def test_parse_rejects_bad_dates_and_sub_satoshi_open_lots(self) -> None:
        bad_date_csv = "acquisition_date,quantity,cost_basis\n20250101,0.01,100\n"
        with self.assertRaises(ledger.LedgerError):
            ledger.parse_import_text(bad_date_csv, "Strike", "bad.csv")

        dust_open_csv = "acquisition_date,quantity,cost_basis,completely_sold\n2025-01-01,0.000000001,1,no\n"
        with self.assertRaises(ledger.LedgerError):
            ledger.parse_import_text(dust_open_csv, "Strike", "dust.csv")

        dust_sold_csv = "acquisition_date,quantity,cost_basis,completely_sold\n2025-01-01,0.000000001,1,yes\n"
        parsed = ledger.parse_import_text(dust_sold_csv, "Strike", "dust_sold.csv")
        self.assertEqual(len(parsed), 1)
        self.assertTrue(parsed[0].completely_sold)

    def test_parse_utf8_bom(self) -> None:
        bom_csv = "\ufeffacquisition_date,quantity,cost_basis,completely_sold\n2025-01-01,0.01,500,no\n"
        parsed = ledger.parse_import_text(bom_csv, "Strike", "bom.csv")
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].acquired_on, "2025-01-01")

        with tempfile.TemporaryDirectory() as tmp:
            imports_dir = Path(tmp)
            (imports_dir / "strike.csv").write_bytes(bom_csv.encode("utf-8"))
            rows = ledger.load_import_rows(imports_dir)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].venue, "Strike")

    def test_schema_is_current_and_ledger_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            self.assertFalse(ledger.ledger_ready(db_path))

            with ledger.open_db(db_path) as conn:
                conn.execute("CREATE TABLE disposals (id INTEGER PRIMARY KEY)")
            self.assertFalse(ledger.ledger_ready(db_path))

            db_path.unlink()
            with ledger.open_db(db_path) as conn:
                ledger.init_db(conn)
            self.assertTrue(ledger.ledger_ready(db_path))

            db_path.write_text("not sqlite")
            self.assertFalse(ledger.ledger_ready(db_path))

    def test_upsert_imports_dedup_and_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            rows = [
                ledger.ImportRow("2025-01-01", "Coinbase", Decimal("0.01"), Decimal("500"), "tx-1", False),
                ledger.ImportRow("2025-01-02", "Coinbase", Decimal("0.02"), Decimal("900"), "tx-2", True),
                ledger.ImportRow("2025-02-01", "Strike", Decimal("0.005"), Decimal("300"), None, False),
            ]
            with ledger.open_db(db_path) as conn:
                ledger.init_db(conn)
                inserted, matched = ledger.upsert_imports(conn, rows)
                self.assertEqual((inserted, matched), (2, 0))

                inserted2, matched2 = ledger.upsert_imports(conn, rows)
                self.assertEqual((inserted2, matched2), (0, 2))

                mismatched = [
                    ledger.ImportRow("2025-01-01", "Coinbase", Decimal("0.02"), Decimal("500"), "tx-1", False),
                ]
                with self.assertRaises(ledger.LedgerError):
                    ledger.upsert_imports(conn, mismatched)

    def test_upsert_imports_cross_pool_ref_changes(self) -> None:
        # 1. Ref-less lots imported first, then re-imported with source_refs.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            no_refs = [
                ledger.ImportRow("2025-01-01", "Strike", Decimal("0.01"), Decimal("500"), None, False),
                ledger.ImportRow("2025-01-02", "Strike", Decimal("0.02"), Decimal("900"), None, False),
            ]
            with_refs = [
                ledger.ImportRow("2025-01-01", "Strike", Decimal("0.01"), Decimal("500"), "tx-1", False),
                ledger.ImportRow("2025-01-02", "Strike", Decimal("0.02"), Decimal("900"), "tx-2", False),
            ]
            with ledger.open_db(db_path) as conn:
                ledger.init_db(conn)
                self.assertEqual(ledger.upsert_imports(conn, no_refs), (2, 0))
                self.assertEqual(ledger.upsert_imports(conn, with_refs), (0, 2))
                open_lots = ledger.load_open_lots(conn)
                self.assertEqual(len(open_lots), 2)
                self.assertEqual(sum((l.quantity for l in open_lots), Decimal(0)), Decimal("0.03"))

        # 2. Ref-ful lots imported first, then re-imported without source_refs.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            with ledger.open_db(db_path) as conn:
                ledger.init_db(conn)
                self.assertEqual(ledger.upsert_imports(conn, with_refs), (2, 0))
                self.assertEqual(ledger.upsert_imports(conn, no_refs), (0, 2))
                open_lots = ledger.load_open_lots(conn)
                self.assertEqual(len(open_lots), 2)
                self.assertEqual(sum((l.quantity for l in open_lots), Decimal(0)), Decimal("0.03"))

        # 3. Exact source_ref and ref-less pool precedence avoids stealing across identical lots.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            seed = [
                ledger.ImportRow("2025-01-01", "Coinbase", Decimal("0.01"), Decimal("500"), "tx-1", False),
            ]
            mixed = [
                ledger.ImportRow("2025-01-01", "Coinbase", Decimal("0.01"), Decimal("500"), None, False),
                ledger.ImportRow("2025-01-01", "Coinbase", Decimal("0.01"), Decimal("500"), "tx-1", False),
            ]
            with ledger.open_db(db_path) as conn:
                ledger.init_db(conn)
                self.assertEqual(ledger.upsert_imports(conn, seed), (1, 0))
                # The ref-less row must not consume tx-1's lot; it inserts as a new lot.
                self.assertEqual(ledger.upsert_imports(conn, mixed), (1, 1))
                self.assertEqual(len(ledger.load_open_lots(conn)), 2)
                # Re-running mixed matches both 1-for-1.
                self.assertEqual(ledger.upsert_imports(conn, mixed), (0, 2))

        # 4. Duplicate source_ref in a single import falling back to a ref-less lot.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            seed_no_refs = [
                ledger.ImportRow("2025-01-01", "Coinbase", Decimal("0.01"), Decimal("500"), None, False),
                ledger.ImportRow("2025-01-01", "Coinbase", Decimal("0.01"), Decimal("500"), None, False),
            ]
            dup_ref = [
                ledger.ImportRow("2025-01-01", "Coinbase", Decimal("0.01"), Decimal("500"), "tx-1", False),
                ledger.ImportRow("2025-01-01", "Coinbase", Decimal("0.01"), Decimal("500"), "tx-1", False),
            ]
            with ledger.open_db(db_path) as conn:
                ledger.init_db(conn)
                self.assertEqual(ledger.upsert_imports(conn, seed_no_refs), (2, 0))
                self.assertEqual(ledger.upsert_imports(conn, dup_ref), (0, 2))
                self.assertEqual(len(ledger.load_open_lots(conn)), 2)


class DisposalAndForm8949Tests(unittest.TestCase):
    def _seed_db(self, db_path: Path) -> None:
        with ledger.open_db(db_path) as conn:
            ledger.init_db(conn)
            ledger.insert_lot(
                conn,
                ledger.ImportRow("2024-01-10", "Coinbase", Decimal("0.01000000"), Decimal("400.00"), "tx-a", False),
            )
            ledger.insert_lot(
                conn,
                ledger.ImportRow("2025-06-01", "Strike", Decimal("0.02000000"), Decimal("1000.00"), "tx-b", False),
            )
            conn.commit()

    def test_partial_and_multi_lot_sale_and_revert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            self._seed_db(db_path)

            with ledger.open_db(db_path) as conn:
                lots = ledger.load_open_lots(conn)
                self.assertEqual(len(lots), 2)

                # Partial sale on first lot (0.004 of 0.01 BTC -> $160 basis)
                drafts = ledger.allocations_for_lots([lots[0]], quantity=Decimal("0.00400000"))
                disposal_id = ledger.record_sale(
                    conn,
                    sold_on=date(2026, 2, 1),
                    venue="Coinbase",
                    proceeds=Decimal("400.00"),
                    allocations=drafts,
                )
                open_after = ledger.load_open_lots(conn)
                self.assertEqual(open_after[0].quantity, Decimal("0.00600000"))
                self.assertEqual(open_after[0].cost_basis, Decimal("240.00"))

                sales = ledger.load_sales(conn)
                self.assertEqual(len(sales), 1)
                self.assertEqual(sales[0].id, disposal_id)
                self.assertEqual(sales[0].quantity, Decimal("0.00400000"))

                # Revert restores original open lot.
                ledger.revert_sale(conn, disposal_id)
                restored = ledger.load_open_lots(conn)
                self.assertEqual(restored[0].quantity, Decimal("0.01000000"))
                self.assertEqual(ledger.load_sales(conn), [])

    def test_disposal_rejects_sale_before_acquisition_and_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            self._seed_db(db_path)

            with ledger.open_db(db_path) as conn:
                lots = ledger.load_open_lots(conn)
                drafts = ledger.allocations_for_lots([lots[1]])
                with self.assertRaises(ledger.LedgerError):
                    ledger.record_sale(
                        conn,
                        sold_on=date(2025, 5, 1),
                        venue="Strike",
                        proceeds=Decimal("100.00"),
                        allocations=drafts,
                    )
                # Ensure failed transaction did not leave a dangling disposal row.
                self.assertEqual(ledger.load_sales(conn), [])

    def test_split_cents_and_form_8949_totals(self) -> None:
        parts = ledger._split_cents(Decimal("10.00"), [Decimal("1"), Decimal("1"), Decimal("1")])
        self.assertEqual(sum(parts, Decimal(0)), Decimal("10.00"))
        self.assertEqual(sorted(parts), [Decimal("3.33"), Decimal("3.33"), Decimal("3.34")])

        neg_parts = ledger._split_cents(Decimal("-10.00"), [Decimal("1"), Decimal("1"), Decimal("1")])
        self.assertEqual(sum(neg_parts, Decimal(0)), Decimal("-10.00"))
        self.assertEqual(sorted(neg_parts), [Decimal("-3.34"), Decimal("-3.33"), Decimal("-3.33")])

        half_up_pos = ledger._split_cents(Decimal("10.005"), [Decimal("1"), Decimal("1")])
        self.assertEqual(sum(half_up_pos, Decimal(0)), Decimal("10.01"))
        half_up_neg = ledger._split_cents(Decimal("-10.005"), [Decimal("1"), Decimal("1")])
        self.assertEqual(sum(half_up_neg, Decimal(0)), Decimal("-10.01"))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            with ledger.open_db(db_path) as conn:
                ledger.init_db(conn)
                id1 = ledger.insert_lot(
                    conn,
                    ledger.ImportRow("2024-01-01", "Coinbase", Decimal("0.01"), Decimal("100.004"), "a", False),
                )
                id2 = ledger.insert_lot(
                    conn,
                    ledger.ImportRow("2026-01-01", "Strike", Decimal("0.02"), Decimal("200.004"), "b", False),
                )
                conn.commit()
                lots = {lot.id: lot for lot in ledger.load_open_lots(conn)}
                drafts = ledger.allocations_for_lots([lots[id1], lots[id2]])
                ledger.record_sale(
                    conn,
                    sold_on=date(2026, 6, 1),
                    venue="Coinbase",
                    proceeds=Decimal("1000.00"),
                    allocations=drafts,
                )
                rows = ledger.form_8949_rows(conn, year=2026)
                self.assertEqual(len(rows), 2)
                self.assertTrue(rows[0].long_term)
                self.assertFalse(rows[1].long_term)
                self.assertEqual(sum((r.proceeds for r in rows), Decimal(0)), Decimal("1000.00"))
                for row in rows:
                    self.assertEqual(row.gain, row.proceeds - row.cost_basis)


if __name__ == "__main__":
    unittest.main()
