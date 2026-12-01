"""Capture ASX 200 company profiles and daily prices after the Sydney market closes."""

import logging
import time
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
from curl_cffi import requests
from hatchet_sdk import Hatchet
from hatchet_sdk.types.idempotency import StatusBasedIdempotencyConfig
from pydantic import BaseModel
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from asx_financials.config import get_settings
from asx_financials.domain.enums import IngestionRunStatus
from asx_financials.domain.value_objects import AsxTicker
from asx_financials.infrastructure.persistence.capture_lease import CaptureLease
from asx_financials.infrastructure.persistence.schema import (
    asx_profile_backfills,
    daily_prices,
    raw_source_payloads,
)
from asx_financials.infrastructure.persistence.store import PostgresFinancialDataStore
from asx_financials.infrastructure.providers.yfinance_provider import YFinanceProvider
from asx_financials.ingest_ticker_csv import load_tickers

LOGGER = logging.getLogger(__name__)
SYDNEY = ZoneInfo("Australia/Sydney")
CALENDAR = xcals.get_calendar("XASX")
ROSTER = Path(__file__).resolve().parents[1] / "data" / "asx200" / "asx200_20261201.csv"
INTERVAL_SECONDS = 10
MAX_PAUSE_SECONDS = 120


class CaptureInput(BaseModel):
    date: str = ""
    missing: str = ""


class CaptureInterruptedError(RuntimeError):
    """The capture can no longer safely process another ticker."""


class PacedSession(requests.Session):
    """Space this job's outbound Yahoo requests, including retries and auth requests."""

    def __init__(self) -> None:
        super().__init__(impersonate="chrome")
        self.last_request: float | None = None
        self.last_activity = time.time()

    def check_awake(self) -> None:
        now = time.time()
        elapsed = now - self.last_activity
        if elapsed > MAX_PAUSE_SECONDS:
            raise CaptureInterruptedError(
                f"ASX 200 capture paused for {elapsed:.0f}s; aborting to release lease"
            )
        self.last_activity = now

    def request(self, *args: Any, **kwargs: Any) -> Any:
        self.check_awake()
        now = time.monotonic()
        if self.last_request is not None:
            time.sleep(max(0, INTERVAL_SECONDS - (now - self.last_request)))
        self.check_awake()
        self.last_request = time.monotonic()
        response = super().request(*args, **kwargs)
        self.check_awake()
        return response


def session_today(now: datetime) -> date | None:
    local = now.astimezone(SYDNEY)
    if local.hour < 17:
        return None
    day = local.date()
    return day if CALENDAR.is_session(day.isoformat()) else None


def latest_closed_session(now: datetime) -> date:
    local = now.astimezone(SYDNEY)
    candidate = local.date() if local.hour >= 17 else local.date() - timedelta(days=1)
    return CALENDAR.date_to_session(candidate.isoformat(), direction="previous").date()


def completed_tickers(engine: Engine, day: date) -> set[str]:
    start = datetime.combine(day, clock_time(17), SYDNEY).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), clock_time.min, SYDNEY).astimezone(UTC)
    source = raw_source_payloads
    with engine.connect() as connection:
        return set(
            connection.scalars(
                select(source.c.ticker).where(
                    source.c.exchange_code == "ASX",
                    source.c.source_name == "yfinance",
                    source.c.segment_name == "company-profile",
                    source.c.fetched_at >= start,
                    source.c.fetched_at < end,
                )
            )
        )


def completed_price_tickers(engine: Engine, day: date) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.scalars(
                select(daily_prices.c.ticker).where(
                    daily_prices.c.exchange_code == "ASX",
                    daily_prices.c.trading_date == day,
                    daily_prices.c.close.is_not(None),
                    daily_prices.c.volume.is_not(None),
                )
            )
        )


def completed_session_tickers(engine: Engine, day: date) -> set[str]:
    with engine.connect() as connection:
        mapped: set[str] = set(
            connection.scalars(
                select(asx_profile_backfills.c.ticker).where(
                    asx_profile_backfills.c.session_date == day
                )
            )
        )
    return (completed_tickers(engine, day) | mapped) & completed_price_tickers(engine, day)


def validate_late_profile(payload: dict[str, Any], day: date, now: datetime) -> None:
    quote_time = payload.get("regularMarketTime")
    if quote_time is None:
        cap = payload.get("marketCap")
        pe = (payload.get("trailingPE"), payload.get("forwardPE"))
        if (
            payload.get("currency") != "AUD"
            or not isinstance(cap, (int, float))
            or isinstance(cap, bool)
            or cap <= 0
            or not any(
                isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
                for value in pe
            )
        ):
            raise ValueError("no quote date or usable AUD valuation")
    else:
        if not isinstance(quote_time, (int, float)) or isinstance(quote_time, bool):
            raise ValueError("invalid market quote date")
        quote_day = datetime.fromtimestamp(quote_time, UTC).astimezone(SYDNEY).date()
        if not (day - timedelta(days=7) <= quote_day <= now.astimezone(SYDNEY).date()):
            raise ValueError(
                f"quote date {quote_day} is outside the window "
                f"from seven days before {day} through today"
            )


def capture(engine: Engine, now: datetime | None = None, target: date | None = None) -> int:
    """Resume the latest closed ASX session, requiring both a profile and its daily bar."""
    day = latest_closed_session(now or datetime.now(UTC))
    if target is not None and target != day:
        raise ValueError(f"Only the latest closed ASX session ({day}) can be captured")
    tickers = load_tickers(ROSTER)
    if len(tickers) != 199:
        raise ValueError("Active ASX 200 roster must contain exactly 199 tickers")

    with CaptureLease(engine) as lease:
        if latest_closed_session(datetime.now(UTC)) != day:
            raise CaptureInterruptedError(f"ASX 200 session {day} is no longer the latest 5pm")
        completed = completed_session_tickers(engine, day)
        store = PostgresFinancialDataStore(engine, lease=lease)
        provider = YFinanceProvider()
        captured = 0
        failed: list[str] = []
        with PacedSession() as session:
            for symbol in tickers:
                if symbol in completed:
                    continue
                session.check_awake()
                if latest_closed_session(datetime.now(UTC)) != day:
                    raise CaptureInterruptedError(
                        f"ASX 200 profile capture for {day} ran past the next session close"
                    )
                ticker = AsxTicker.parse(symbol)
                run_id = str(uuid4())
                store.start_ingestion_run(run_id, ticker, ticker.yahoo_symbol, datetime.now(UTC))
                try:
                    result = provider.fetch_profile(ticker, session=session)
                    session.check_awake()
                    if result.company_profile is None:
                        raise ValueError(f"{symbol}: Yahoo returned no company profile")
                    fetched_at = result.company_profile.fetched_at_utc.astimezone(SYDNEY)
                    late = fetched_at.date() != day
                    if late:
                        validate_late_profile(
                            result.company_profile.profile_payload, day, datetime.now(UTC)
                        )
                    price_bar = provider.fetch_daily_price(ticker, day, session=session)
                    session.check_awake()
                    if latest_closed_session(datetime.now(UTC)) != day:
                        raise CaptureInterruptedError(
                            f"{symbol}: price fetch ran past next session close"
                        )
                except Exception as exc:
                    session.check_awake()
                    store.mark_ingestion_run_failed(
                        run_id, completed_at_utc=datetime.now(UTC), message=str(exc)
                    )
                    if isinstance(exc, CaptureInterruptedError):
                        raise
                    if latest_closed_session(datetime.now(UTC)) != day:
                        raise CaptureInterruptedError(
                            f"ASX 200 profile capture for {day} ran past the next session close"
                        ) from exc
                    failed.append(f"{symbol}: {exc}")
                    LOGGER.warning("%s failed during ASX 200 capture: %s", symbol, exc)
                    continue
                try:
                    store.complete_ingestion_run(
                        ingestion_run_id=run_id,
                        ticker=ticker,
                        yahoo_symbol=ticker.yahoo_symbol,
                        status=IngestionRunStatus.SUCCEEDED.value,
                        completed_at_utc=datetime.now(UTC),
                        message=(
                            f"Late profile mapped to expected session {day}; actual fetch retained."
                            if late
                            else "Point-in-time company profile and daily price captured."
                        ),
                        company_profile=result.company_profile,
                        daily_price_bars=[price_bar],
                        statement_snapshots=[],
                        raw_payloads=result.raw_payloads,
                        segment_failures=[],
                    )
                except Exception as exc:
                    store.mark_ingestion_run_failed(
                        run_id, completed_at_utc=datetime.now(UTC), message=str(exc)
                    )
                    raise
                if late:
                    with engine.begin() as connection:
                        lease.assert_owned(connection)
                        raw_id = connection.scalar(
                            select(raw_source_payloads.c.raw_payload_id).where(
                                raw_source_payloads.c.run_id == run_id,
                                raw_source_payloads.c.segment_name == "company-profile",
                            )
                        )
                        if raw_id is None:
                            raise RuntimeError(
                                f"{symbol}: completed run has no company-profile payload"
                            )
                        mapping = pg_insert(asx_profile_backfills).values(
                            session_date=day, ticker=symbol, raw_payload_id=raw_id
                        )
                        connection.execute(
                            mapping.on_conflict_do_update(
                                index_elements=[
                                    asx_profile_backfills.c.session_date,
                                    asx_profile_backfills.c.ticker,
                                ],
                                set_={
                                    "raw_payload_id": mapping.excluded.raw_payload_id,
                                    "created_at": datetime.now(UTC),
                                },
                            )
                        )
                        lease.assert_owned(connection)
                captured += 1
        if failed:
            raise RuntimeError(
                f"Captured {captured}/{captured + len(failed)} profiles and daily prices; "
                f"{len(failed)} failed: {'; '.join(failed)}"
            )
        LOGGER.info(
            "Captured %s ASX 200 profiles and daily prices for %s (%s already stored)",
            captured,
            day,
            len(completed),
        )
        return captured


def check(now: datetime | None = None, target: date | None = None) -> int:
    engine = create_engine(get_settings().database_url, pool_pre_ping=True)
    try:
        return capture(engine, now, target)
    finally:
        engine.dispose()


def register_workflows(hatchet: Hatchet) -> Any:
    job = hatchet.workflow(
        name="asx-200-profile-capture",
        on_crons=["0 7 * * *"],
        cron_input=CaptureInput(),
        input_validator=CaptureInput,
        idempotency=StatusBasedIdempotencyConfig(
            key_expression='input.date + ":" + input.missing', fallback_ttl=timedelta(hours=12)
        ),
        concurrency=1,
    )

    @job.task(execution_timeout=timedelta(hours=7))
    def capture_task(input: CaptureInput, ctx: Any) -> dict[str, str | None]:
        now = datetime.now(UTC)
        day = latest_closed_session(now)
        if input.date and input.date != day.isoformat():
            raise RuntimeError(f"ASX 200 profile capture for {input.date} is no longer eligible")
        check(now, day)
        return {"target": day.isoformat()}

    return job
