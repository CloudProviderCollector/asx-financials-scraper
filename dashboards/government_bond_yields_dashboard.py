"""Read-only government bond benchmark yields."""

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
from asx_financials.infrastructure.persistence.schema import government_bond_yields

LOGGER = logging.getLogger(__name__)
COUNTRIES = (("US", "United States"), ("AU", "Australia"))
OFFICIAL_SOURCES = {"US": "FRED", "AU": "RBA"}

type YieldRow = tuple[str, int, date, Decimal]


@st.cache_resource
def engine() -> Engine:
    return create_engine(
        get_settings().database_url, pool_pre_ping=True, connect_args={"connect_timeout": 5}
    )


def load_yields(db: Engine) -> list[YieldRow]:
    yields = government_bond_yields
    with db.connect() as connection:
        rows = [
            (row.country, row.tenor_years, row.observation_date, row.source, row.yield_percent)
            for row in connection.execute(
                select(
                    yields.c.country,
                    yields.c.tenor_years,
                    yields.c.observation_date,
                    yields.c.source,
                    yields.c.yield_percent,
                ).where(
                    yields.c.country.in_(OFFICIAL_SOURCES),
                    yields.c.source.in_((*OFFICIAL_SOURCES.values(), "Trading Economics")),
                )
            )
        ]
    by_date: dict[tuple[str, int, date], tuple[str, Decimal]] = {}
    for country, tenor, day, source, value in rows:
        key = (country, tenor, day)
        if key not in by_date or source == OFFICIAL_SOURCES[country]:
            by_date[key] = (source, value)
    return [
        (country, tenor, day, by_date[(country, tenor, day)][1])
        for country, tenor, day in sorted(by_date, key=lambda key: (key[0], key[2], key[1]))
    ]


def _axis_ranges(rows: list[YieldRow], period: str) -> tuple[list[date], list[float]]:
    latest = max(row[2] for row in rows)
    if period == "max":
        start = min(row[2] for row in rows)
    elif period in ("1y", "5y", "10y"):
        start = (pd.Timestamp(latest) - pd.DateOffset(years=int(period[:-1]))).date()
    else:
        raise ValueError(f"Unknown history range: {period}")
    visible = [float(value) for _, _, day, value in rows if start <= day <= latest]
    low, high = min(visible), max(visible)
    padding = max((high - low) * 0.05, 0.05)
    return [start, latest], [low - padding, high + padding]


def yield_chart(rows: list[YieldRow]) -> go.Figure:
    by_tenor: dict[int, list[tuple[date, Decimal]]] = defaultdict(list)
    for _, tenor, day, value in rows:
        by_tenor[tenor].append((day, value))
    figure = go.Figure()
    for tenor, values in sorted(by_tenor.items()):
        figure.add_trace(
            go.Scatter(
                x=[day for day, _ in values],
                y=[float(value) for _, value in values],
                name=f"{tenor}y",
                mode="lines+markers",
                connectgaps=False,
            )
        )
    ranges = {period: _axis_ranges(rows, period) for period in ("1y", "5y", "10y", "max")}
    figure.update_xaxes(title_text="Observation date", range=ranges["1y"][0])
    figure.update_yaxes(title_text="Nominal benchmark yield (% p.a.)", range=ranges["1y"][1])
    figure.update_layout(
        hovermode="x unified",
        margin={"t": 65},
        updatemenus=[
            {
                "type": "buttons",
                "direction": "right",
                "x": 0,
                "y": 1.15,
                "buttons": [
                    {
                        "label": period,
                        "method": "relayout",
                        "args": [
                            {
                                "xaxis.range": x_range,
                                "yaxis.range": y_range,
                            }
                        ],
                    }
                    for period, (x_range, y_range) in ranges.items()
                ],
            }
        ],
    )
    return figure


def show_yields(rows: list[YieldRow], country: str) -> None:
    st.subheader(dict(COUNTRIES)[country])
    if not rows:
        st.info("No stored government bond yields for this country yet.")
        return

    latest: dict[int, tuple[date, Decimal]] = {}
    for _, tenor, day, value in rows:
        latest[tenor] = (day, value)
    st.markdown("**Latest observation by tenor**")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Tenor": f"{tenor}y",
                    "Observation date": day,
                    "Yield (% p.a.)": float(value),
                }
                for tenor, (day, value) in sorted(latest.items())
            ]
        ),
        hide_index=True,
        width="stretch",
    )
    st.markdown("**Historical yields**")
    st.plotly_chart(yield_chart(rows), width="stretch")
    tenor = st.selectbox(
        "Historical observations for tenor",
        sorted(latest),
        key=f"history-{country}",
    )
    st.dataframe(
        pd.DataFrame(
            [
                {"Date": day, "Yield (% p.a.)": float(value)}
                for _, years, day, value in reversed(rows)
                if years == tenor
            ]
        ),
        hide_index=True,
        width="stretch",
    )


def main() -> None:
    st.set_page_config(page_title="Government bond yields", layout="wide")
    st.title("Government bond yields")
    st.caption(
        "Nominal government bond benchmark yields, percent per annum. Stored observations "
        "are combined by country and tenor; when both feeds publish on the same date, "
        "the official FRED/RBA observation takes precedence. Different feeds can represent "
        "different benchmarks. Missing dates are not filled. These are yields, not bond "
        "prices or realized returns."
    )
    try:
        rows = load_yields(engine())
    except (SQLAlchemyError, OSError, ValueError):
        LOGGER.exception("Could not read stored government bond yields")
        st.error("Could not read PostgreSQL. Check DATABASE_URL and run Alembic migrations.")
        return
    for country, _ in COUNTRIES:
        show_yields([row for row in rows if row[0] == country], country)


if __name__ == "__main__":
    main()
