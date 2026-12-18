"""ASX 200 profile and daily price captures and request pacing."""

import csv
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from curl_cffi import requests
from workflows import asx_200_profiles_workflow as workflow


@pytest.fixture(autouse=True)
def capture_lease(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    lease = MagicMock()
    lease.assert_owned = Mock()
    lease.__enter__.return_value = lease
    monkeypatch.setattr(workflow, "CaptureLease", lambda engine: lease)
    return lease


def test_roster_is_resolved_from_repository_root() -> None:
    assert workflow.ROSTER.is_file()
    assert workflow.ROSTER.name == "asx200_20261218.csv"
    tickers = workflow.load_tickers(workflow.ROSTER)
    assert len(tickers) == 200
    assert {"BJY", "DVP", "XYZ"} <= set(tickers)
    added = {"DDR", "ELS", "SIQ", "SRL", "SSM", "SX2", "WBT"}
    assert added <= set(tickers)
    excluded = {"ASK", "EVT", "GNC", "GQG", "IFL", "NSR", "PNR", "QUB", "RWC", "TUA", "VAU", "XYX"}
    assert excluded.isdisjoint(tickers)
    with workflow.ROSTER.with_name("asx200_20261201.csv").open(newline="") as source:
        original = list(csv.DictReader(source))
    with workflow.ROSTER.open(newline="") as source:
        active = list(csv.DictReader(source))
    removed = {"EVT", "GNC", "GQG", "PNR", "RWC", "TUA"}
    assert {row["ticker"]: row for row in active if row["ticker"] not in added} == {
        row["ticker"]: row for row in original if row["ticker"] not in removed
    }
    new_sources = {
        row["ticker"]: (row["added"], row["source"]) for row in active if row["ticker"] in added
    }
    assert new_sources["DDR"] == ("2026-11-18", "sp_asx200_20261111")
    assert new_sources["SX2"] == ("2026-12-08", "sp_asx200_20261202")
    assert {new_sources[ticker] for ticker in added - {"DDR", "SX2"}} == {
        ("2026-09-21", "sp_asx200_20260904")
    }


class AfterClose(datetime):
    @classmethod
    def now(cls, tz: object = None) -> datetime:
        return datetime(2026, 11, 12, 17, 5, tzinfo=workflow.SYDNEY).astimezone(UTC)


def test_capture_rejects_asx_300_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workflow, "load_tickers", lambda path: [f"T{i:03}" for i in range(300)])
    with pytest.raises(ValueError, match="Active ASX 200 roster must contain exactly 200 tickers"):
        workflow.capture(Mock(), datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY))


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        (datetime(2026, 11, 12, 16, tzinfo=workflow.SYDNEY), None),
        (datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY), "2026-11-12"),
        (datetime(2026, 6, 12, 17, tzinfo=workflow.SYDNEY), "2026-06-12"),
        (datetime(2026, 11, 14, 17, tzinfo=workflow.SYDNEY), None),
        (datetime(2026, 11, 13, 0, tzinfo=workflow.SYDNEY), None),
    ],
)
def test_capture_only_after_close_on_current_session(
    timestamp: datetime, expected: str | None
) -> None:
    day = workflow.session_today(timestamp.astimezone(UTC))
    assert (day.isoformat() if day else None) == expected


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        (datetime(2026, 11, 12, 16, tzinfo=workflow.SYDNEY), date(2026, 11, 11)),
        (datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY), date(2026, 11, 12)),
        (datetime(2026, 11, 13, 16, tzinfo=workflow.SYDNEY), date(2026, 11, 12)),
        (datetime(2026, 11, 15, 20, tzinfo=workflow.SYDNEY), date(2026, 11, 13)),
        (datetime(2026, 11, 16, 17, tzinfo=workflow.SYDNEY), date(2026, 11, 16)),
    ],
)
def test_latest_closed_session_tracks_last_asx_5pm(timestamp: datetime, expected: date) -> None:
    assert workflow.latest_closed_session(timestamp) == expected


def test_http_requests_are_spaced_ten_seconds_including_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = [0.0]
    sent: list[float] = []
    monkeypatch.setattr(workflow.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(
        workflow.time, "sleep", lambda duration: elapsed.__setitem__(0, elapsed[0] + duration)
    )
    monkeypatch.setattr(
        requests.Session, "request", lambda *args, **kwargs: sent.append(elapsed[0])
    )

    with workflow.PacedSession() as session:
        session.request("GET", "https://example.test/one")
        elapsed[0] = 2.0
        session.request("GET", "https://example.test/retry")
        elapsed[0] = 13.0
        session.request("GET", "https://example.test/next")
    assert sent == [0.0, 10.0, 20.0]


def test_paced_session_aborts_after_host_sleep_before_next_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = [0.0]
    sent: list[str] = []
    monkeypatch.setattr(workflow.time, "time", lambda: elapsed[0])
    monkeypatch.setattr(workflow.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(requests.Session, "request", lambda *args, **kwargs: sent.append(args[1]))
    with workflow.PacedSession() as session:
        session.request("GET", "first")
        elapsed[0] = workflow.MAX_PAUSE_SECONDS + 1
        with pytest.raises(workflow.CaptureInterruptedError, match="aborting to release lease"):
            session.request("GET", "second")
    assert sent == ["GET"]


def test_paced_session_aborts_when_request_returns_after_long_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = [0.0]
    monkeypatch.setattr(workflow.time, "time", lambda: elapsed[0])
    monkeypatch.setattr(workflow.time, "monotonic", lambda: elapsed[0])

    def long_request(*args: object, **kwargs: object) -> object:
        elapsed[0] = workflow.MAX_PAUSE_SECONDS + 1
        return Mock()

    monkeypatch.setattr(requests.Session, "request", long_request)
    with workflow.PacedSession() as session:
        with pytest.raises(workflow.CaptureInterruptedError, match="aborting to release lease"):
            session.request("GET", "first")


def test_completed_profiles_only_count_after_market_close() -> None:
    engine = MagicMock()
    workflow.completed_tickers(engine, date(2026, 11, 12))
    query = engine.connect.return_value.__enter__.return_value.scalars.call_args.args[0]
    bounds = [value for value in query.compile().params.values() if isinstance(value, datetime)]
    assert sorted(bounds) == [
        datetime(2026, 11, 12, 6, tzinfo=UTC),
        datetime(2026, 11, 12, 13, tzinfo=UTC),
    ]


def test_resume_requires_both_profile_and_daily_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = MagicMock()
    store = Mock()
    provider = Mock()
    provider.fetch_profile.return_value = SimpleNamespace(
        company_profile=SimpleNamespace(
            fetched_at_utc=datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY)
        ),
        raw_payloads=[Mock()],
    )
    monkeypatch.setattr(
        workflow, "load_tickers", lambda path: ["BHP", "CBA"] + [f"T{i:03}" for i in range(198)]
    )
    monkeypatch.setattr(
        workflow,
        "completed_tickers",
        lambda engine, day: {"BHP", "CBA", *[f"T{i:03}" for i in range(198)]},
    )
    monkeypatch.setattr(
        workflow,
        "completed_price_tickers",
        lambda engine, day: {"BHP", *[f"T{i:03}" for i in range(198)]},
    )
    monkeypatch.setattr(
        workflow,
        "completed_session_tickers",
        lambda engine, day: {"BHP", *[f"T{i:03}" for i in range(198)]},
    )
    price_bar = Mock()
    provider.fetch_daily_price.return_value = price_bar
    monkeypatch.setattr(workflow, "PostgresFinancialDataStore", lambda engine, lease: store)
    monkeypatch.setattr(workflow, "YFinanceProvider", lambda: provider)
    monkeypatch.setattr(workflow, "PacedSession", MagicMock())
    monkeypatch.setattr(workflow, "datetime", AfterClose)

    assert workflow.capture(engine, datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY)) == 1
    assert provider.fetch_profile.call_args.args[0].value == "CBA"
    assert provider.fetch_daily_price.call_args.args[:2][1] == date(2026, 11, 12)
    assert store.complete_ingestion_run.call_args.kwargs["daily_price_bars"] == [price_bar]
    assert (
        store.complete_ingestion_run.call_args.kwargs["raw_payloads"]
        == provider.fetch_profile.return_value.raw_payloads
    )
    assert store.complete_ingestion_run.call_args.kwargs["statement_snapshots"] == []
    assert store.complete_ingestion_run.called


def test_completed_price_tickers_only_reads_target_session() -> None:
    engine = MagicMock()
    workflow.completed_price_tickers(engine, date(2026, 11, 12))
    query = engine.connect.return_value.__enter__.return_value.scalars.call_args.args[0]
    assert date(2026, 11, 12) in query.compile().params.values()
    assert "daily_prices.volume IS NOT NULL" in str(query)
    assert "daily_prices.close IS NOT NULL" in str(query)


def test_completed_session_requires_mapped_or_same_day_profile_and_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value.scalars.return_value = ["BHP"]
    monkeypatch.setattr(workflow, "completed_tickers", lambda engine, day: {"CBA"})
    monkeypatch.setattr(workflow, "completed_price_tickers", lambda engine, day: {"BHP", "ZIP"})
    assert workflow.completed_session_tickers(engine, date(2026, 11, 12)) == {"BHP"}


def test_failed_profile_remains_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = MagicMock()
    store = Mock()
    provider = Mock()
    provider.fetch_profile.return_value = SimpleNamespace(company_profile=None)
    completed = {f"T{i:03}" for i in range(199)}
    monkeypatch.setattr(workflow, "load_tickers", lambda path: ["CBA", *completed])
    monkeypatch.setattr(workflow, "completed_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "completed_price_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "completed_session_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "PostgresFinancialDataStore", lambda engine, lease: store)
    monkeypatch.setattr(workflow, "YFinanceProvider", lambda: provider)
    monkeypatch.setattr(workflow, "PacedSession", MagicMock())
    monkeypatch.setattr(workflow, "datetime", AfterClose)

    with pytest.raises(RuntimeError, match=r"Captured 0/1.*no company profile"):
        workflow.capture(engine, datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY))
    store.mark_ingestion_run_failed.assert_called_once()
    store.complete_ingestion_run.assert_not_called()


def test_late_profile_requires_price_and_maps_to_last_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = MagicMock()
    store = Mock()
    provider = Mock()
    provider.fetch_profile.return_value = SimpleNamespace(
        company_profile=SimpleNamespace(
            fetched_at_utc=datetime(2026, 11, 13, 12, tzinfo=workflow.SYDNEY),
            profile_payload={
                "regularMarketTime": datetime(2026, 11, 12, 15, tzinfo=workflow.SYDNEY).timestamp()
            },
        ),
        raw_payloads=[],
    )
    completed = {f"T{i:03}" for i in range(199)}
    monkeypatch.setattr(workflow, "load_tickers", lambda path: ["CBA", *completed])
    monkeypatch.setattr(workflow, "completed_session_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "PostgresFinancialDataStore", lambda engine, lease: store)
    monkeypatch.setattr(workflow, "YFinanceProvider", lambda: provider)
    monkeypatch.setattr(workflow, "PacedSession", MagicMock())

    class NextDay(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return datetime(2026, 11, 13, 12, tzinfo=workflow.SYDNEY).astimezone(UTC)

    monkeypatch.setattr(workflow, "datetime", NextDay)
    assert workflow.capture(engine, NextDay.now()) == 1
    provider.fetch_daily_price.assert_called_once()
    assert provider.fetch_daily_price.call_args.args[1] == date(2026, 11, 12)
    store.complete_ingestion_run.assert_called_once()
    assert store.complete_ingestion_run.call_args.kwargs["daily_price_bars"]
    connection = engine.begin.return_value.__enter__.return_value
    assert connection.execute.called
    assert "ON CONFLICT (session_date, ticker) DO UPDATE" in str(
        connection.execute.call_args.args[0]
    )


def test_late_stale_quote_cannot_be_mapped(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = MagicMock()
    store = Mock()
    provider = Mock()
    provider.fetch_profile.return_value = SimpleNamespace(
        company_profile=SimpleNamespace(
            fetched_at_utc=datetime(2026, 11, 30, 10, tzinfo=workflow.SYDNEY),
            profile_payload={
                "regularMarketTime": datetime(2026, 11, 17, tzinfo=workflow.SYDNEY).timestamp()
            },
        )
    )
    completed = {f"T{i:03}" for i in range(199)}
    monkeypatch.setattr(workflow, "load_tickers", lambda path: ["ZIP", *completed])
    monkeypatch.setattr(workflow, "completed_session_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "PostgresFinancialDataStore", lambda engine, lease: store)
    monkeypatch.setattr(workflow, "YFinanceProvider", lambda: provider)
    monkeypatch.setattr(workflow, "PacedSession", MagicMock())

    class MondayMorning(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return datetime(2026, 11, 30, 10, tzinfo=workflow.SYDNEY).astimezone(UTC)

    monkeypatch.setattr(workflow, "datetime", MondayMorning)
    with pytest.raises(RuntimeError, match="quote date 2026-11-17"):
        workflow.capture(engine, MondayMorning.now())
    provider.fetch_daily_price.assert_not_called()
    store.complete_ingestion_run.assert_not_called()
    store.mark_ingestion_run_failed.assert_called_once()


def test_capture_rejects_outdated_target_before_acquiring_lease(
    capture_lease: MagicMock,
) -> None:
    with pytest.raises(ValueError, match="latest closed ASX session"):
        workflow.capture(
            Mock(),
            datetime(2026, 11, 13, 17, tzinfo=workflow.SYDNEY),
            date(2026, 11, 12),
        )
    capture_lease.__enter__.assert_not_called()


def test_missing_daily_price_fails_without_saving_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = MagicMock()
    store = Mock()
    provider = Mock()
    provider.fetch_profile.return_value = SimpleNamespace(
        company_profile=SimpleNamespace(
            fetched_at_utc=datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY)
        )
    )
    provider.fetch_daily_price.side_effect = ValueError("no daily price and volume")
    completed = {f"T{i:03}" for i in range(199)}
    monkeypatch.setattr(workflow, "load_tickers", lambda path: ["CBA", *completed])
    monkeypatch.setattr(workflow, "completed_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "completed_price_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "completed_session_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "PostgresFinancialDataStore", lambda engine, lease: store)
    monkeypatch.setattr(workflow, "YFinanceProvider", lambda: provider)
    monkeypatch.setattr(workflow, "PacedSession", MagicMock())
    monkeypatch.setattr(workflow, "datetime", AfterClose)

    with pytest.raises(RuntimeError, match=r"Captured 0/1.*no daily price and volume"):
        workflow.capture(engine, datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY))
    store.mark_ingestion_run_failed.assert_called_once()
    store.complete_ingestion_run.assert_not_called()


@pytest.mark.parametrize("error", [ValueError("no profile"), RuntimeError("Yahoo DNS failed")])
def test_capture_continues_after_ticker_fetch_failure(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    engine = MagicMock()
    store = Mock()
    provider = Mock()
    provider.fetch_profile.side_effect = [
        error,
        SimpleNamespace(
            company_profile=SimpleNamespace(
                fetched_at_utc=datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY)
            ),
            raw_payloads=[],
        ),
    ]
    completed = {f"T{i:03}" for i in range(198)}
    monkeypatch.setattr(workflow, "load_tickers", lambda path: ["CBA", "BHP", *completed])
    monkeypatch.setattr(workflow, "completed_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "completed_price_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "completed_session_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "PostgresFinancialDataStore", lambda engine, lease: store)
    monkeypatch.setattr(workflow, "YFinanceProvider", lambda: provider)
    monkeypatch.setattr(workflow, "PacedSession", MagicMock())
    monkeypatch.setattr(workflow, "datetime", AfterClose)

    with pytest.raises(RuntimeError, match=r"Captured 1/2.*1 failed: CBA"):
        workflow.capture(engine, datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY))
    assert provider.fetch_profile.call_count == 2
    store.mark_ingestion_run_failed.assert_called_once()
    store.complete_ingestion_run.assert_called_once()
    assert store.complete_ingestion_run.call_args.kwargs["ticker"].value == "BHP"


def test_capture_stops_on_database_write_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = MagicMock()
    store = Mock()
    store.complete_ingestion_run.side_effect = RuntimeError("database unavailable")
    provider = Mock()
    provider.fetch_profile.return_value = SimpleNamespace(
        company_profile=SimpleNamespace(
            fetched_at_utc=datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY)
        ),
        raw_payloads=[],
    )
    completed = {f"T{i:03}" for i in range(198)}
    monkeypatch.setattr(workflow, "load_tickers", lambda path: ["CBA", "BHP", *completed])
    monkeypatch.setattr(workflow, "completed_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "completed_price_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "completed_session_tickers", lambda engine, day: completed)
    monkeypatch.setattr(workflow, "PostgresFinancialDataStore", lambda engine, lease: store)
    monkeypatch.setattr(workflow, "YFinanceProvider", lambda: provider)
    monkeypatch.setattr(workflow, "PacedSession", MagicMock())
    monkeypatch.setattr(workflow, "datetime", AfterClose)

    with pytest.raises(RuntimeError, match="database unavailable"):
        workflow.capture(engine, datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY))
    provider.fetch_profile.assert_called_once()
    store.mark_ingestion_run_failed.assert_called_once()


def test_capture_releases_lease_after_pause(
    monkeypatch: pytest.MonkeyPatch, capture_lease: MagicMock
) -> None:
    engine = MagicMock()
    store = Mock()
    provider = Mock()
    session = MagicMock()
    session.__enter__.return_value = session
    session.check_awake.side_effect = [
        None,
        workflow.CaptureInterruptedError("capture paused"),
        workflow.CaptureInterruptedError("capture paused"),
    ]
    monkeypatch.setattr(workflow, "load_tickers", lambda path: ["CBA"] * 200)
    monkeypatch.setattr(workflow, "completed_tickers", lambda engine, day: set())
    monkeypatch.setattr(workflow, "completed_price_tickers", lambda engine, day: set())
    monkeypatch.setattr(workflow, "completed_session_tickers", lambda engine, day: set())
    monkeypatch.setattr(workflow, "PostgresFinancialDataStore", lambda engine, lease: store)
    monkeypatch.setattr(workflow, "YFinanceProvider", lambda: provider)
    monkeypatch.setattr(workflow, "PacedSession", lambda: session)
    monkeypatch.setattr(workflow, "datetime", AfterClose)

    with pytest.raises(RuntimeError, match="capture paused"):
        workflow.capture(engine, datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY))
    store.mark_ingestion_run_failed.assert_not_called()
    store.complete_ingestion_run.assert_not_called()
    capture_lease.__exit__.assert_called_once()


def test_registers_independent_idempotent_capture_job() -> None:
    client = Mock()
    workflows: list[Mock] = []

    def factory(**kwargs: object) -> Mock:
        item = Mock()
        item.name = kwargs["name"]
        item.idempotency = kwargs["idempotency"]
        item.task.side_effect = lambda **kwargs: lambda callback: callback
        workflows.append(item)
        return item

    client.workflow.side_effect = factory
    assert workflow.register_workflows(client) is workflows[0]
    assert [item.name for item in workflows] == ["asx-200-profile-capture"]
    assert workflows[0].idempotency.key_expression == 'input.date + ":" + input.missing'
    assert workflows[0].task.call_args.kwargs["execution_timeout"].total_seconds() == 7 * 3600
