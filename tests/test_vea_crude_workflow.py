"""Scheduling, idempotency, and alert behavior for the VEA/Brent monitor."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from hatchet_sdk.clients.rest.models import V1TaskStatus
from hatchet_sdk.exceptions import IdempotencyCollisionError
from sqlalchemy import create_engine, text
from workflows import catch_up, worker
from workflows import vea_crude_workflow as workflow


def test_calendar_counts_asx_sessions_not_calendar_days() -> None:
    assert workflow.target_session(date(2026, 1, 4)) == date(2026, 1, 2)
    assert workflow.missing_sessions(date(2026, 1, 2), date(2026, 1, 9)) == 5
    assert workflow.missing_sessions(date(2026, 1, 5), date(2026, 1, 9)) == 4
    assert workflow.missing_sessions(date(2026, 1, 9), date(2026, 1, 9)) == 0


@pytest.mark.parametrize(
    ("month", "due_hour"),
    [(1, 6), (7, 7)],
)
def test_evaluation_targets_today_only_after_sydney_5pm(month: int, due_hour: int) -> None:
    day = date(2026, month, 5 if month == 1 else 6)
    due = workflow.evaluation_due(day)
    assert due.hour == due_hour
    assert workflow.evaluation_session(due) == day
    assert workflow.evaluation_session(due - timedelta(minutes=1)) < day


def test_cron_skips_wrong_dst_hour_and_targets_same_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callbacks = {}
    client = Mock()
    job = Mock()
    job.task.side_effect = lambda **kwargs: (
        lambda callback: callbacks.setdefault("monitor", callback)
    )
    client.workflow.return_value = job
    workflow.register_workflow(client)
    monitor = callbacks["monitor"]
    evaluate = Mock()
    engine = Mock()
    monkeypatch.setattr(workflow, "evaluate", evaluate)
    monkeypatch.setattr(workflow, "create_engine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(workflow, "get_settings", lambda: SimpleNamespace(database_url="test"))

    class FrozenDateTime(datetime):
        current = datetime(2026, 7, 6, 6, tzinfo=UTC)

        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return cls.current

    monkeypatch.setattr(workflow, "datetime", FrozenDateTime)
    assert monitor(workflow.CheckInput(), None) == {"skipped": "outside 17:00 Australia/Sydney"}
    evaluate.assert_not_called()
    FrozenDateTime.current = datetime(2026, 7, 6, 7, tzinfo=UTC)
    assert monitor(workflow.CheckInput(), None) == {"target": "2026-07-06"}
    evaluate.assert_called_once_with(engine, date(2026, 7, 6))


def test_dispatch_passes_target_to_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catch_up, "job", Mock())
    catch_up.dispatch(date(2026, 1, 5))
    assert catch_up.job.run.call_args.kwargs["input"].date == "2026-01-05"


def test_dispatch_ignores_duplicate_run_but_not_other_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(catch_up, "job", Mock())
    catch_up.job.run.side_effect = IdempotencyCollisionError("existing-run")
    catch_up.dispatch(date(2026, 1, 5))
    catch_up.job.run.side_effect = RuntimeError("network unavailable")
    with pytest.raises(RuntimeError, match="network unavailable"):
        catch_up.dispatch(date(2026, 1, 5))


def test_hatchet_registers_one_market_scheduler_and_independent_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflows: list[Mock] = []
    client = Mock()

    def workflow_factory(**kwargs: object) -> Mock:
        item = Mock()
        item.name = kwargs["name"]
        item.crons = kwargs.get("on_crons")
        item.idempotency = kwargs.get("idempotency")
        item.task.side_effect = lambda **kwargs: lambda callback: callback
        workflows.append(item)
        return item

    client.workflow.side_effect = workflow_factory
    monkeypatch.setattr(worker, "Hatchet", lambda: client)
    registered_client, registered = worker.register_workflows()
    assert registered_client is client
    assert registered == workflows
    assert [item.name for item in registered] == [
        "vea-crude-evaluate",
        "asx-200-profile-capture",
        "asx-200-index-capture",
        "asx-listed-companies-snapshot",
        "government-bond-yields",
        "market-catch-up",
    ]
    assert registered[0].idempotency.key_expression == "input.date"
    assert registered[1].idempotency.key_expression == 'input.date + ":" + input.missing'
    assert registered[2].idempotency.key_expression == '"asx-200-index-capture:" + input.date'
    assert [item.crons for item in registered] == [
        ["0 6 * * *", "0 7 * * *"],
        ["0 7 * * *"],
        ["0 7 * * *"],
        ["0 6,7 * * *"],
        ["0 1 * * *"],
        ["10,25,40,55 * * * *"],
    ]


def test_catch_up_dispatches_each_missing_run_and_reports_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def fail(target: date) -> None:
        calls.append("VEA")
        raise RuntimeError("VEA unavailable")

    client = Mock()
    monkeypatch.setattr(catch_up, "dispatch", fail)
    monkeypatch.setattr(catch_up, "dispatch_asx_200", lambda day, missing: calls.append("ASX 200"))
    monkeypatch.setattr(catch_up, "dispatch_index", lambda now: calls.append("INDEX"))
    monkeypatch.setattr(catch_up, "dispatch_listed_companies", lambda day: calls.append("LISTINGS"))
    monkeypatch.setattr(catch_up, "create_engine", lambda *args, **kwargs: Mock())
    monkeypatch.setattr(catch_up, "get_settings", lambda: SimpleNamespace(database_url="test"))
    monkeypatch.setattr(catch_up, "load_tickers", lambda path: ["CBA"])
    monkeypatch.setattr(catch_up, "completed_session_tickers", lambda engine, day: set())
    monkeypatch.setattr(catch_up, "_has_success_or_active_run", lambda *args, **kwargs: False)
    with pytest.raises(ExceptionGroup, match="Market catch-up dispatch failed"):
        catch_up.run_catch_up(client, datetime(2026, 11, 12, 20, 10, tzinfo=workflow.SYDNEY))
    assert calls == ["ASX 200", "VEA", "INDEX", "LISTINGS"]


def test_asx_200_dispatch_uses_target_and_missing_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(catch_up, "asx_200_job", Mock())
    catch_up.dispatch_asx_200(date(2026, 11, 12), {"BHP", "CBA"})
    assert catch_up.asx_200_job.run.call_args.kwargs == {
        "input": catch_up.Asx200Input(date="2026-11-12", missing=sha256(b"BHP,CBA").hexdigest()),
        "wait_for_result": False,
    }


def test_index_dispatch_uses_date_key_and_skips_before_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(catch_up, "index_job", Mock())
    catch_up.dispatch_index(datetime(2026, 11, 12, 16, tzinfo=workflow.SYDNEY))
    catch_up.index_job.run.assert_not_called()
    catch_up.dispatch_index(datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY))
    assert catch_up.index_job.run.call_args.kwargs == {
        "input": catch_up.IndexInput(date="2026-11-12"),
        "wait_for_result": False,
    }


def test_listed_companies_dispatch_deduplicates_but_surfaces_other_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = Mock()
    monkeypatch.setattr(catch_up, "listed_companies_job", job)
    day = date(2026, 12, 7)
    catch_up.dispatch_listed_companies(day)
    job.run.assert_called_once_with(
        input=catch_up.SnapshotInput(date="2026-12-07"),
        wait_for_result=False,
    )
    job.run.side_effect = IdempotencyCollisionError("already running")
    catch_up.dispatch_listed_companies(day)
    job.run.side_effect = RuntimeError("Hatchet unavailable")
    with pytest.raises(RuntimeError, match="Hatchet unavailable"):
        catch_up.dispatch_listed_companies(day)


def test_scheduler_runs_catch_up_every_15_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    callbacks = {}
    client = Mock()

    def factory(**kwargs: object) -> Mock:
        item = Mock()
        item.task.side_effect = lambda **options: (
            lambda callback: callbacks.setdefault(kwargs["name"], callback)
        )
        return item

    client.workflow.side_effect = factory
    catch_up_check = Mock()
    monkeypatch.setattr(worker, "Hatchet", lambda: client)
    monkeypatch.setattr(worker.catch_up, "run_catch_up", catch_up_check)
    worker.register_workflows()
    callbacks["market-catch-up"](None, None)
    catch_up_check.assert_called_once_with(client)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (
            datetime(2026, 7, 6, 16, tzinfo=workflow.SYDNEY),
            [
                "asx-200-profile-capture",
                "vea-crude-evaluate",
                "asx-listed-companies-snapshot",
            ],
        ),
        (
            datetime(2026, 7, 6, 17, tzinfo=workflow.SYDNEY),
            ["asx-listed-companies-snapshot"],
        ),
        (
            datetime(2026, 7, 6, 17, 10, tzinfo=workflow.SYDNEY),
            [
                "asx-200-profile-capture",
                "vea-crude-evaluate",
                "asx-200-index-capture",
                "asx-listed-companies-snapshot",
            ],
        ),
        (
            datetime(2026, 11, 12, 17, tzinfo=workflow.SYDNEY),
            ["asx-listed-companies-snapshot"],
        ),
        (
            datetime(2026, 11, 12, 18, tzinfo=workflow.SYDNEY),
            ["vea-crude-evaluate", "asx-listed-companies-snapshot"],
        ),
        (
            datetime(2026, 11, 12, 18, 10, tzinfo=workflow.SYDNEY),
            [
                "asx-200-profile-capture",
                "vea-crude-evaluate",
                "asx-200-index-capture",
                "asx-listed-companies-snapshot",
            ],
        ),
        (
            datetime(2026, 11, 12, 20, tzinfo=workflow.SYDNEY),
            [
                "asx-200-profile-capture",
                "vea-crude-evaluate",
                "asx-200-index-capture",
                "asx-listed-companies-snapshot",
            ],
        ),
        (
            datetime(2026, 11, 12, 20, 10, tzinfo=workflow.SYDNEY),
            [
                "asx-200-profile-capture",
                "vea-crude-evaluate",
                "asx-200-index-capture",
                "asx-listed-companies-snapshot",
            ],
        ),
    ],
)
def test_catch_up_waits_for_each_daily_utc_schedule(
    monkeypatch: pytest.MonkeyPatch, now: datetime, expected: list[str]
) -> None:
    checked: list[str] = []
    monkeypatch.setattr(
        catch_up,
        "_has_success_or_active_run",
        lambda client, name, day, due, at, **kwargs: checked.append(name) or True,
    )
    catch_up.run_catch_up(Mock(), now.astimezone(UTC))
    assert checked == expected


def test_listing_catch_up_targets_latest_due_sydney_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = Mock()
    monkeypatch.setattr(catch_up, "listed_companies_job", job)
    monkeypatch.setattr(
        catch_up,
        "_has_success_or_active_run",
        lambda client, name, *args, **kwargs: name != "asx-listed-companies-snapshot",
    )
    catch_up.run_catch_up(Mock(), datetime(2026, 12, 8, 16, tzinfo=workflow.SYDNEY))
    catch_up.run_catch_up(Mock(), datetime(2026, 12, 8, 17, 10, tzinfo=workflow.SYDNEY))
    assert [call.kwargs["input"].date for call in job.run.call_args_list] == [
        "2026-12-07",
        "2026-12-08",
    ]


def _run(
    name: str,
    status: V1TaskStatus,
    created: datetime,
    *,
    payload: dict[str, str] | None = None,
    output: dict[str, object] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        workflow_name=name,
        status=status,
        created_at=created,
        input={"input": payload or {}},
        output=output or {},
    )


@pytest.mark.parametrize(
    ("status", "output", "expected"),
    [
        (V1TaskStatus.COMPLETED, {"target": "2026-11-12"}, True),
        (V1TaskStatus.COMPLETED, {"capture_task": {"target": "2026-11-12"}}, True),
        (V1TaskStatus.COMPLETED, {"capture_task": {"target": "2026-11-11"}}, False),
        (V1TaskStatus.RUNNING, {}, True),
        (V1TaskStatus.QUEUED, {}, True),
        (V1TaskStatus.FAILED, {}, False),
        (V1TaskStatus.CANCELLED, {}, False),
    ],
)
def test_run_audit_checks_status_and_exact_target(
    status: V1TaskStatus, output: dict[str, object], expected: bool
) -> None:
    client = Mock()
    created = datetime(2026, 11, 12, 7, tzinfo=UTC)
    client.runs.list.return_value.rows = [
        _run("asx-200-profile-capture", status, created, output=output)
    ]
    assert (
        catch_up._has_success_or_active_run(
            client, "asx-200-profile-capture", date(2026, 11, 12), created, created.replace(hour=8)
        )
        is expected
    )


def test_run_audit_ignores_old_or_other_workflow_and_paginates() -> None:
    client = Mock()
    due = datetime(2026, 11, 12, 7, tzinfo=UTC)
    other = _run("vea-crude-evaluate", V1TaskStatus.COMPLETED, due)
    old = _run(
        "asx-200-profile-capture",
        V1TaskStatus.COMPLETED,
        datetime(2026, 11, 11, 7, tzinfo=UTC),
    )
    wanted = _run(
        "asx-200-profile-capture",
        V1TaskStatus.COMPLETED,
        due,
        payload={"date": "2026-11-12"},
    )
    client.runs.list.side_effect = [
        SimpleNamespace(rows=[other, old] * 50),
        SimpleNamespace(rows=[wanted]),
    ]
    assert catch_up._has_success_or_active_run(
        client, "asx-200-profile-capture", date(2026, 11, 12), due, due.replace(hour=8)
    )
    assert client.runs.list.call_args.kwargs["offset"] == 100


def test_skipped_dst_cron_does_not_count_as_completed_evaluation() -> None:
    due = workflow.evaluation_due(date(2026, 11, 12))
    run = _run(
        "vea-crude-evaluate",
        V1TaskStatus.COMPLETED,
        due.replace(hour=due.hour + 1),
        output={"monitor": {"skipped": "outside 17:00 Australia/Sydney"}},
    )
    client = Mock()
    client.runs.list.return_value.rows = [run]
    assert not catch_up._has_success_or_active_run(
        client, "vea-crude-evaluate", date(2026, 11, 12), due, run.created_at
    )


def test_run_audit_rejects_successful_unidentified_cron_run() -> None:
    client = Mock()
    due = datetime(2026, 11, 12, 7, tzinfo=UTC)
    client.runs.list.return_value.rows = [
        _run("asx-200-profile-capture", V1TaskStatus.COMPLETED, due)
    ]
    with pytest.raises(ValueError, match="no target"):
        catch_up._has_success_or_active_run(
            client, "asx-200-profile-capture", date(2026, 11, 12), due, due.replace(hour=8)
        )


def test_run_audit_retries_failed_run_even_with_matching_input() -> None:
    client = Mock()
    due = datetime(2026, 11, 12, 7, tzinfo=UTC)
    client.runs.list.return_value.rows = [
        _run("asx-200-profile-capture", V1TaskStatus.FAILED, due, payload={"date": "2026-11-12"})
    ]
    assert not catch_up._has_success_or_active_run(
        client, "asx-200-profile-capture", date(2026, 11, 12), due, due.replace(hour=8)
    )


@pytest.mark.parametrize(
    ("status", "created_hour", "output", "expected"),
    [
        (
            V1TaskStatus.COMPLETED,
            6,
            {"snapshot_task": {"target": "2026-12-07", "path": None}},
            True,
        ),
        (V1TaskStatus.COMPLETED, 6, {"snapshot_task": {"target": None, "path": None}}, False),
        (V1TaskStatus.COMPLETED, 7, {"target": None, "path": None}, False),
        (V1TaskStatus.QUEUED, 6, {}, True),
        (V1TaskStatus.RUNNING, 6, {}, True),
        (V1TaskStatus.FAILED, 6, {}, False),
    ],
)
def test_listing_run_audit_uses_target_not_snapshot_presence(
    status: V1TaskStatus,
    created_hour: int,
    output: dict[str, object],
    expected: bool,
) -> None:
    client = Mock()
    due = datetime(2026, 12, 7, 6, tzinfo=UTC)
    client.runs.list.return_value.rows = [
        _run(
            "asx-listed-companies-snapshot",
            status,
            due.replace(hour=created_hour),
            output=output,
        )
    ]
    assert (
        catch_up._has_success_or_active_run(
            client,
            "asx-listed-companies-snapshot",
            date(2026, 12, 7),
            due,
            due.replace(hour=8),
        )
        is expected
    )


def test_listing_audit_rejects_completed_run_without_target() -> None:
    client = Mock()
    due = datetime(2026, 6, 7, 7, tzinfo=UTC)
    client.runs.list.return_value.rows = [
        _run("asx-listed-companies-snapshot", V1TaskStatus.COMPLETED, due)
    ]
    with pytest.raises(ValueError, match="no target"):
        catch_up._has_success_or_active_run(
            client, "asx-listed-companies-snapshot", date(2026, 6, 7), due, due.replace(hour=8)
        )


def test_index_catch_up_is_independent_of_successful_profile_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    due = datetime(2026, 11, 12, 7, tzinfo=UTC)
    client = Mock()
    client.runs.list.return_value.rows = [
        _run(
            "asx-200-profile-capture",
            V1TaskStatus.COMPLETED,
            due,
            output={"target": "2026-11-12"},
        ),
        _run("asx-200-index-capture", V1TaskStatus.FAILED, due, payload={"date": "2026-11-12"}),
    ]
    monkeypatch.setattr(catch_up, "job", Mock())
    monkeypatch.setattr(catch_up, "asx_200_job", Mock())
    monkeypatch.setattr(catch_up, "index_job", Mock())
    monkeypatch.setattr(catch_up, "create_engine", lambda *args, **kwargs: Mock())
    monkeypatch.setattr(catch_up, "get_settings", lambda: SimpleNamespace(database_url="test"))
    monkeypatch.setattr(catch_up, "load_tickers", lambda path: ["CBA"])
    monkeypatch.setattr(catch_up, "completed_session_tickers", lambda engine, day: {"CBA"})
    catch_up.run_catch_up(client, datetime(2026, 11, 12, 18, 10, tzinfo=workflow.SYDNEY))
    catch_up.index_job.run.assert_called_once_with(
        input=catch_up.IndexInput(date="2026-11-12"), wait_for_result=False
    )
    catch_up.asx_200_job.run.assert_not_called()


def test_unified_capture_retries_missing_previous_session_stock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = Mock()
    client = Mock()
    job = Mock()
    monkeypatch.setattr(catch_up, "asx_200_job", job)
    monkeypatch.setattr(catch_up, "job", Mock())
    monkeypatch.setattr(catch_up, "index_job", Mock())
    monkeypatch.setattr(catch_up, "create_engine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(catch_up, "get_settings", lambda: SimpleNamespace(database_url="test"))
    monkeypatch.setattr(catch_up, "load_tickers", lambda path: [f"T{i:03}" for i in range(200)])
    completed = {f"T{i:03}" for i in range(199)}
    monkeypatch.setattr(catch_up, "completed_session_tickers", lambda engine, day: completed)
    audit = Mock(
        side_effect=lambda client, name, *args, **kwargs: name != "asx-200-profile-capture"
    )
    monkeypatch.setattr(catch_up, "_has_success_or_active_run", audit)
    now = datetime(2026, 11, 30, 10, tzinfo=workflow.SYDNEY)
    catch_up.run_catch_up(client, now)
    job.run.assert_called_once_with(
        input=catch_up.Asx200Input(date="2026-11-27", missing=sha256(b"T199").hexdigest()),
        wait_for_result=False,
    )
    assert audit.call_args_list[0].kwargs == {"include_completed": False}
    assert (
        catch_up._run_target(
            _run(
                "asx-200-profile-capture",
                V1TaskStatus.QUEUED,
                now.astimezone(UTC),
                payload={"date": "2026-11-27"},
            ),
            "asx-200-profile-capture",
        )
        == "2026-11-27"
    )
    completed.add("T199")
    job.reset_mock()
    catch_up.run_catch_up(client, now)
    job.run.assert_not_called()


def test_completed_capture_does_not_block_missing_profiles() -> None:
    client = Mock()
    due = datetime(2026, 11, 27, 7, tzinfo=UTC)
    client.runs.list.return_value.rows = [
        _run(
            "asx-200-profile-capture",
            V1TaskStatus.COMPLETED,
            due,
            payload={"date": "2026-11-27"},
        )
    ]
    assert not catch_up._has_success_or_active_run(
        client,
        "asx-200-profile-capture",
        date(2026, 11, 27),
        due,
        due.replace(day=30),
        include_completed=False,
    )
    client.runs.list.return_value.rows[0].status = V1TaskStatus.RUNNING
    assert catch_up._has_success_or_active_run(
        client,
        "asx-200-profile-capture",
        date(2026, 11, 27),
        due,
        due.replace(day=30),
        include_completed=False,
    )


def test_telegram_rejection_and_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test-chat")
    response = Mock()
    response.json.return_value = {"ok": True}
    post = Mock(return_value=response)
    monkeypatch.setattr(workflow.requests, "post", post)
    workflow.telegram("buy")
    assert post.call_args.kwargs["timeout"] == 20
    assert post.call_args.kwargs["data"] == {"chat_id": "test-chat", "text": "buy"}
    response.json.return_value = {"ok": False}
    with pytest.raises(RuntimeError, match="rejected"):
        workflow.telegram("sell")
    post.side_effect = workflow.requests.Timeout("timeout")
    with pytest.raises(RuntimeError, match="Telegram delivery failed"):
        workflow.telegram("sell")


def test_missing_same_day_close_does_not_complete_or_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = date(2026, 12, 7)
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    connection.scalar.side_effect = [True, False]
    monkeypatch.setattr(workflow, "refresh_prices", Mock())
    monkeypatch.setattr(workflow, "latest_dates", lambda engine: (target, date(2026, 12, 4)))
    signals = Mock()
    monkeypatch.setattr(workflow, "latest_strategy_signals", signals)
    with pytest.raises(RuntimeError, match="not both published yet"):
        workflow.evaluate(engine, target)
    signals.assert_not_called()
    engine.begin.assert_not_called()


def test_stale_feed_alert_is_once_per_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable migrated PostgreSQL database")
    engine = create_engine(url)
    day = date(2026, 1, 8)
    next_day = date(2026, 1, 9)
    key = "missing-VEA-2026-01-02"
    sent: list[str] = []
    monkeypatch.setattr(workflow, "telegram", sent.append)
    try:
        workflow._notify_once(engine, day, key, "VEA stale")
        workflow._notify_once(engine, day, key, "VEA stale")
        workflow._notify_once(engine, next_day, key, "VEA stale")
        workflow._notify_once(engine, next_day, "strategy-1-buy", "buy")
        workflow._notify_once(engine, next_day, "strategy-1-buy", "buy")
        workflow._notify_once(engine, day, "strategy-1-buy", "buy")
        assert sent == ["VEA stale", "buy", "buy"]
    finally:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM vea_crude_alerts WHERE target_date IN (:day, :next_day) "
                    "AND alert_key IN (:key, 'strategy-1-buy')"
                ),
                {"day": day, "next_day": next_day, "key": key},
            )
        engine.dispose()


def test_evaluate_persists_alerts_and_retries_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable migrated PostgreSQL database")
    engine = create_engine(url)
    target = date(2026, 1, 9)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM vea_crude_runs WHERE target_date = :day"), {"day": target})
        conn.execute(text("DELETE FROM vea_crude_alerts WHERE target_date = :day"), {"day": target})
    sent: list[str] = []
    monkeypatch.setattr(workflow, "telegram", sent.append)
    monkeypatch.setattr(workflow, "latest_dates", lambda engine: (target, target))
    monkeypatch.setattr(
        workflow,
        "load_prices",
        lambda engine: (
            [(target, Decimal("10"))],
            [(target, Decimal("80"))],
            {target: Decimal("10")},
        ),
    )
    monkeypatch.setattr(
        workflow,
        "latest_strategy_signals",
        lambda *args: SimpleNamespace(
            matched_date=target,
            strategies={1: SimpleNamespace(pending_action="buy")},
        ),
    )

    def fail_refresh(*args: object) -> None:
        raise RuntimeError("network unavailable")

    monkeypatch.setattr(workflow, "refresh_prices", fail_refresh)
    try:
        with pytest.raises(RuntimeError, match="not marked complete"):
            workflow.evaluate(engine, target)
        assert len(sent) == 1 and "stored data" in sent[0]
        assert not workflow._already_complete(engine, target)
        monkeypatch.setattr(workflow, "refresh_prices", lambda *args: None)
        workflow.evaluate(engine, target)
        workflow.evaluate(engine, target)
        assert len(sent) == 1
        assert workflow._already_complete(engine, target)
    finally:
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM vea_crude_runs WHERE target_date = :day"), {"day": target}
            )
            conn.execute(
                text("DELETE FROM vea_crude_alerts WHERE target_date = :day"), {"day": target}
            )
        engine.dispose()
