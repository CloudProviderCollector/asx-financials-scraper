"""Stored government bond yields dashboard tests."""

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import patch

from dashboards import government_bond_yields_dashboard as dashboard
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from asx_financials.infrastructure.persistence.schema import government_bond_yields


def test_load_yields_combines_sources_per_country_and_tenor() -> None:
    db = create_engine("sqlite://")
    government_bond_yields.create(db)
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
                    (
                        "US",
                        2,
                        "Trading Economics",
                        "USGG2YR:IND",
                        date(2026, 12, 15),
                        Decimal("3.2"),
                    ),
                    (
                        "US",
                        2,
                        "Trading Economics",
                        "USGG2YR:IND",
                        date(2026, 12, 16),
                        Decimal("3.3"),
                    ),
                    ("US", 10, "FRED", "DGS10", date(2026, 12, 12), Decimal("4.1")),
                    (
                        "AU",
                        2,
                        "Trading Economics",
                        "GACGB2Y:IND",
                        date(2026, 12, 15),
                        Decimal("3.4"),
                    ),
                    ("AU", 2, "RBA", "FCMYGBAG2D", date(2026, 12, 15), Decimal("3.3")),
                )
            ],
        )

    assert dashboard.load_yields(db) == [
        ("AU", 2, date(2026, 12, 15), Decimal("3.30000000")),
        ("US", 2, date(2026, 12, 12), Decimal("3.01000000")),
        ("US", 10, date(2026, 12, 12), Decimal("4.10000000")),
        ("US", 2, date(2026, 12, 15), Decimal("3.02000000")),
        ("US", 2, date(2026, 12, 16), Decimal("3.30000000")),
    ]


def test_main_renders_us_then_australia_without_country_or_source_selector() -> None:
    rows = [
        ("AU", 2, date(2026, 12, 15), Decimal("3.0")),
        ("US", 2, date(2026, 12, 15), Decimal("4.0")),
    ]
    with (
        patch.object(dashboard, "st") as streamlit,
        patch.object(dashboard, "engine") as engine,
        patch.object(dashboard, "load_yields", return_value=rows) as load,
        patch.object(dashboard, "show_yields") as show,
    ):
        streamlit.radio.return_value = "1y"
        dashboard.main()

    load.assert_called_once_with(engine.return_value)
    assert show.call_args_list[0].args == ([rows[1]], "US", "1y")
    assert show.call_args_list[1].args == ([rows[0]], "AU", "1y")
    streamlit.selectbox.assert_not_called()
    streamlit.radio.assert_called_once_with(
        "History range", ("1y", "5y", "10y", "max"), horizontal=True
    )


def test_show_yields_displays_latest_per_tenor_and_combined_history() -> None:
    rows = [
        ("US", 2, date(2026, 12, 12), Decimal("3.0")),
        ("US", 10, date(2026, 12, 12), Decimal("4.0")),
        ("US", 2, date(2026, 12, 15), Decimal("3.1")),
    ]
    with patch.object(dashboard, "st") as streamlit:
        streamlit.selectbox.return_value = 2
        dashboard.show_yields(rows, "US", "1y")

    streamlit.subheader.assert_called_once_with("United States")
    latest = streamlit.dataframe.call_args_list[0].args[0]
    assert latest["Observation date"].tolist() == [date(2026, 12, 15), date(2026, 12, 12)]
    assert latest["Tenor"].tolist() == ["2y", "10y"]
    assert latest.columns.tolist() == ["Tenor", "Observation date", "Yield (% p.a.)"]
    chart = streamlit.plotly_chart.call_args.args[0]
    assert [trace.name for trace in chart.data] == ["2y", "10y"]
    assert all(not trace.connectgaps for trace in chart.data)
    history = streamlit.dataframe.call_args_list[1].args[0]
    assert history["Date"].tolist() == [date(2026, 12, 15), date(2026, 12, 12)]
    assert history.columns.tolist() == ["Date", "Yield (% p.a.)"]
    assert streamlit.selectbox.call_args.kwargs["key"] == "history-US"


def test_range_reanchors_and_y_axis_fits_visible_observations() -> None:
    rows = [
        ("US", 2, date(2013, 5, 20), Decimal("-2")),
        ("US", 2, date(2017, 12, 9), Decimal("1")),
        ("US", 2, date(2021, 12, 9), Decimal("2")),
        ("US", 2, date(2025, 12, 9), Decimal("3")),
        ("US", 5, date(2026, 12, 9), Decimal("4")),
    ]
    all_chart = dashboard.yield_chart(rows, "max")
    one_year = dashboard.yield_chart(rows, "1y")
    five_year = dashboard.yield_chart(rows, "5y")
    ten_year = dashboard.yield_chart(rows, "10y")

    assert all_chart.layout.xaxis.range == (date(2013, 5, 20), date(2026, 12, 9))
    assert one_year.layout.xaxis.range == (date(2025, 12, 9), date(2026, 12, 9))
    assert five_year.layout.xaxis.range == (date(2021, 12, 9), date(2026, 12, 9))
    assert ten_year.layout.xaxis.range == (date(2016, 12, 9), date(2026, 12, 9))
    assert all_chart.layout.yaxis.range == (-2.3, 4.3)
    assert one_year.layout.yaxis.range == (2.95, 4.05)
    assert five_year.layout.yaxis.range == (1.9, 4.1)
    assert ten_year.layout.yaxis.range == (0.85, 4.15)
    assert [trace.x for trace in one_year.data] == [
        (date(2025, 12, 9),),
        (date(2026, 12, 9),),
    ]


def test_constant_visible_yield_still_has_nonzero_y_range() -> None:
    chart = dashboard.yield_chart([("AU", 2, date(2026, 12, 9), Decimal("3"))], "1y")
    assert chart.layout.yaxis.range == (2.95, 3.05)


def test_empty_country_has_no_chart_but_other_country_can_render() -> None:
    with patch.object(dashboard, "st") as streamlit:
        dashboard.show_yields([], "AU", "1y")

    streamlit.subheader.assert_called_once_with("Australia")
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
        dashboard.main()

    engine.assert_called_once()
    streamlit.error.assert_called_once()
    streamlit.plotly_chart.assert_not_called()
