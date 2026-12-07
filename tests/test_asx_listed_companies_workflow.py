"""ASX listed-company snapshot comparison, scheduling and durable writes."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from workflows import asx_listed_companies_workflow as workflow


def csv_data(name: str = "BHP Group", stamp: str = "Monday", reverse: bool = False) -> bytes:
    rows = [
        f'"{name}","BHP","Materials"',
        '"Commonwealth Bank","CBA","Banks"',
    ]
    if reverse:
        rows.reverse()
    return (
        f"ASX listed companies as at {stamp}\n\n"
        "Company name,ASX code,GICS industry group\n" + "\n".join(rows) + "\n"
    ).encode()


def test_company_rows_ignore_preamble_and_row_order() -> None:
    assert workflow.company_rows(csv_data(stamp="Monday")) == workflow.company_rows(
        csv_data(stamp="Tuesday", reverse=True)
    )
    assert workflow.company_rows(csv_data())[0] == {
        "company_name": "BHP Group",
        "asx_code": "BHP",
        "gics_industry_group": "Materials",
    }


def test_snapshot_skips_unchanged_data_without_inserting() -> None:
    engine = MagicMock()
    connection = engine.begin.return_value.__enter__.return_value
    connection.execute.return_value.one_or_none.return_value = SimpleNamespace(
        content_hash=workflow.sha256(
            workflow.json.dumps(
                workflow.company_rows(csv_data(stamp="Sunday")), sort_keys=True, ensure_ascii=False
            ).encode()
        ).hexdigest()
    )
    assert (
        workflow.snapshot(csv_data(reverse=True), datetime(2026, 12, 7, tzinfo=UTC), engine) is None
    )
    assert connection.scalar.call_count == 0


def test_snapshot_assigns_next_version_and_stores_json_rows() -> None:
    engine = MagicMock()
    connection = engine.begin.return_value.__enter__.return_value
    connection.execute.return_value.one_or_none.return_value = SimpleNamespace(
        content_hash="different"
    )
    connection.scalar.side_effect = [2, 42]
    now = datetime(2026, 12, 7, 6, tzinfo=UTC)
    assert workflow.snapshot(csv_data(), now, engine) == 42
    statement = connection.scalar.call_args.args[0]
    assert statement.compile().params["version"] == 3
    assert statement.compile().params["snapshot_date"].isoformat() == "2026-12-07"
    assert statement.compile().params["companies"] == workflow.company_rows(csv_data())
    assert statement.compile().params["fetched_at"] == now
    assert "pg_advisory_xact_lock" in str(connection.execute.call_args_list[0].args[0])


def test_snapshot_rejects_bad_csv_without_database_write() -> None:
    engine = Mock()
    for data in (
        b"ASX listed companies as at today\n",
        b"Company name,ASX code,GICS industry group\n",
        b"Company name,ASX code,GICS industry group\nBHP,BHP,Materials\nBHP,BHP,Materials\n",
    ):
        with pytest.raises(ValueError):
            workflow.snapshot(data, datetime(2026, 12, 7, tzinfo=UTC), engine)
    engine.begin.assert_not_called()


@pytest.mark.parametrize(
    ("month", "utc_hour", "expected"),
    [(12, 6, True), (12, 7, False), (6, 6, False), (6, 7, True)],
)
def test_cron_runs_only_at_sydney_five(
    monkeypatch: pytest.MonkeyPatch, month: int, utc_hour: int, expected: bool
) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return datetime(2026, month, 7, utc_hour, tzinfo=UTC)

    client = Mock()
    job = Mock()
    callbacks: list[Any] = []
    job.task.side_effect = lambda **kwargs: lambda callback: callbacks.append(callback) or callback
    client.workflow.return_value = job
    monkeypatch.setattr(workflow, "datetime", Clock)
    monkeypatch.setattr(workflow, "check", Mock(return_value=42))
    workflow.register_workflow(client)
    assert client.workflow.call_args.kwargs["on_crons"] == ["0 6,7 * * *"]
    assert len(callbacks) == 1
    assert callbacks[0](workflow.SnapshotInput(), None) == {
        "target": f"2026-{month:02d}-07" if expected else None,
        "snapshot_id": 42 if expected else None,
    }
    assert workflow.check.call_count == int(expected)


def test_catch_up_input_runs_after_its_scheduled_sydney_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return datetime(2026, 12, 8, 2, tzinfo=UTC)

    callbacks: list[Any] = []
    job = Mock()
    job.task.side_effect = lambda **kwargs: lambda callback: callbacks.append(callback) or callback
    client = Mock(workflow=Mock(return_value=job))
    monkeypatch.setattr(workflow, "datetime", Clock)
    monkeypatch.setattr(workflow, "check", Mock(return_value=None))
    workflow.register_workflow(client)
    assert callbacks[0](workflow.SnapshotInput(date="2026-12-07"), None) == {
        "target": "2026-12-07",
        "snapshot_id": None,
    }
    workflow.check.assert_called_once()
    with pytest.raises(ValueError, match="not due"):
        callbacks[0](workflow.SnapshotInput(date="2026-12-08"), None)
