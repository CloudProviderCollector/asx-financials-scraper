"""ASX listed-company snapshot comparison, scheduling and durable writes."""

import base64
from datetime import UTC, datetime
from typing import Any
from unittest.mock import Mock

import pytest
import requests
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


def test_snapshot_ignores_preamble_and_row_order() -> None:
    store = Mock()
    store.latest.return_value = (
        "data/asx-listed-companies/asx-listed-companies_2026-12-06.csv",
        csv_data(stamp="Sunday"),
    )
    assert (
        workflow.snapshot(
            csv_data(stamp="Monday", reverse=True),
            datetime(2026, 12, 7, 17, tzinfo=workflow.SYDNEY),
            store,
        )
        is None
    )
    store.create.assert_not_called()


def test_snapshot_keeps_multiple_distinct_changes_on_one_sydney_date() -> None:
    store = Mock()
    first = "data/asx-listed-companies/asx-listed-companies_2026-12-07.csv"
    store.latest.side_effect = [
        None,
        (first, csv_data()),
        (first.removesuffix(".csv") + "_02.csv", csv_data(name="BHP Limited")),
    ]
    store.create.return_value.status_code = 201
    now = datetime(2026, 12, 7, 6, tzinfo=UTC)
    assert workflow.snapshot(csv_data(), now, store) == first
    assert workflow.snapshot(csv_data(name="BHP Limited"), now, store) == first.replace(
        ".csv", "_02.csv"
    )
    assert workflow.snapshot(csv_data(name="BHP Group Ltd"), now, store) == first.replace(
        ".csv", "_03.csv"
    )
    assert [call.args[0] for call in store.create.call_args_list] == [
        first,
        first.replace(".csv", "_02.csv"),
        first.replace(".csv", "_03.csv"),
    ]


def test_snapshot_rechecks_on_concurrent_create() -> None:
    store = Mock()
    path = "data/asx-listed-companies/asx-listed-companies_2026-12-07.csv"
    store.latest.side_effect = [None, (path, csv_data(name="Other company"))]
    store.create.side_effect = [Mock(status_code=409), Mock(status_code=201)]
    saved = workflow.snapshot(csv_data(), datetime(2026, 12, 7, 17, tzinfo=workflow.SYDNEY), store)
    assert saved == path.replace(".csv", "_02.csv")
    assert store.create.call_count == 2


def test_snapshot_does_not_hide_rejected_repository_write() -> None:
    store = Mock()
    store.latest.side_effect = [None, None]
    store.create.return_value.status_code = 422
    store.create.return_value.raise_for_status.side_effect = requests.HTTPError(
        "branch is protected"
    )
    with pytest.raises(requests.HTTPError, match="branch is protected"):
        workflow.snapshot(csv_data(), datetime(2026, 12, 7, 17, tzinfo=workflow.SYDNEY), store)


def test_snapshot_rejects_missing_or_empty_listings() -> None:
    for data in (
        b"ASX listed companies as at today\n",
        b"Company name,ASX code,GICS industry group\n",
    ):
        with pytest.raises(ValueError):
            workflow.company_rows(data)


def test_github_store_reads_latest_and_creates_committed_snapshot() -> None:
    session = Mock()
    session.headers = {}
    path = "data/asx-listed-companies/asx-listed-companies_2026-12-07.csv"
    session.get.side_effect = [
        Mock(
            json=Mock(
                return_value={
                    "truncated": False,
                    "tree": [{"path": path, "type": "blob", "sha": "abc"}],
                }
            )
        ),
        Mock(
            json=Mock(
                return_value={
                    "encoding": "base64",
                    "content": base64.b64encode(csv_data()).decode(),
                }
            )
        ),
    ]
    session.put.return_value.status_code = 201
    store = workflow.GitHubSnapshots("private-token", "main", session)
    assert store.latest() == (path, csv_data())
    assert store.create(path.replace(".csv", "_02.csv"), csv_data()).status_code == 201
    assert session.get.call_args_list[0].args[0] == (
        "https://api.github.com/repos/CloudProviderCollector/asx-financials-scraper/git/trees/main"
    )
    assert session.get.call_args_list[1].args[0].endswith("/git/blobs/abc")
    assert session.put.call_args.kwargs["json"]["branch"] == "main"
    assert base64.b64decode(session.put.call_args.kwargs["json"]["content"]) == csv_data()
    assert session.headers["Authorization"] == "Bearer private-token"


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
    monkeypatch.setattr(workflow, "check", Mock(return_value="saved"))
    workflow.register_workflow(client)
    assert client.workflow.call_args.kwargs["on_crons"] == ["0 6,7 * * *"]
    assert len(callbacks) == 1
    assert callbacks[0](workflow.SnapshotInput(), None) == {
        "target": f"2026-{month:02d}-07" if expected else None,
        "path": "saved" if expected else None,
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
        "path": None,
    }
    workflow.check.assert_called_once()
    with pytest.raises(ValueError, match="not due"):
        callbacks[0](workflow.SnapshotInput(date="2026-12-08"), None)
