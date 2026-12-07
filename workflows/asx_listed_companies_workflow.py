"""Save changed ASX listed-company rosters in PostgreSQL."""

import csv
import json
import logging
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import StringIO
from typing import Any
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from hatchet_sdk import Hatchet
from hatchet_sdk.types.idempotency import StatusBasedIdempotencyConfig
from pydantic import BaseModel
from sqlalchemy import Engine, create_engine, func, insert, select, text

from asx_financials.application.services import DEFAULT_ASX_LISTED_COMPANIES_URL
from asx_financials.config import get_settings
from asx_financials.infrastructure.persistence.schema import asx_listed_companies_snapshots
from asx_financials.infrastructure.providers.asx_listed_companies_provider import (
    AsxListedCompaniesCsvProvider,
)

LOGGER = logging.getLogger(__name__)
SYDNEY = ZoneInfo("Australia/Sydney")


class SnapshotInput(BaseModel):
    date: str = ""


def company_rows(content: bytes) -> list[dict[str, str]]:
    """Canonical roster excludes the source's timestamp and row ordering."""
    rows = list(csv.reader(StringIO(content.decode("utf-8-sig"))))
    header = next(
        (
            i
            for i, row in enumerate(rows)
            if row == ["Company name", "ASX code", "GICS industry group"]
        ),
        None,
    )
    if header is None:
        raise ValueError("ASX CSV has no expected company header")
    companies: dict[str, dict[str, str]] = {}
    for row in rows[header + 1 :]:
        if not row or all(not field.strip() for field in row):
            continue
        if len(row) != 3 or not row[0].strip() or not row[1].strip():
            raise ValueError(f"ASX CSV has an incomplete company row: {row!r}")
        name, code, industry_group = (field.strip() for field in row)
        if code in companies:
            raise ValueError(f"ASX CSV contains duplicate ASX code: {code}")
        companies[code] = {
            "company_name": name,
            "asx_code": code,
            "gics_industry_group": industry_group,
        }
    if not companies:
        raise ValueError("ASX CSV has no company rows")
    return [companies[code] for code in sorted(companies)]


def download_csv() -> bytes:
    request = Request(
        DEFAULT_ASX_LISTED_COMPANIES_URL,
        headers={"User-Agent": AsxListedCompaniesCsvProvider.USER_AGENT},
    )
    with urlopen(request, timeout=30) as response:
        return response.read()


def snapshot(content: bytes, now: datetime, engine: Engine) -> int | None:
    companies = company_rows(content)
    fingerprint = sha256(
        json.dumps(companies, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    day = now.astimezone(SYDNEY).date()
    with engine.begin() as connection:
        connection.execute(text("SELECT pg_advisory_xact_lock(684817062026)"))
        latest = connection.execute(
            select(
                asx_listed_companies_snapshots.c.snapshot_id,
                asx_listed_companies_snapshots.c.content_hash,
            )
            .order_by(asx_listed_companies_snapshots.c.snapshot_id.desc())
            .limit(1)
        ).one_or_none()
        if latest is not None and latest.content_hash == fingerprint:
            return None
        version = (
            connection.scalar(
                select(func.max(asx_listed_companies_snapshots.c.version)).where(
                    asx_listed_companies_snapshots.c.snapshot_date == day
                )
            )
            or 0
        ) + 1
        snapshot_id = connection.scalar(
            insert(asx_listed_companies_snapshots)
            .values(
                snapshot_date=day,
                version=version,
                source_url=DEFAULT_ASX_LISTED_COMPANIES_URL,
                companies=companies,
                content_hash=fingerprint,
                fetched_at=now,
            )
            .returning(asx_listed_companies_snapshots.c.snapshot_id)
        )
        if snapshot_id is None:
            raise RuntimeError("ASX snapshot insert did not return an ID")
    LOGGER.info(
        "Saved ASX listed-company snapshot %s version %s (id %s)", day, version, snapshot_id
    )
    return snapshot_id


def check(now: datetime | None = None) -> int | None:
    engine = create_engine(get_settings().database_url, pool_pre_ping=True)
    try:
        return snapshot(download_csv(), now or datetime.now(UTC), engine)
    finally:
        engine.dispose()


def register_workflow(hatchet: Hatchet) -> Any:
    job = hatchet.workflow(
        name="asx-listed-companies-snapshot",
        on_crons=["0 6,7 * * *"],
        cron_input=SnapshotInput(),
        input_validator=SnapshotInput,
        idempotency=StatusBasedIdempotencyConfig(
            key_expression='"asx-listed-companies-snapshot:" + input.date',
            fallback_ttl=timedelta(days=2),
        ),
        concurrency=1,
    )

    @job.task(execution_timeout=timedelta(minutes=5))
    def snapshot_task(input: SnapshotInput, ctx: Any) -> dict[str, str | int | None]:
        now = datetime.now(UTC)
        local = now.astimezone(SYDNEY)
        if input.date:
            target = date.fromisoformat(input.date)
            if target > local.date() or (target == local.date() and local.hour < 17):
                raise ValueError(f"ASX snapshot catch-up for {target} is not due")
        else:
            if local.hour != 17:
                return {"target": None, "snapshot_id": None}
            target = local.date()
        return {"target": target.isoformat(), "snapshot_id": check(now)}

    return job
