"""Stored government bond yields dashboard tests."""

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

from dashboards import government_bond_yields_dashboard as dashboard
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from asx_financials.infrastructure.persistence.schema import (
    government_bond_yield_progress,
    government_bond_yields,
)


def test_load_yields_separates_country_and_source() -> None:
    db = create_engine("sqlite://")
    government_bond_yields.create(db)
    government_bond_yield_progress.create(db)
    stamp = datetime(2026, 12, 15, tzinfo=UTC)
    with db.begin() as connection:
        connection.execute(
            government_bond_yields.insert(),
            [
                dict(
                    country=country,
                    tenor_years=tenor,
                    source=source,
                    source_series=symbol,
                    observation_date=day,
                    yield_percent=value,
                    fetched_at=stamp,
                )
                for country, tenor, source, symbol, day, value in (
                    ("US", 2, "FRED", "DGS2", date(2026, 12, 12), Decimal("3.01")),
                    ("US", 2, "FRED", "DGS2", date(2026, 12, 15), Decimal("3.02")),
                    ("US", 10, "FRED", "DGS10", date(2026, 12, 12), Decimal("4.1")),
                    (
                        "US",
                        2,
                        "Trading Economics",
                        "USGG2YR:IND",
                        date(2026, 12, 15),
                        Decimal("3.2"),
                    ),
                    ("AU", 2, "RBA", "FCMYGBAG2D", date(2026, 12, 15), Decimal("3.3")),
                )
            ],
        )
        connection.execute(
            government_bond_yield_progress.insert(),
            [
                dict(
                    source=source,
                    source_series=symbol,
                    last_observation_date=day,
                    checked_through=date(2026, 12, 15),
                    completed_at=stamp,
                )
                for source, symbol, day in (
                    ("FRED", "DGS2", date(2026, 12, 15)),
                    ("FRED", "DGS10", date(2026, 12, 12)),
                    ("Trading Economics", "USGG2YR:IND", date(2026, 12, 15)),
                )
            ],
        )

    rows, progress = dashboard.load_yields(db, "US", "FRED")
    assert rows == [
        ("DGS2", 2, date(2026, 12, 12), Decimal("3.01000000")),
        ("DGS10", 10, date(2026, 12, 12), Decimal("4.10000000")),
        ("DGS2", 2, date(2026, 12, 15), Decimal("3.02000000")),
    ]
    assert {symbol: (last, through) for symbol, last, through in progress} == {
        "DGS2": (date(2026, 12, 15), date(2026, 12, 15)),
        "DGS10": (date(2026, 12, 12), date(2026, 12, 15)),
    }
    assert [row[0] for row in dashboard.load_yields(db, "US", "Trading Economics")[0]] == [
        "USGG2YR:IND"
    ]
    assert dashboard.load_yields(db, "AU", "Trading Economics") == ([], [])


def test_show_yields_uses_latest_date_per_tenor_and_preserves_history() -> None:
    rows = [
        ("DGS2", 2, date(2026, 12, 12), Decimal("3.0")),
        ("DGS10", 10, date(2026, 12, 12), Decimal("4.0")),
        ("DGS2", 2, date(2026, 12, 15), Decimal("3.1")),
    ]
    with patch.object(dashboard, "st") as streamlit:
        streamlit.selectbox.return_value = 2
        streamlit.radio.return_value = "1y"
        dashboard.show_yields(rows, [("DGS10", date(2026, 12, 12), date(2026, 12, 15))], "FRED")

    latest = streamlit.dataframe.call_args_list[0].args[0]
    assert latest["Observation date"].tolist() == [date(2026, 12, 15), date(2026, 12, 12)]
    assert latest["Checked through"].tolist()[1] == date(2026, 12, 15)
    chart = streamlit.plotly_chart.call_args.args[0]
    assert [trace.name for trace in chart.data] == ["2y (DGS2)", "10y (DGS10)"]
    assert [trace.x for trace in chart.data] == [
        (date(2026, 12, 12), date(2026, 12, 15)),
        (date(2026, 12, 12),),
    ]
    assert all(not trace.connectgaps for trace in chart.data)
    history = streamlit.dataframe.call_args_list[1].args[0]
    assert history["Date"].tolist() == [date(2026, 12, 15), date(2026, 12, 12)]


def test_history_range_reanchors_to_latest_observation_after_all() -> None:
    rows = [
        ("DGS2", 2, date(2013, 5, 20), Decimal("2.0")),
        ("DGS2", 2, date(2026, 12, 9), Decimal("3.0")),
    ]
    all_range = dashboard.yield_chart(rows, "All").layout.xaxis.range
    one_year = dashboard.yield_chart(rows, "1y").layout.xaxis.range
    four_year = dashboard.yield_chart(rows, "4y").layout.xaxis.range

    assert all_range == (date(2013, 5, 20), date(2026, 12, 9))
    assert one_year == (dashboard.pd.Timestamp("2025-12-09"), date(2026, 12, 9))
    assert four_year == (dashboard.pd.Timestamp("2022-12-09"), date(2026, 12, 9))


def test_empty_yields_have_no_chart() -> None:
    with patch.object(dashboard, "st") as streamlit:
        dashboard.show_yields([], [], "RBA")

    streamlit.info.assert_called_once()
    streamlit.plotly_chart.assert_not_called()


def test_database_errors_are_visible() -> None:
    with (
        patch.object(dashboard, "st") as streamlit,
        patch.object(dashboard, "engine") as engine,
        patch.object(
            dashboard, "load_yields", side_effect=OperationalError("SELECT", {}, Exception())
        ),
    ):
        streamlit.selectbox.side_effect = ["US", "FRED"]
        dashboard.main()

    engine.assert_called_once()
    streamlit.error.assert_called_once()
    streamlit.plotly_chart.assert_not_called()
