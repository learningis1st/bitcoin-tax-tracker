from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import ledger
from scripts import build_ledger, report_8949


class ScriptsIntegrationTests(unittest.TestCase):
    def test_build_ledger_and_report_8949(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            imports_dir = tmp_path / "imports"
            imports_dir.mkdir()
            (imports_dir / "strike.csv").write_text(
                "acquisition_date,quantity,cost_basis,completely_sold\n"
                "2024-05-01,0.01000000,600.00,yes\n"
                "2025-09-12,0.00500000,550.00,no\n"
            )
            db_path = tmp_path / "ledger.sqlite"

            with (
                patch.object(ledger, "DB_PATH", db_path),
                patch.object(ledger, "IMPORTS_DIR", imports_dir),
            ):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    build_ledger.main()
                out = buf.getvalue()
                self.assertIn("Started a new ledger with 1 open lots", out)
                self.assertIn("Ignored 1 sold import rows", out)

                # Record a sale and verify Form 8949 output.
                with ledger.open_db(db_path) as conn:
                    lots = ledger.load_open_lots(conn)
                    ledger.record_sale(
                        conn,
                        sold_on=date(2026, 10, 1),
                        venue="Strike",
                        proceeds=Decimal("700.00"),
                        allocations=ledger.allocations_for_lots(lots),
                    )

                report_buf = io.StringIO()
                with (
                    patch.object(sys, "argv", ["report_8949.py", "--year", "2026"]),
                    contextlib.redirect_stdout(report_buf),
                ):
                    report_8949.main()
                report = report_buf.getvalue()
                self.assertIn("0.005 BTC,09/12/2025,10/01/2026,700.00,550.00,150.00", report)
                self.assertIn("Total Proceeds:    $700.00", report)
                self.assertIn("Total Gain/(Loss): $150.00", report)

    def test_build_ledger_refuses_schema_mismatch_and_database_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            imports_dir = tmp_path / "imports"
            imports_dir.mkdir()
            (imports_dir / "strike.csv").write_text(
                "acquisition_date,quantity,cost_basis,completely_sold\n"
                "2025-09-12,0.00500000,550.00,no\n"
            )
            db_path = tmp_path / "ledger.sqlite"

            with (
                patch.object(ledger, "DB_PATH", db_path),
                patch.object(ledger, "IMPORTS_DIR", imports_dir),
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    build_ledger.main()

                with ledger.open_db(db_path) as conn:
                    lots = ledger.load_open_lots(conn)
                    ledger.record_sale(
                        conn,
                        sold_on=date(2026, 10, 1),
                        venue="Strike",
                        proceeds=Decimal("700.00"),
                        allocations=ledger.allocations_for_lots(lots),
                    )
                    conn.execute("ALTER TABLE lots ADD COLUMN extra_note TEXT")
                    conn.commit()

                # Default build refuses to delete a schema-mismatched ledger.
                with self.assertRaises(ledger.LedgerError) as ctx:
                    build_ledger.main()
                self.assertIn("incompatible schema", str(ctx.exception))
                self.assertIn("1 recorded sales", str(ctx.exception))
                with ledger.open_db(db_path) as conn:
                    self.assertEqual(len(ledger.load_sales(conn)), 1)

                # --replace backs up the mismatched ledger before rebuilding.
                replace_buf = io.StringIO()
                with contextlib.redirect_stdout(replace_buf):
                    build_ledger.main(["--replace"])
                self.assertIn("Backed up incompatible ledger to", replace_buf.getvalue())
                backups = list(tmp_path.glob("ledger.sqlite.bak-*"))
                self.assertEqual(len(backups), 1)
                with ledger.open_db(backups[0]) as backup_conn:
                    self.assertEqual(len(ledger.load_sales(backup_conn)), 1)
                self.assertTrue(ledger.ledger_ready(db_path))

                # Corrupt / unreadable files are never replaced even with --replace.
                db_path.write_text("not sqlite")
                with self.assertRaises(ledger.LedgerError):
                    build_ledger.main()
                with self.assertRaises(ledger.LedgerError):
                    build_ledger.main(["--replace"])
                self.assertEqual(db_path.read_text(), "not sqlite")


class AppHelpersTests(unittest.TestCase):
    @unittest.skipUnless(
        all(importlib.util.find_spec(pkg) is not None for pkg in ("pandas", "plotly", "requests", "streamlit")),
        "dashboard dependencies not installed in current Python environment",
    )
    def test_app_formatting_and_quantity_parsing(self) -> None:
        import app

        self.assertEqual(app.signed_dollars(1158.62), "+$1,158.62")
        self.assertEqual(app.signed_dollars(-42.5), "-$42.50")
        self.assertEqual(app.format_dollars(-42.5), "-$42.50")
        self.assertEqual(app.format_quantity(0.000000001), "0.000000001")
        lot = ledger.Lot(1, "2025-01-01", "Coinbase", Decimal("0.01"), Decimal("500"), None)
        self.assertIsNone(app.parse_sale_quantity(lot, "0.01000000"))
        self.assertEqual(app.parse_sale_quantity(lot, "0.004"), Decimal("0.004"))

    @unittest.skipUnless(
        all(importlib.util.find_spec(pkg) is not None for pkg in ("pandas", "plotly", "requests", "streamlit")),
        "dashboard dependencies not installed in current Python environment",
    )
    def test_app_unready_ledger_message(self) -> None:
        import app

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            with patch.object(ledger, "DB_PATH", db_path):
                self.assertIn("make build", app._unready_ledger_message())

                with ledger.open_db(db_path) as conn:
                    ledger.init_db(conn)
                    conn.execute("ALTER TABLE lots ADD COLUMN extra_note TEXT")
                    conn.commit()
                msg = app._unready_ledger_message()
                self.assertIn("incompatible schema", msg)
                self.assertIn("--replace", msg)

                db_path.write_text("not sqlite")
                corrupt_msg = app._unready_ledger_message()
                self.assertIn("Cannot open ledger", corrupt_msg)
                self.assertIn("not modified", corrupt_msg)


if __name__ == "__main__":
    unittest.main()
