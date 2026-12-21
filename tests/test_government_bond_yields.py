"""Official-history parsing, chart validation, and independent retry behavior."""

import base64
import gzip
import json
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, Mock

import pytest
from workflows import government_bond_yields as bonds


def response(content: bytes = b"", payload: object = None) -> Mock:
    return Mock(content=content, json=Mock(return_value=payload))


def test_fred_skips_missing_observations_and_checks_series_header() -> None:
    session = Mock()
    session.get.return_value = response(b"observation_date,DGS2\n2026-01-01,.\n2026-01-02,4.2\n")
    assert bonds.fred_rows(session, bonds.SERIES[0]) == [(date(2026, 1, 2), Decimal("4.2"))]
    session.get.return_value = response(b"observation_date,DGS3\n2026-01-02,4.2\n")
    with pytest.raises(ValueError, match="headers"):
        bonds.fred_rows(session, bonds.SERIES[0])


def test_fred_table_fallback_preserves_history_and_skips_holidays() -> None:
    session = Mock()
    denied = bonds.requests.HTTPError(response=Mock(status_code=403))
    page = Mock(text="""<td>DGS2</td><td>2025-12-31 to 2026-01-02</td>
        <th scope="row">2025-12-31</th><td> 4.1</td>
        #2026-01-01| .
        #2026-01-02| 4.2
    """)
    session.get.side_effect = [denied, page]
    assert bonds.fred_rows(session, bonds.SERIES[0]) == [
        (date(2025, 12, 31), Decimal("4.1")),
        (date(2026, 1, 2), Decimal("4.2")),
    ]


def test_rba_uses_series_ids_and_allows_missing_trailing_cells() -> None:
    csv = (
        "F2 CAPITAL MARKET YIELDS - GOVERNMENT BONDS\n"
        "Units,Per cent per annum,Per cent per annum,Per cent per annum,Per cent per annum\n"
        "Series ID,FCMYGBAG2D,FCMYGBAG3D,FCMYGBAG5D,FCMYGBAG10D\n"
        "01-Jan-2026,,,,4.5\n"
        "02-Jan-2026,3.1,3.2,3.3,4.6\n"
    )
    rows = bonds.rba_rows(response(csv.encode("cp1252")))
    assert rows["FCMYGBAG2D"] == [(date(2026, 1, 2), Decimal("3.1"))]
    assert rows["FCMYGBAG10D"][0] == (date(2026, 1, 1), Decimal("4.5"))
    with pytest.raises(ValueError, match="bond IDs"):
        bonds.rba_rows(response(csv.replace("FCMYGBAG3D", "WRONG").encode("cp1252")))


def chart(payload: dict[str, object]) -> Mock:
    raw = gzip.compress(json.dumps(payload).encode())
    encoded = base64.b64encode(
        bytes(value ^ bonds.CHART_KEY[i % len(bonds.CHART_KEY)] for i, value in enumerate(raw))
    ).decode()
    return response(payload=encoded)


def test_chart_decoding_rejects_aggregates_and_bad_yields() -> None:
    payload: dict[str, object] = {
        "span": "4y",
        "agr": "1d",
        "series": [
            {
                "symbol": "GACGB10:IND",
                "unit": "percent",
                "data": [[1767225600, 4.25, None, None]],
            }
        ],
    }
    assert bonds.chart_rows(chart(payload), "GACGB10:IND") == [(date(2026, 1, 1), Decimal("4.25"))]
    payload["agr"] = "1w"
    with pytest.raises(ValueError, match="not daily"):
        bonds.chart_rows(chart(payload), "GACGB10:IND")
    payload["agr"] = "1d"
    payload["series"][0]["data"][0][1] = "NaN"  # type: ignore[index]
    with pytest.raises(ValueError, match="Non-finite"):
        bonds.chart_rows(chart(payload), "GACGB10:IND")


def test_collection_checks_each_tenor_and_fails_if_one_series_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bonds, "SERIES", bonds.SERIES[:2])
    monkeypatch.setattr(bonds, "_progress", Mock(return_value=None))
    monkeypatch.setattr(
        bonds,
        "chart_rows",
        Mock(
            side_effect=[
                [(date(2026, 1, 2), Decimal("4"))],
                ValueError("invalid series"),
            ]
        ),
    )
    saved = Mock(return_value=1)
    monkeypatch.setattr(bonds, "save_rows", saved)
    with pytest.raises(RuntimeError, match="1 series"):
        bonds.collect(Mock(), Mock(), date(2026, 1, 2))
    assert saved.call_count == 1


def test_collection_rejects_history_outside_daily_chart_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bonds, "SERIES", bonds.SERIES[:1])
    monkeypatch.setattr(bonds, "_progress", Mock(return_value=(date(2022, 1, 1), date(2022, 1, 1))))
    monkeypatch.setattr(bonds, "chart_rows", Mock(return_value=[(date(2023, 1, 1), Decimal("4"))]))
    saved = Mock()
    monkeypatch.setattr(bonds, "save_rows", saved)
    with pytest.raises(RuntimeError, match="1 series"):
        bonds.collect(Mock(), Mock(), date(2023, 1, 2))
    saved.assert_not_called()


def test_missing_weekday_is_retryable_but_weekend_is_not_fabricated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bonds, "SERIES", bonds.SERIES[:1])
    monkeypatch.setattr(bonds, "_progress", Mock(return_value=None))
    monkeypatch.setattr(
        bonds, "chart_rows", Mock(return_value=[(date(2026, 1, 1), Decimal("4"))])
    )
    saved = Mock(return_value=1)
    monkeypatch.setattr(bonds, "save_rows", saved)
    with pytest.raises(RuntimeError, match="1 series"):
        bonds.collect(Mock(), Mock(), date(2026, 1, 2))
    saved.assert_not_called()
    bonds.collect(Mock(), Mock(), date(2026, 1, 3))
    assert saved.call_args.args[-1] == date(2026, 1, 3)


def test_authentication_failure_never_exposes_key() -> None:
    session = Mock()
    session.get.return_value = Mock(status_code=401)
    with pytest.raises(RuntimeError, match="HTTP 401") as exc:
        bonds._authenticate(session, "private-key")
    assert "private-key" not in str(exc.value)


def test_authentication_network_failure_does_not_log_secret_url() -> None:
    session = Mock()
    session.get.side_effect = bonds.requests.ConnectionError(
        "https://api.tradingeconomics.com/?c=private-key"
    )
    with pytest.raises(RuntimeError, match="network request failed") as exc:
        bonds._authenticate(session, "private-key")
    assert "private-key" not in str(exc.value)


@pytest.mark.parametrize("key", [None, ""])
def test_empty_credentials_allow_public_collection(
    monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    if key is None:
        monkeypatch.delenv("TRADING_ECONOMICS_API_KEY", raising=False)
    else:
        monkeypatch.setenv("TRADING_ECONOMICS_API_KEY", key)
    session = MagicMock()
    engine = Mock()
    monkeypatch.setattr(bonds.requests, "Session", Mock(return_value=session))
    monkeypatch.setattr(bonds, "create_engine", Mock(return_value=engine))
    refresh = Mock()
    collect = Mock()
    monkeypatch.setattr(bonds, "refresh_official", refresh)
    monkeypatch.setattr(bonds, "collect", collect)
    bonds.run()
    session.get.assert_not_called()
    refresh.assert_called_once()
    collect.assert_called_once()
    engine.dispose.assert_called_once()


def test_refresh_picks_up_delayed_publications(monkeypatch: pytest.MonkeyPatch) -> None:
    series = (bonds.SERIES[0], *bonds.SERIES[4:])
    monkeypatch.setattr(bonds, "SERIES", series)
    days = [date(2026, 1, i) for i in range(1, 6)]
    rows = [(day, Decimal("4")) for day in days]
    monkeypatch.setattr(bonds, "_progress", Mock(return_value=(days[1], days[2])))
    monkeypatch.setattr(bonds, "fred_rows", Mock(return_value=rows))
    rba = Mock(return_value={s.official: rows for s in series[1:]})
    monkeypatch.setattr(bonds, "rba_rows", rba)
    save = Mock()
    monkeypatch.setattr(bonds, "save_rows", save)
    bonds.refresh_official(Mock(), Mock(), days[3])
    rba.assert_called_once()
    assert save.call_count == len(series)
    for call in save.call_args_list:
        assert call.args[4:] == (rows[1:4], days[3])


def test_refresh_retries_only_unfinished_tenors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bonds, "SERIES", (bonds.SERIES[0], bonds.SERIES[1]))
    monkeypatch.setattr(
        bonds,
        "_progress",
        Mock(side_effect=[
            (date(2026, 1, 1), date(2026, 1, 1)),
            None,
        ]),
    )
    fetch = Mock(return_value=[(date(2026, 1, 1), Decimal("4"))])
    monkeypatch.setattr(bonds, "fred_rows", fetch)
    save = Mock()
    monkeypatch.setattr(bonds, "save_rows", save)
    bonds.refresh_official(Mock(), Mock(), date(2026, 1, 1))
    fetch.assert_called_once()
    assert fetch.call_args.args[1] == bonds.SERIES[1]
    assert save.call_args.args[3] == "DGS3"
