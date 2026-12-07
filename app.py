import datetime
from decimal import Decimal
import math
import re
import sqlite3

import numpy as np
import pandas as pd
import plotly.express as px
import requests
import streamlit as st

import ledger

# --- Constants ---
DEFAULT_BTC_PRICE = 100_000.0
SALE_VENUES = ["Coinbase", *(v for v in ledger.EXCHANGE_MAP.values() if v != "Coinbase")]
DISPLAY_COLUMNS = [
    "Open Date",
    "Quantity",
    "Cost/BTC",
    "Market Value",
    "Cost Basis",
    "Gain/Loss $",
    "Gain/Loss %",
    "Exchange",
]


@st.cache_data(ttl=5)
def fetch_btc_price() -> tuple[float, bool]:
    """Fetch the current BTC price and whether it came from the live feed."""
    try:
        response = requests.get("https://bitcoin.learningis1.st/", timeout=5)
        response.raise_for_status()
        match = re.search(r'<div class="price">([\d.]+)</div>', response.text)
        if match:
            price = float(match.group(1))
            if math.isfinite(price) and price > 0:
                return price, True
    except (requests.RequestException, ValueError):
        pass
    return DEFAULT_BTC_PRICE, False


def get_btc_price() -> float:
    """Fetches the current BTC price, cached for 5 seconds."""
    return fetch_btc_price()[0]


def ledger_ready() -> bool:
    """True when the ledger SQLite file exists and has the current schema."""
    return ledger.ledger_ready()


def _unready_ledger_message() -> str:
    if not ledger.DB_PATH.exists():
        return "No ledger found. Run `make build`."
    try:
        with ledger.open_db() as conn:
            issues = ledger.schema_issues(conn)
    except sqlite3.DatabaseError as exc:
        return f"Cannot open ledger at `{ledger.DB_PATH}` ({exc}). Existing file was not modified."
    detail = "; ".join(issues) if issues else "unknown schema mismatch"
    return (
        f"Existing ledger has an incompatible schema ({detail}). "
        f"Back up `{ledger.DB_PATH}` before migrating or rebuilding with "
        "`python3 scripts/build_ledger.py --replace`."
    )


def load_lots() -> list[ledger.Lot]:
    """Open lots from the ledger. Remaining quantity and basis are what is unsold."""
    if not ledger.DB_PATH.exists():
        return []
    with ledger.open_db() as conn:
        return ledger.load_open_lots(conn)


def load_sales() -> list[ledger.Sale]:
    """Sales recorded in this ledger, newest first."""
    if not ledger.DB_PATH.exists():
        return []
    with ledger.open_db() as conn:
        return ledger.load_sales(conn)


def sale_label(sale: ledger.Sale) -> str:
    """One selectbox line for a recorded sale."""
    return (
        f"{sale.id} · {sale.sold_on} · {sale.venue} · "
        f"{ledger.qty_str(sale.quantity)} BTC · ${ledger.money_str(sale.proceeds)}"
    )


def render_revert(sales: list[ledger.Sale]) -> None:
    """Sidebar control that deletes one sale after a second click."""
    if not sales:
        return
    known = {sale.id for sale in sales}
    if st.session_state.get("confirm_revert") not in known:
        st.session_state.pop("confirm_revert", None)

    st.sidebar.subheader("Revert a sale")
    by_label = {sale_label(sale): sale for sale in sales}
    selected = by_label[st.sidebar.selectbox("Recorded sale", list(by_label))]
    if st.sidebar.button("Revert sale"):
        st.session_state["confirm_revert"] = selected.id
    if st.session_state.get("confirm_revert") != selected.id:
        return

    st.sidebar.warning(
        f"Remove sale {selected.id}? "
        f"{ledger.qty_str(selected.quantity)} BTC returns to the open lots."
    )
    if st.sidebar.button("Confirm revert"):
        try:
            with ledger.open_db() as conn:
                ledger.revert_sale(conn, selected.id)
        except ledger.LedgerError as exc:
            st.sidebar.error(str(exc))
        else:
            st.session_state.pop("confirm_revert", None)
            st.session_state["sale_notice"] = f"Reverted sale {selected.id}."
            st.session_state["clear_positions"] = True
            st.rerun()
    if st.sidebar.button("Cancel"):
        st.session_state.pop("confirm_revert", None)
        st.rerun()


def lots_frame(lots: list[ledger.Lot]) -> pd.DataFrame:
    """Float frame for the charts. Sale math uses the Decimal lots, not this frame."""
    if not lots:
        return pd.DataFrame()
    frame = pd.DataFrame(
        [
            {
                "Date": datetime.date.fromisoformat(lot.acquired_on),
                "Quantity": float(lot.quantity),
                "Cost Basis": float(lot.cost_basis),
                "Exchange": lot.venue,
                "lot_id": lot.id,
            }
            for lot in lots
        ]
    )
    frame["Price per BTC"] = frame["Cost Basis"] / frame["Quantity"].replace(0, np.nan)
    return frame


def filter_holding_period(
    df: pd.DataFrame,
    *,
    show_short_term: bool,
    show_long_term: bool,
    as_of: datetime.date | None = None,
) -> pd.DataFrame:
    """Filter lots by holding period using the ledger's calendar-year rule."""
    if show_short_term and show_long_term:
        return df
    if not show_short_term and not show_long_term:
        return df.iloc[0:0]
    if df.empty:
        return df
    ref_day = as_of or datetime.date.today()
    ref_dt = datetime.datetime(ref_day.year, ref_day.month, ref_day.day)
    is_long = pd.Series(
        [ledger.is_long_term(d.isoformat(), ref_dt) for d in df["Date"]],
        index=df.index,
        dtype=bool,
    )
    return df[is_long if show_long_term else ~is_long]


def calculate_metrics(df: pd.DataFrame, current_price: float) -> pd.DataFrame:
    """Calculates market value, cost basis, and unrealized gains/losses."""
    df["Market Value"] = df["Quantity"] * current_price
    df["Gain/Loss $"] = df["Market Value"] - df["Cost Basis"]

    # Use np.nan for safe division to preserve float64 dtype and
    # purposefully avoid fillna(0) so pure profit isn't labeled 0%
    safe_cost_basis = df["Cost Basis"].replace(0, np.nan)
    df["Gain/Loss %"] = (df["Gain/Loss $"] / safe_cost_basis) * 100

    return df


def render_overview(df: pd.DataFrame, hide_metrics: bool = False) -> None:
    """Renders the top-level overview charts."""
    if df.empty:
        st.warning("No data available for the selected filters.")
        return

    st.subheader("Overview")
    col1, col2 = st.columns(2)

    with col1:
        st.write("Holdings by Exchange")
        exchange_data = df.groupby("Exchange", as_index=False)["Quantity"].sum()
        fig_pie = px.pie(exchange_data, values="Quantity", names="Exchange")
        st.plotly_chart(fig_pie, width="stretch")

    with col2:
        st.write("Quantity-Weighted Cost Basis Distribution")
        bins = pd.cut(df["Price per BTC"], bins=10)
        binned_data = df.groupby(bins, observed=True, as_index=False)["Quantity"].sum()
        binned_data["Price Range"] = binned_data["Price per BTC"].apply(lambda x: int(x.left))
        binned_data = binned_data.groupby("Price Range", as_index=False)["Quantity"].sum()

        fig_bar = px.bar(binned_data, x="Price Range", y="Quantity", color_discrete_sequence=["#4682B4"])
        fig_bar.update_xaxes(tickformat="d")
        if hide_metrics:
            fig_bar.update_yaxes(visible=False)
        st.plotly_chart(fig_bar, width="stretch")

    st.divider()


def _format_float_dollars(value: float, *, signed: bool = False) -> str:
    if pd.isna(value) or not math.isfinite(value):
        return ""
    return ledger.dollar_str(Decimal(str(value)), signed=signed)


def signed_dollars(value: float) -> str:
    """Format a gain so the sign sits left of the dollar sign: +$1,158.62."""
    return _format_float_dollars(value, signed=True)


def format_dollars(value: float) -> str:
    """Format a dollar total with the minus sign left of the dollar sign."""
    return _format_float_dollars(value, signed=False)


def format_quantity(value: float) -> str:
    """Show 8 decimals normally, extending precision for sub-satoshi remainders."""
    if pd.isna(value):
        return ""
    if value == 0 or abs(value) >= 1e-8:
        return f"{value:.8f}"
    return f"{value:.12f}".rstrip("0").rstrip(".")


def _clear_positions_state() -> None:
    """Reset stored table selection and drop its row-to-lot mapping."""
    st.session_state["positions"] = {
        "selection": {"rows": [], "columns": [], "cells": []}
    }
    st.session_state.pop("positions_lot_ids", None)


def _sync_position_selection(lot_ids: list[int]) -> None:
    """Remap index-based dataframe selection so selected lot_ids stay pinned across re-sorts/filters."""
    prev_lot_ids = st.session_state.get("positions_lot_ids")
    prev_state = st.session_state.get("positions")
    if prev_lot_ids is not None and prev_lot_ids != lot_ids and isinstance(prev_state, dict):
        prev_rows = list(prev_state.get("selection", {}).get("rows", []))
        selected_lot_ids = [
            prev_lot_ids[row] for row in prev_rows if 0 <= row < len(prev_lot_ids)
        ]
        row_by_lot_id = {lot_id: idx for idx, lot_id in enumerate(lot_ids)}
        new_rows = [row_by_lot_id[lid] for lid in selected_lot_ids if lid in row_by_lot_id]
        if new_rows != prev_rows:
            st.session_state["positions"] = {
                "selection": {"rows": new_rows, "columns": [], "cells": []}
            }
    st.session_state["positions_lot_ids"] = lot_ids


def render_positions(df: pd.DataFrame, hide_metrics: bool = False) -> list[int]:
    """Renders the positions table. Returns the lot ids of the selected rows."""
    if df.empty:
        _clear_positions_state()
        return []

    st.subheader("Positions")
    st.caption("Select the lots to sell.")
    col1, col2, col3 = st.columns(3)

    if hide_metrics:
        col1.metric("Total Market Value", "$***")
        col2.metric("Total Cost Basis", "$***")
        col3.metric("Total Unrealized Gain/Loss", "$***")
    else:
        col1.metric("Total Market Value", format_dollars(df["Market Value"].sum()))
        col2.metric("Total Cost Basis", format_dollars(df["Cost Basis"].sum()))
        col3.metric("Total Unrealized Gain/Loss", format_dollars(df["Gain/Loss $"].sum()))

    # Highest percent loss first. Same percent: larger dollar loss first.
    view = df.sort_values(
        ["Gain/Loss %", "Gain/Loss $", "lot_id"],
        ascending=True,
        kind="mergesort",
        na_position="last",
    ).reset_index(drop=True)
    lot_ids = [int(lot_id) for lot_id in view["lot_id"]]
    _sync_position_selection(lot_ids)
    display = view.rename(
        columns={"Date": "Open Date", "Price per BTC": "Cost/BTC"}
    )[DISPLAY_COLUMNS]
    # No number format on Gain/Loss $ or Quantity: a printf prefix cannot put the sign
    # before the dollar sign, and %.8f hides sub-satoshi partial remainders.
    styled = display.style.format({"Gain/Loss $": signed_dollars, "Quantity": format_quantity})

    event = st.dataframe(
        styled,
        width="stretch",
        hide_index=True,
        on_select="rerun",
        selection_mode="multi-row",
        key="positions",
        column_config={
            "Open Date": st.column_config.DateColumn(format="YYYY-MM-DD"),
            "Cost/BTC": st.column_config.NumberColumn(format="$%.2f"),
            "Market Value": st.column_config.NumberColumn(format="$%.2f"),
            "Cost Basis": st.column_config.NumberColumn(format="$%.2f"),
            "Gain/Loss %": st.column_config.NumberColumn(format="%+.2f%%"),
        },
    )
    selected_rows = event.selection.rows if event is not None and event.selection is not None else []
    return [lot_ids[row] for row in selected_rows if 0 <= row < len(lot_ids)]


def parse_sale_quantity(lot: ledger.Lot, raw: str) -> Decimal | None:
    """Parse exact BTC quantity to sell. Returns None when selling the full lot."""
    text = raw.strip()
    if not text:
        raise ledger.LedgerError("Quantity must be positive.")
    try:
        entered = ledger.D(text)
    except ArithmeticError as exc:
        raise ledger.LedgerError("Enter a valid BTC quantity.") from exc
    if not entered.is_finite():
        raise ledger.LedgerError("Enter a valid BTC quantity.")
    if entered <= 0:
        raise ledger.LedgerError("Quantity must be positive.")
    if entered == lot.quantity:
        return None
    return entered


def render_record_sale(selected_lots: list[ledger.Lot]) -> None:
    """Sidebar form and submission handler for recording a sale."""
    st.sidebar.subheader("Record this sale")
    st.sidebar.caption("Select lots in the table. One selected lot can be a partial sale.")
    if selected_lots:
        selected_qty = sum((lot.quantity for lot in selected_lots), ledger.D(0))
        st.sidebar.caption(f"{len(selected_lots)} lots selected, {ledger.qty_str(selected_qty)} BTC")

    with st.sidebar.form("record_sale"):
        sale_date = st.date_input("Sale date", value=datetime.date.today())
        sale_venue = st.selectbox("Sale venue", SALE_VENUES)
        proceeds_input = st.number_input(
            "Proceeds (USD)",
            min_value=0.0,
            step=0.01,
            format="%.2f",
            key="sale_proceeds",
        )
        quantity_input = None
        if len(selected_lots) == 1:
            # Key includes the lot so a new selection starts at that lot's full amount.
            quantity_input = st.text_input(
                "Quantity to sell",
                value=ledger.qty_str(selected_lots[0].quantity),
                key=f"sell_qty_{selected_lots[0].id}",
            )
        submitted = st.form_submit_button("Record sale")

    if not submitted:
        return
    if not selected_lots:
        st.sidebar.error("Select at least one lot in the table.")
        return
    if sale_date is None:
        st.sidebar.error("Select a sale date.")
        return
    if proceeds_input <= 0:
        st.sidebar.error("Enter the sale proceeds.")
        return

    try:
        quantity = (
            parse_sale_quantity(selected_lots[0], quantity_input)
            if len(selected_lots) == 1 and quantity_input is not None
            else None
        )
        drafts = ledger.allocations_for_lots(selected_lots, quantity=quantity)
        with ledger.open_db() as conn:
            disposal_id = ledger.record_sale(
                conn,
                sold_on=sale_date,
                venue=sale_venue,
                proceeds=ledger.D(f"{proceeds_input:.2f}"),
                allocations=drafts,
            )
    except ledger.LedgerError as exc:
        st.sidebar.error(str(exc))
    else:
        st.session_state["sale_notice"] = f"Recorded sale {disposal_id}."
        st.session_state["clear_positions"] = True
        st.session_state["clear_sale_proceeds"] = True
        st.rerun()


def main() -> None:
    """Main application entry point."""
    st.set_page_config(page_title="BTC Tax Tracker", layout="wide")
    st.title("Bitcoin Tax Tracker")

    if st.session_state.pop("clear_positions", False):
        _clear_positions_state()
    if st.session_state.pop("clear_sale_proceeds", False):
        st.session_state["sale_proceeds"] = 0.0

    if not ledger_ready():
        st.error(_unready_ledger_message())
        return
    lots = load_lots()
    df = lots_frame(lots)

    notice = st.session_state.pop("sale_notice", None)
    if notice:
        st.success(notice)
    sales = load_sales()
    if df.empty:
        st.error("The ledger has no open lots.")
        render_revert(sales)
        return
    lots_by_id = {lot.id: lot for lot in lots}

    # --- Sidebar Setup ---
    st.sidebar.header("Controls")
    hide_metrics = st.sidebar.toggle("Privacy Mode", value=False)

    if "current_price" not in st.session_state:
        price, is_live = fetch_btc_price()
        st.session_state.current_price = price
        st.session_state.btc_price_is_fallback = not is_live

    st.sidebar.number_input(
        "Current BTC Price (USD)",
        min_value=0.0,
        step=1.0,
        format="%.0f",
        key="current_price",
    )
    if st.session_state.get("btc_price_is_fallback"):
        st.sidebar.caption(f"Live price unavailable; defaulted to ${DEFAULT_BTC_PRICE:,.0f}.")
    current_price = st.session_state.current_price

    st.sidebar.subheader("Filter by Exchange")
    exchange_totals = df.groupby("Exchange")["Quantity"].sum().sort_values(ascending=False)
    selected_exchanges = [
        ex for ex in exchange_totals.index if st.sidebar.checkbox(ex, value=True)
    ]

    st.sidebar.subheader("Filter by Holding Period")
    show_short_term = st.sidebar.checkbox("Short-Term (≤ 1 year)", value=True)
    show_long_term = st.sidebar.checkbox("Long-Term (> 1 year)", value=True)

    # --- Data Processing ---
    filtered_df = df[df["Exchange"].isin(selected_exchanges)].copy()

    filtered_df = filter_holding_period(
        filtered_df,
        show_short_term=show_short_term,
        show_long_term=show_long_term,
    )

    processed_df = calculate_metrics(filtered_df, current_price)

    render_overview(processed_df, hide_metrics)
    selected_ids = render_positions(processed_df, hide_metrics)
    selected_lots = [lots_by_id[lot_id] for lot_id in selected_ids if lot_id in lots_by_id]

    render_record_sale(selected_lots)
    render_revert(sales)


if __name__ == "__main__":
    main()
