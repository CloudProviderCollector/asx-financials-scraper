"""Read-only, source-separated government bond benchmark yields."""

import logging
from collections import defaultdict
from datetime import date
from decimal import Decimal

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.exc import SQLAlchemyError

from asx_financials.config import get_settings
from asx_financials.infrastructure.persistence.schema import (
    government_bond_yield_progress,
    government_bond_yields,
)

LOGGER = logging.getLogger(__name__)
COUNTRIES = {"AU": "Australia", "US": "United States"}

type YieldRow = tuple[str, int, date, Decimal]
type ProgressRow = tuple[str, date, date]


@st.cache_resource
def engine() -> Engine:
    return create_engine(
        get_settings().database_url, pool_pre_ping=True, connect_args={"connect_timeout": 5}
    )


def load_yields(db: Engine, country: str, source: str) -> tuple[list[YieldRow], list[ProgressRow]]:
    yields = government_bond_yields
    progress = government_bond_yield_progress
    with db.connect() as connection:
        rows = [
            (row.source_series, row.tenor_years, row.observation_date, row.yield_percent)
            for row in connection.execute(
                select(
                    yields.c.source_series,
                    yields.c.tenor_years,
                    yields.c.observation_date,
                    yields.c.yield_percent,
                )
                .where(yields.c.country == country, yields.c.source == source)
                .order_by(yields.c.observation_date, yields.c.tenor_years)
            )
        ]
        checkpoints = [
            (row.source_series, row.last_observation_date, row.checked_through)
            for row in connection.execute(
                select(
                    progress.c.source_series,
                    progress.c.last_observation_date,
                    progress.c.checked_through,
                ).where(
                    progress.c.source == source,
                    progress.c.source_series.in_({row[0] for row in rows}),
                )
            )
        ]
    return rows, checkpoints


def yield_chart(rows: list[YieldRow], period: str = "1y") -> go.Figure:
    by_series: dict[tuple[int, str], list[tuple[date, Decimal]]] = defaultdict(list)
    for symbol, tenor, day, value in rows:
        by_series[(tenor, symbol)].append((day, value))
    figure = go.Figure()
    for (tenor, symbol), values in sorted(by_series.items()):
        figure.add_trace(
            go.Scatter(
                x=[day for day, _ in values],
                y=[float(value) for _, value in values],
                name=f"{tenor}y ({symbol})",
                mode="lines+markers",
                connectgaps=False,
            )
        )
    latest = max(row[2] for row in rows)
    if period == "All":
        start = min(row[2] for row in rows)
    elif period in ("1y", "4y"):
        start = pd.Timestamp(latest) - pd.DateOffset(years=int(period[0]))
    else:
        raise ValueError(f"Unknown history range: {period}")
    figure.update_xaxes(
        title_text="Observation date",
        range=[start, latest],
    )
    figure.update_yaxes(title_text="Nominal benchmark yield (% p.a.)")
    figure.update_layout(hovermode="x unified")
    return figure


def show_yields(rows: list[YieldRow], checkpoints: list[ProgressRow], source: str) -> None:
    st.caption(
        f"{source} nominal government bond benchmark yields, percent per annum. "
        "Different sources can represent different benchmarks and are not combined. "
        "Dates are published observation dates; missing dates are not filled. "
        "These are yields, not bond prices or realized returns."
    )
    if not rows:
        st.info("No stored government bond yields for this country and source yet.")
        return

    latest: dict[tuple[int, str], tuple[date, Decimal]] = {}
    for symbol, tenor, day, value in rows:
        latest[(tenor, symbol)] = (day, value)
    status = {symbol: (last, through) for symbol, last, through in checkpoints}
    st.subheader("Latest observation by tenor")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Tenor": f"{tenor}y",
                    "Series": symbol,
                    "Observation date": day,
                    "Yield (% p.a.)": float(value),
                    "Checked through": status.get(symbol, (None, None))[1],
                }
                for (tenor, symbol), (day, value) in sorted(latest.items())
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    st.caption(
        "Each tenor shows its own latest published date. Checked through is the worker's "
        "last verified date, not necessarily a date with an observation."
    )
    st.subheader("Historical yields")
    period = st.radio("History range", ("1y", "4y", "All"), horizontal=True)
    st.plotly_chart(yield_chart(rows, period), width="stretch")
    tenor = st.selectbox("Historical observations for tenor", sorted({row[1] for row in rows}))
    st.dataframe(
        pd.DataFrame(
            [
                {"Date": day, "Series": symbol, "Yield (% p.a.)": float(value)}
                for symbol, years, day, value in reversed(rows)
                if years == tenor
            ]
        ),
        hide_index=True,
        width="stretch",
    )


def main() -> None:
    st.set_page_config(page_title="Government bond yields", layout="wide")
    st.title("Government bond yields")
    country = st.selectbox("Country", tuple(COUNTRIES), format_func=COUNTRIES.__getitem__)
    source = st.selectbox("Source", ("RBA" if country == "AU" else "FRED", "Trading Economics"))
    try:
        rows, checkpoints = load_yields(engine(), country, source)
    except (SQLAlchemyError, OSError, ValueError):
        LOGGER.exception("Could not read stored government bond yields")
        st.error("Could not read PostgreSQL. Check DATABASE_URL and run Alembic migrations.")
        return
    show_yields(rows, checkpoints, source)


if __name__ == "__main__":
    main()
