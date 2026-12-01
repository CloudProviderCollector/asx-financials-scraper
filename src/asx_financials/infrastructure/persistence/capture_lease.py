"""Renewable, fenced database lease for ASX profile capture."""

import logging
import threading
from types import TracebackType
from uuid import uuid4

from sqlalchemy import Connection, Engine, text

LOGGER = logging.getLogger(__name__)
LEASE_SECONDS = 120
RENEW_SECONDS = 20
LEASE_NAME = "asx-200-profiles"


class CaptureLease:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self.owner = str(uuid4())
        self._stop = threading.Event()
        self._lost: Exception | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "CaptureLease":
        with self.engine.begin() as connection:
            owner = connection.scalar(
                text(
                    "INSERT INTO profile_capture_leases (name, owner_id, expires_at) "
                    "VALUES (:name, :owner, clock_timestamp() + :seconds * interval '1 second') "
                    "ON CONFLICT (name) DO UPDATE SET "
                    "owner_id = EXCLUDED.owner_id, expires_at = EXCLUDED.expires_at "
                    "WHERE profile_capture_leases.expires_at <= clock_timestamp() "
                    "RETURNING owner_id"
                ),
                {"name": LEASE_NAME, "owner": self.owner, "seconds": LEASE_SECONDS},
            )
        if owner != self.owner:
            raise RuntimeError("ASX 200 profile capture lease is held by another worker")
        self._thread = threading.Thread(target=self._renew_loop, daemon=True)
        self._thread.start()
        return self

    def assert_owned(self, connection: Connection) -> None:
        if self._lost is not None:
            raise RuntimeError("ASX 200 profile capture lease renewal failed") from self._lost
        owner = connection.scalar(
            text(
                "UPDATE profile_capture_leases "
                "SET expires_at = clock_timestamp() + :seconds * interval '1 second' "
                "WHERE name = :name AND owner_id = :owner "
                "AND expires_at > clock_timestamp() RETURNING owner_id"
            ),
            {"name": LEASE_NAME, "owner": self.owner, "seconds": LEASE_SECONDS},
        )
        if owner != self.owner:
            raise RuntimeError("ASX 200 profile capture lease expired or was taken over")

    def _renew_loop(self) -> None:
        while not self._stop.wait(RENEW_SECONDS):
            try:
                with self.engine.begin() as connection:
                    self.assert_owned(connection)
            except Exception as exc:
                self._lost = exc
                LOGGER.exception("ASX 200 profile capture lease renewal failed")
                return

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        with self.engine.begin() as connection:
            connection.execute(
                text("DELETE FROM profile_capture_leases WHERE name = :name AND owner_id = :owner"),
                {"name": LEASE_NAME, "owner": self.owner},
            )
        if exc_type is None and self._lost is not None:
            raise RuntimeError("ASX 200 profile capture lease renewal failed") from self._lost
