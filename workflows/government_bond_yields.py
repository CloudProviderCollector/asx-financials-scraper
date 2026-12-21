"""Source-separated daily government bond benchmark yields (percent per annum)."""

import base64
import csv
import gzip
import io
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import requests
from hatchet_sdk import Hatchet
from pydantic import BaseModel
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.dialects.postgresql import insert

from asx_financials.config import get_settings
from asx_financials.infrastructure.persistence.schema import (
    government_bond_yield_progress as progress_table,
)
from asx_financials.infrastructure.persistence.schema import government_bond_yields as yields_table

LOGGER = logging.getLogger(__name__)
FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
RBA_URL = "https://www.rba.gov.au/statistics/tables/csv/f2-data.csv"
CHART_URL = "https://charts-api.tradingeconomics.com/markets/"
AUTH_URL = "https://api.tradingeconomics.com/markets/historical/usgg10yr:ind"
CHART_KEY = b"tradingeconomics-charts-core-api-key"
SOURCE_TE = "Trading Economics"
SPAN = "4y"  # Five-year and longer chart spans are aggregated rather than daily.


@dataclass(frozen=True)
class Series:
    country: str
    tenor: int
    official: str
    chart: str


SERIES = (
    Series("US", 2, "DGS2", "USGG2YR:IND"),
    Series("US", 3, "DGS3", "USGG3Y:IND"),
    Series("US", 5, "DGS5", "USGG5YR:IND"),
    Series("US", 10, "DGS10", "USGG10YR:IND"),
    Series("AU", 2, "FCMYGBAG2D", "GACGB2Y:IND"),
    Series("AU", 3, "FCMYGBAG3D", "GACGB3Y:IND"),
    Series("AU", 5, "FCMYGBAG5D", "GACGB5Y:IND"),
    Series("AU", 10, "FCMYGBAG10D", "GACGB10:IND"),
)


def _number(raw: Any) -> Decimal:
    if isinstance(raw, bool) or raw is None or str(raw).strip() == "":
        raise ValueError(f"Invalid yield: {raw!r}")
    try:
        value = Decimal(str(raw).strip())
    except InvalidOperation as exc:
        raise ValueError(f"Invalid yield: {raw!r}") from exc
    if not value.is_finite():
        raise ValueError(f"Non-finite yield: {raw!r}")
    return value


def _response(session: requests.Session, url: str, **kwargs: Any) -> requests.Response:
    response = session.get(url, timeout=40, **kwargs)
    response.raise_for_status()
    return response


def _authenticate(session: requests.Session, key: str) -> None:
    try:
        response = session.get(AUTH_URL, params={"c": key}, timeout=40)
    except requests.RequestException:
        raise RuntimeError("Trading Economics authentication network request failed") from None
    if response.status_code != 200:
        raise RuntimeError(f"Trading Economics authentication returned HTTP {response.status_code}")


def fred_rows(session: requests.Session, series: Series) -> list[tuple[date, Decimal]]:
    try:
        response = _response(session, FRED_URL, params={"id": series.official})
        content = response.content.decode("utf-8-sig")
    except requests.HTTPError as exc:
        if exc.response is None or exc.response.status_code != 403:
            raise
        symbol = series.official
        page = _response(session, f"https://fred.stlouisfed.org/data/{symbol}.txt").text
        if f"<td>{symbol}</td>" not in page:
            raise ValueError(f"Unexpected FRED table for {symbol}") from exc
        # FRED renders the first rows as HTML and embeds the rest as #date|value.
        points = re.findall(
            r'(?:<th[^>]*>|#)(\d{4}-\d{2}-\d{2})(?:</th>\s*<td[^>]*>|\|)\s*([^<\s]+)',
            page,
        )
        if not points or f"<td>{points[0][0]} to {points[-1][0]}</td>" not in page:
            raise ValueError(f"Incomplete FRED table for {symbol}") from exc
        content = f"observation_date,{symbol}\n" + "\n".join(f"{d},{v}" for d, v in points)
    reader = csv.DictReader(io.StringIO(content))
    if reader.fieldnames != ["observation_date", series.official]:
        raise ValueError(f"Unexpected FRED headers for {series.official}: {reader.fieldnames}")
    rows: list[tuple[date, Decimal]] = []
    for row in reader:
        if None in row or not row["observation_date"]:
            raise ValueError(f"Malformed FRED {series.official} row: {row}")
        day = date.fromisoformat(row["observation_date"])
        if rows and day <= rows[-1][0]:
            raise ValueError(f"Unsorted FRED {series.official} date: {day}")
        if not row[series.official] or row[series.official] == ".":
            continue
        rows.append((day, _number(row[series.official])))
    if not rows:
        raise ValueError(f"FRED {series.official} returned no yields")
    return rows


def rba_rows(response: requests.Response) -> dict[str, list[tuple[date, Decimal]]]:
    reader = csv.reader(io.StringIO(response.content.decode("cp1252")))
    lines = list(reader)
    expected = {series.official for series in SERIES if series.country == "AU"}
    header = next((i for i, row in enumerate(lines) if row and row[0] == "Series ID"), None)
    if header is None:
        raise ValueError("RBA F2 missing Series ID header")
    ids = lines[header]
    if any(ids.count(series) != 1 for series in expected):
        raise ValueError(f"RBA F2 missing or duplicated bond IDs: {ids}")
    units = next((row for row in lines[:header] if row and row[0] == "Units"), None)
    columns = {series: ids.index(series) for series in expected}
    if units is None or any(
        len(units) <= column or units[column] != "Per cent per annum" for column in columns.values()
    ):
        raise ValueError("RBA F2 bond units are not per cent per annum")
    results: dict[str, list[tuple[date, Decimal]]] = {series: [] for series in expected}
    previous_day: date | None = None
    for row in lines[header + 1 :]:
        if not row or not any(cell.strip() for cell in row):
            continue
        day = datetime.strptime(row[0], "%d-%b-%Y").date()
        if previous_day is not None and day <= previous_day:
            raise ValueError(f"Unsorted RBA F2 date: {day}")
        previous_day = day
        for series, column in columns.items():
            if len(row) > column and row[column].strip():
                results[series].append((day, _number(row[column])))
    if any(not values for values in results.values()):
        raise ValueError("RBA F2 returned no yields for at least one requested tenor")
    return results


def chart_rows(response: requests.Response, symbol: str) -> list[tuple[date, Decimal]]:
    encoded = response.json()
    if not isinstance(encoded, str):
        raise ValueError("Trading Economics chart response is not an encoded string")
    raw = base64.b64decode(encoded, validate=True)
    compressed = bytes(byte ^ CHART_KEY[i % len(CHART_KEY)] for i, byte in enumerate(raw))
    payload = json.loads(gzip.decompress(compressed))
    if payload.get("agr") != "1d" or payload.get("span") != SPAN:
        raise ValueError(f"Trading Economics chart is not daily {SPAN} data for {symbol}")
    series = payload.get("series")
    if not isinstance(series, list) or len(series) != 1:
        raise ValueError(f"Trading Economics returned unexpected series for {symbol}")
    item = series[0]
    if item.get("symbol") != symbol or item.get("unit") != "percent":
        raise ValueError(f"Trading Economics symbol or unit mismatch for {symbol}")
    rows: list[tuple[date, Decimal]] = []
    seen: set[date] = set()
    for point in item["data"]:
        if not isinstance(point, list) or len(point) < 2:
            raise ValueError(f"Malformed Trading Economics point for {symbol}: {point!r}")
        stamp = point[0]
        if isinstance(stamp, bool) or not isinstance(stamp, int):
            raise ValueError(f"Invalid Trading Economics timestamp for {symbol}: {stamp!r}")
        moment = datetime.fromtimestamp(stamp, UTC)
        if moment.time().isoformat() != "00:00:00":
            raise ValueError(f"Non-daily Trading Economics timestamp for {symbol}: {stamp}")
        day = moment.date()
        if day in seen or (rows and day < rows[-1][0]):
            raise ValueError(f"Duplicate or unsorted Trading Economics date for {symbol}: {day}")
        seen.add(day)
        rows.append((day, _number(point[1])))
    if not rows:
        raise ValueError(f"Trading Economics returned no daily yields for {symbol}")
    return rows


def _progress(engine: Engine, source: str, symbol: str) -> tuple[date, date] | None:
    with engine.connect() as connection:
        row = connection.execute(
            select(progress_table.c.last_observation_date, progress_table.c.checked_through).where(
                progress_table.c.source == source, progress_table.c.source_series == symbol
            )
        ).first()
    return (row[0], row[1]) if row else None


def save_rows(
    engine: Engine,
    series: Series,
    source: str,
    symbol: str,
    rows: list[tuple[date, Decimal]],
    through: date,
) -> int:
    """Commit each series and its checkpoint together; retries never overwrite another source."""
    if not rows or rows[-1][0] > through:
        raise ValueError(f"Invalid {symbol} observation range through {through}")
    stamp = datetime.now(UTC)
    count = 0
    with engine.begin() as connection:
        for offset in range(0, len(rows), 1000):
            values = [
                dict(
                    country=series.country,
                    tenor_years=series.tenor,
                    source=source,
                    source_series=symbol,
                    observation_date=day,
                    yield_percent=value,
                    fetched_at=stamp,
                )
                for day, value in rows[offset : offset + 1000]
            ]
            statement = insert(yields_table).values(values)
            result = connection.execute(
                statement.on_conflict_do_update(
                    index_elements=["source", "source_series", "observation_date"],
                    set_={
                        "yield_percent": statement.excluded.yield_percent,
                        "fetched_at": statement.excluded.fetched_at,
                    },
                )
            )
            count += result.rowcount
        checkpoint = insert(progress_table).values(
            source=source,
            source_series=symbol,
            last_observation_date=rows[-1][0],
            checked_through=through,
            completed_at=stamp,
        )
        connection.execute(
            checkpoint.on_conflict_do_update(
                index_elements=["source", "source_series"],
                set_={
                    "last_observation_date": checkpoint.excluded.last_observation_date,
                    "checked_through": checkpoint.excluded.checked_through,
                    "completed_at": checkpoint.excluded.completed_at,
                },
            )
        )
    return count


def refresh_official(engine: Engine, session: requests.Session, through: date) -> None:
    """Backfill new series and refresh published observations through the target date."""
    errors: list[Exception] = []
    rba = None
    for series in SERIES:
        source = "FRED" if series.country == "US" else "RBA"
        symbol = series.official
        try:
            previous = _progress(engine, source, symbol)
            if previous and previous[1] >= through:
                continue
            if source == "FRED":
                rows = fred_rows(session, series)
            else:
                if rba is None:
                    rba = rba_rows(_response(session, RBA_URL))
                rows = rba[symbol]
            # Resume from the observation, not the check date: publication can lag.
            start = previous[0] if previous else date.min
            eligible = [(day, value) for day, value in rows if start <= day <= through]
            if not eligible:
                raise ValueError(f"{symbol}: no observations between {start} and {through}")
            save_rows(engine, series, source, symbol, eligible, through)
            LOGGER.info(
                "Checked %s %s through %s; latest %s", source, symbol, through, eligible[-1][0]
            )
        except Exception as exc:
            LOGGER.exception("%s refresh failed for %s", source, symbol)
            errors.append(exc)
    if errors:
        raise RuntimeError(f"Official yield refresh failed for {len(errors)} series") from errors[0]


def collect(engine: Engine, session: requests.Session, through: date) -> None:
    errors: list[Exception] = []
    for series in SERIES:
        try:
            previous = _progress(engine, SOURCE_TE, series.chart)
            response = _response(
                session, CHART_URL + series.chart.lower(), params={"span": SPAN, "ohlc": 0}
            )
            rows = chart_rows(response, series.chart)
            if previous and previous[0] < rows[0][0] - timedelta(days=1):
                raise RuntimeError(
                    f"{series.chart}: daily chart begins {rows[0][0]}, after last stored "
                    f"{previous[0]}; cannot fill downtime without losing daily dates"
                )
            eligible = [(day, value) for day, value in rows if day <= through]
            if not eligible:
                raise ValueError(f"{series.chart}: no observations on or before {through}")
            if through.weekday() < 5 and eligible[-1][0] < through:
                raise RuntimeError(f"{series.chart}: no published yield for {through}; retry later")
            if previous and previous[1] >= through and previous[0] >= eligible[-1][0]:
                continue
            save_rows(engine, series, SOURCE_TE, series.chart, eligible, through)
            LOGGER.info("Checked %s daily yields through %s", series.chart, through)
        except Exception as exc:
            LOGGER.exception("Trading Economics collection failed for %s", series.chart)
            errors.append(exc)
    if errors:
        raise RuntimeError(
            f"Trading Economics collection failed for {len(errors)} series"
        ) from errors[0]


class CaptureInput(BaseModel):
    date: str = ""


def run(now: datetime | None = None) -> None:
    key = os.getenv("TRADING_ECONOMICS_API_KEY", "")
    through = (now or datetime.now(UTC)).date() - timedelta(days=1)
    with requests.Session() as session:
        engine = create_engine(get_settings().database_url, pool_pre_ping=True)
        try:
            try:
                refresh_official(engine, session, through)
            finally:
                if key:
                    _authenticate(session, key)
                collect(engine, session, through)
        finally:
            engine.dispose()


def register_workflow(hatchet: Hatchet) -> Any:
    job = hatchet.workflow(
        name="government-bond-yields",
        on_crons=["0 1 * * *"],
        cron_input=CaptureInput(),
        input_validator=CaptureInput,
        concurrency=1,
    )

    @job.task(execution_timeout=timedelta(minutes=30))
    def capture(input: CaptureInput, ctx: Any) -> dict[str, str]:
        now = datetime.now(UTC)
        if input.date:
            day = date.fromisoformat(input.date)
            if day > now.date() - timedelta(days=1):
                raise ValueError("Bond yield target date is not yet due")
        else:
            day = now.date() - timedelta(days=1)
        run(datetime.combine(day + timedelta(days=1), datetime.min.time(), UTC))
        return {"checked_through": day.isoformat()}

    return job
