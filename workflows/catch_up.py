"""Audit Hatchet run history and retry missing market captures."""

import logging
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from hashlib import sha256
from typing import Any

from hatchet_sdk import Hatchet
from hatchet_sdk.clients.rest.models import V1TaskStatus
from hatchet_sdk.exceptions import IdempotencyCollisionError
from sqlalchemy import create_engine

from asx_financials.config import get_settings
from asx_financials.ingest_ticker_csv import load_tickers
from workflows.asx_200_index_workflow import CaptureInput as IndexInput
from workflows.asx_200_profiles_workflow import (
    ROSTER,
    SYDNEY,
    completed_session_tickers,
    latest_closed_session,
    session_today,
)
from workflows.asx_200_profiles_workflow import CaptureInput as Asx200Input
from workflows.asx_listed_companies_workflow import SnapshotInput
from workflows.vea_crude_workflow import CheckInput, evaluation_due, evaluation_session

LOGGER = logging.getLogger(__name__)
job: Any = None
asx_200_job: Any = None
index_job: Any = None
listed_companies_job: Any = None


def register_workflow(
    hatchet: Hatchet, vea: Any, asx_200: Any, index: Any, listed_companies: Any
) -> Any:
    global job, asx_200_job, index_job, listed_companies_job
    job, asx_200_job = vea, asx_200
    index_job = index
    listed_companies_job = listed_companies
    scheduler = hatchet.workflow(name="market-catch-up", on_crons=["10,25,40,55 * * * *"])

    @scheduler.task()
    def catch_up_check(input: Any, ctx: Any) -> None:
        run_catch_up(hatchet)

    return scheduler


def dispatch(target: date) -> None:
    try:
        job.run(input=CheckInput(date=target.isoformat()), wait_for_result=False)
    except IdempotencyCollisionError:
        LOGGER.info("Evaluation for %s is already queued or running", target)


def dispatch_asx_200(day: date, missing: set[str]) -> None:
    try:
        fingerprint = sha256(",".join(sorted(missing)).encode()).hexdigest()
        asx_200_job.run(
            input=Asx200Input(date=day.isoformat(), missing=fingerprint), wait_for_result=False
        )
    except IdempotencyCollisionError:
        LOGGER.info("ASX 200 profile capture for %s is already queued or running", day)


def dispatch_index(now: datetime) -> None:
    day = session_today(now)
    if day is None:
        return
    try:
        index_job.run(input=IndexInput(date=day.isoformat()), wait_for_result=False)
    except IdempotencyCollisionError:
        LOGGER.info("ASX 200 index capture for %s is already queued or running", day)


def dispatch_listed_companies(day: date) -> None:
    try:
        listed_companies_job.run(input=SnapshotInput(date=day.isoformat()), wait_for_result=False)
    except IdempotencyCollisionError:
        LOGGER.info("ASX listed-company snapshot for %s is already queued or running", day)


def _due(day: date, hour: int) -> datetime:
    return datetime.combine(day, clock_time(hour), UTC)


def _run_target(run: Any, name: str) -> str | None:
    if name == "asx-listed-companies-snapshot":
        has_output = "target" in run.output or "snapshot_task" in run.output
        output = run.output.get("target", run.output.get("snapshot_task", {}))
        if isinstance(output, dict):
            output = output.get("target")
        if isinstance(output, str):
            return output
        data = run.input.get("input", {})
        if not isinstance(data, dict):
            raise ValueError(f"{name} run has invalid input")
        if data.get("date"):
            return date.fromisoformat(data["date"]).isoformat()
        if run.status in (V1TaskStatus.QUEUED, V1TaskStatus.RUNNING):
            local = run.created_at.astimezone(SYDNEY)
            return local.date().isoformat() if local.hour == 17 else None
        if run.status == V1TaskStatus.COMPLETED and not has_output:
            raise ValueError(f"{name} cron run has no target in its output")
        if run.status == V1TaskStatus.COMPLETED and output is not None:
            raise ValueError(f"{name} run has invalid target output")
        return None
    task = {
        "vea-crude-evaluate": "monitor",
        "asx-200-profile-capture": "capture_task",
        "asx-200-index-capture": "capture_task",
    }[name]
    output = run.output.get("target", run.output.get(task, {}))
    if isinstance(output, dict):
        if name == "vea-crude-evaluate" and output.get("skipped"):
            return None
        output = output.get("target")
    if isinstance(output, str):
        return output
    data = run.input.get("input", {})
    if not isinstance(data, dict):
        raise ValueError(f"{name} run has invalid input")
    if data.get("date"):
        return date.fromisoformat(data["date"]).isoformat()
    if run.status in (V1TaskStatus.QUEUED, V1TaskStatus.RUNNING):
        if name == "vea-crude-evaluate":
            return evaluation_session(run.created_at).isoformat()
        if name == "asx-200-profile-capture":
            return latest_closed_session(run.created_at).isoformat()
        day = session_today(run.created_at)
        return day.isoformat() if day else None
    if run.status == V1TaskStatus.COMPLETED:
        raise ValueError(f"{name} cron run has no target in its output")
    return None


def _has_success_or_active_run(
    hatchet: Hatchet,
    name: str,
    target: date,
    due: datetime,
    now: datetime,
    *,
    include_completed: bool = True,
) -> bool:
    since = datetime.combine(target, clock_time.min, SYDNEY).astimezone(UTC)
    offset = 0
    while True:
        page = hatchet.runs.list(since=since, until=now, limit=100, offset=offset)
        for run in page.rows:
            if run.workflow_name != name or run.created_at < due:
                continue
            if run.status not in (V1TaskStatus.RUNNING, V1TaskStatus.QUEUED) and not (
                include_completed and run.status == V1TaskStatus.COMPLETED
            ):
                continue
            if _run_target(run, name) == target.isoformat():
                return True
        if len(page.rows) < 100:
            return False
        offset += len(page.rows)


def run_catch_up(hatchet: Hatchet, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    vea_day = evaluation_session(now)
    asx_200_day = session_today(now)
    profile_day = latest_closed_session(now)
    local = now.astimezone(SYDNEY)
    listing_day = (
        local.date() if (local.hour, local.minute) >= (17, 10) else local.date() - timedelta(days=1)
    )
    listing_due = datetime.combine(listing_day, clock_time(17), SYDNEY).astimezone(UTC)
    jobs = (
        ("vea-crude-evaluate", vea_day, evaluation_due(vea_day), lambda: dispatch(vea_day)),
        (
            "asx-200-index-capture",
            asx_200_day,
            _due(asx_200_day, 7) if asx_200_day else None,
            lambda: dispatch_index(now),
        ),
        (
            "asx-listed-companies-snapshot",
            listing_day,
            listing_due,
            lambda: dispatch_listed_companies(listing_day),
        ),
    )
    errors: list[Exception] = []
    try:
        profile_due = _due(profile_day, 7)
        if now >= profile_due + timedelta(minutes=10) and not _has_success_or_active_run(
            hatchet,
            "asx-200-profile-capture",
            profile_day,
            profile_due,
            now,
            include_completed=False,
        ):
            engine = create_engine(get_settings().database_url, pool_pre_ping=True)
            try:
                missing = set(load_tickers(ROSTER)) - completed_session_tickers(engine, profile_day)
            finally:
                engine.dispose()
            if missing:
                dispatch_asx_200(profile_day, missing)
    except Exception as exc:
        LOGGER.exception("ASX 200 profile catch-up audit or dispatch failed")
        errors.append(exc)
    for name, day, due, send in jobs:
        if day is None or due is None or now < due + timedelta(minutes=10):
            continue
        try:
            if not _has_success_or_active_run(hatchet, name, day, due, now):
                send()
        except Exception as exc:
            LOGGER.exception("%s catch-up audit or dispatch failed", name)
            errors.append(exc)
    if errors:
        raise ExceptionGroup("Market catch-up dispatch failed", errors)
