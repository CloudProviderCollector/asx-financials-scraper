"""Save changed ASX listed-company CSVs as durable repository snapshots."""

import base64
import csv
import logging
import os
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from typing import Any
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import requests
from hatchet_sdk import Hatchet
from hatchet_sdk.types.idempotency import StatusBasedIdempotencyConfig
from pydantic import BaseModel

from asx_financials.application.services import DEFAULT_ASX_LISTED_COMPANIES_URL
from asx_financials.infrastructure.providers.asx_listed_companies_provider import (
    AsxListedCompaniesCsvProvider,
)

LOGGER = logging.getLogger(__name__)
SYDNEY = ZoneInfo("Australia/Sydney")
REPO = "CloudProviderCollector/asx-financials-scraper"
SNAPSHOT_DIR = "data/asx-listed-companies"
API = f"https://api.github.com/repos/{REPO}"


class SnapshotInput(BaseModel):
    date: str = ""


def company_rows(content: bytes) -> tuple[tuple[str, ...], ...]:
    """Compare company records, not the timestamp or their order in the source file."""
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
    companies: dict[str, tuple[str, ...]] = {}
    for row in rows[header + 1 :]:
        if not row or all(not field.strip() for field in row):
            continue
        if len(row) != 3 or not row[0].strip() or not row[1].strip():
            raise ValueError(f"ASX CSV has an incomplete company row: {row!r}")
        values = tuple(field.strip() for field in row)
        if values[1] in companies:
            raise ValueError(f"ASX CSV contains duplicate ASX code: {values[1]}")
        companies[values[1]] = values
    if not companies:
        raise ValueError("ASX CSV has no company rows")
    return tuple(companies[code] for code in sorted(companies))


def download_csv() -> bytes:
    request = Request(
        DEFAULT_ASX_LISTED_COMPANIES_URL,
        headers={"User-Agent": AsxListedCompaniesCsvProvider.USER_AGENT},
    )
    with urlopen(request, timeout=30) as response:
        return response.read()


class GitHubSnapshots:
    def __init__(self, token: str, branch: str, session: requests.Session) -> None:
        self.branch = branch
        self.session = session
        self.session.headers.update(
            {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
        )

    def latest(self) -> tuple[str, bytes] | None:
        response = self.session.get(
            f"{API}/git/trees/{self.branch}", params={"recursive": "1"}, timeout=30
        )
        response.raise_for_status()
        tree = response.json()
        if tree.get("truncated"):
            raise RuntimeError("GitHub tree was truncated; cannot determine latest ASX snapshot")
        paths = {
            entry["path"]: entry["sha"]
            for entry in tree["tree"]
            if entry["type"] == "blob"
            and entry["path"].startswith(f"{SNAPSHOT_DIR}/asx-listed-companies_")
            and entry["path"].endswith(".csv")
        }
        if not paths:
            return None
        path = max(paths)
        response = self.session.get(f"{API}/git/blobs/{paths[path]}", timeout=30)
        response.raise_for_status()
        blob = response.json()
        if blob["encoding"] != "base64":
            raise ValueError(f"Unexpected GitHub blob encoding for {path}")
        return path, base64.b64decode(blob["content"], validate=False)

    def create(self, path: str, content: bytes) -> requests.Response:
        response = self.session.put(
            f"{API}/contents/{path}",
            json={
                "message": f"Snapshot ASX listed companies {path.rsplit('/', 1)[-1]}",
                "content": base64.b64encode(content).decode("ascii"),
                "branch": self.branch,
            },
            timeout=30,
        )
        if response.status_code not in (409, 422):
            response.raise_for_status()
        return response


def snapshot(content: bytes, now: datetime, store: GitHubSnapshots) -> str | None:
    current = company_rows(content)
    day = now.astimezone(SYDNEY).date().isoformat()
    prefix = f"{SNAPSHOT_DIR}/asx-listed-companies_{day}"
    for _ in range(5):
        latest = store.latest()
        if latest is not None and company_rows(latest[1]) == current:
            return None
        path = f"{prefix}.csv"
        if latest is not None and latest[0].startswith(prefix):
            stem = latest[0].removesuffix(".csv")
            suffix = stem.removeprefix(prefix)
            number = int(suffix[1:]) + 1 if suffix.startswith("_") else 2
            path = f"{prefix}_{number:02d}.csv"
        response = store.create(path, content)
        if response.status_code == 201:
            LOGGER.info("Saved ASX listed-company snapshot %s", path)
            return path
        if response.status_code == 422:
            # Only retry a validation error if another writer created this exact path.
            check = store.latest()
            if check is None or check[0] != path:
                response.raise_for_status()
        LOGGER.warning("Concurrent ASX snapshot write for %s; rechecking latest", path)
    raise RuntimeError("Could not save ASX snapshot after concurrent updates")


def check(now: datetime | None = None) -> str | None:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise RuntimeError(
            "Set GITHUB_TOKEN with Contents: read and write access for ASX snapshots"
        )
    branch = os.environ.get("ASX_SNAPSHOT_BRANCH", "main")
    with requests.Session() as session:
        return snapshot(
            download_csv(), now or datetime.now(UTC), GitHubSnapshots(token, branch, session)
        )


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
    def snapshot_task(input: SnapshotInput, ctx: Any) -> dict[str, str | None]:
        now = datetime.now(UTC)
        local = now.astimezone(SYDNEY)
        if input.date:
            target = date.fromisoformat(input.date)
            if target > local.date() or (target == local.date() and local.hour < 17):
                raise ValueError(f"ASX snapshot catch-up for {target} is not due")
        else:
            if local.hour != 17:
                return {"target": None, "path": None}
            target = local.date()
        return {"target": target.isoformat(), "path": check(now)}

    return job
