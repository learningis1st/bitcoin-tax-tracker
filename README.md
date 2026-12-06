# Bitcoin Tax Tracker

Track Bitcoin acquisition lots, record specific-identification sales in a Streamlit dashboard, and generate IRS Form 8949 reports from an exact-decimal SQLite ledger.

## Setup

Requires Python 3.11+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

Optional: install the local git hooks (`pre-commit` and `pre-push`) to block accidental commits or pushes of local CSVs, databases, or secrets:

```bash
make hooks
```

## How to Run

1. Place your exchange acquisition CSVs under `data/imports/*.csv` (see [Import CSV Formats](#import-csv-formats) below).
2. Build or update the SQLite ledger from unsold import rows:
   ```bash
   make build
   ```
3. Launch the Streamlit dashboard:
   ```bash
   make dashboard
   ```
   *(or `streamlit run app.py`)*

In the dashboard, select one or more lots in the table and record a sale from the sidebar (a single selected lot can be partially sold; multiple selected lots are sold in full). To undo a sale and return its lots to open positions, choose it under **Revert a sale** and confirm.

To print Form 8949 Part I (short-term) and Part II (long-term) for a tax year:

```bash
make gains YEAR=2026
```

To run the unit tests:

```bash
make test
```

## Data & Privacy

Local databases (`data/ledger.sqlite` / `*.sqlite`) and import CSVs (`data/imports/*.csv` / `*.csv` outside `examples/`) are gitignored so personal transaction history stays out of version control. Back up `data/ledger.sqlite` separately if needed.

On repeated runs, `make build` only inserts open lots that are not already present in the ledger.

## Import CSV Formats

Place exchange CSVs in `data/imports/*.csv` (see [examples/imports/](examples/imports/) for sample files).

- **Exchange / venue name** comes from the filename stem: `cash-app`, `coinbase`, `ftx-us`, `gemini`, `paypal`, and `strike` map to their formatted names; any other filename replaces `-` with spaces (for example, `custom-exchange.csv` becomes `custom exchange`).
- **Required columns** (matched case-insensitively):
  - **Acquisition date** (`YYYY-MM-DD`, or ISO timestamp like `YYYY-MM-DDTHH:MM:SSZ`): `Date & time`, `acquisition_date`, or `date_acquired`
  - **Quantity** (BTC, `>= 0.00000001` for open lots): `Quantity Acquired (Bought, Received, etc)`, `quantity`, `amount_units`, or `amount`
  - **Cost basis** (USD, `>= 0`): `Cost Basis (incl. fees and/or spread) (USD)` or `cost_basis`
- **Optional columns**:
  - `Transaction ID` — unique reference used to deduplicate rows on re-import
  - `Completely Sold` or `completely_sold` — `yes` (case-insensitive) skips the row as already sold
  - `Asset Acquired` or `Asset name` — when present, only blank or `BTC` rows are imported

Examples:
- [examples/imports/coinbase.csv](examples/imports/coinbase.csv) — Coinbase-style acquisition export with `Transaction ID`, ISO timestamps, asset filtering, and `Completely Sold`
- [examples/imports/strike.csv](examples/imports/strike.csv) — Minimal normalized format (`acquisition_date,quantity,cost_basis,completely_sold`)
- [examples/imports/custom-exchange.csv](examples/imports/custom-exchange.csv) — Alternate accepted column aliases (`date_acquired`, `amount_units`, `Asset name`) and custom filename venue mapping
