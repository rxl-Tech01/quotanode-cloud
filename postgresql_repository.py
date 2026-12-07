"""PostgreSQL runtime storage for the existing readings schema."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Iterator, Mapping

from database_boundary import (
    DatabaseErrorKind,
    DatabaseFailure,
    DatabaseTransaction,
    HardwareStatusSnapshot,
    Reading,
    ReadingRepository,
    RepositoryAvailability,
    as_utc,
)

if TYPE_CHECKING:
    from psycopg import Connection


_FIELDS = (
    'device_id, "nodeId", source, operator, provider, signal, temperature, humidity, '
    'quota, quota_status, quota_check_status, "expiredDate", received_at, heartbeat_at, '
    'quota_checked_at, status'
)
_READ_FIELDS = f"id, {_FIELDS}"
_READING_LOCK_NAMESPACE = 0x514E5254  # Separate from the schema migration lock.
_UNKNOWN_COMMIT_STATES = {"40003", "57P01", "57P02", "57P03"}


def connect_postgresql_repository(database_url: str | None) -> PostgreSQLReadingRepository:
    """Open one request-owned, TLS connection through the PostgreSQL pooler."""
    if not database_url or not database_url.strip():
        raise DatabaseFailure(DatabaseErrorKind.CONNECTION)

    try:
        from psycopg import Error, connect
        from psycopg.conninfo import conninfo_to_dict
        from psycopg.rows import dict_row
    except ImportError:
        raise DatabaseFailure(DatabaseErrorKind.CONNECTION) from None

    try:
        options = conninfo_to_dict(database_url)
        host = options.get("host", "")
        sslmode = options.get("sslmode", "require")
        if (not host.split(".", 1)[0].endswith("-pooler") or "," in host
                or options.get("hostaddr") or options.get("service")
                or sslmode not in {"require", "verify-ca", "verify-full"}):
            raise DatabaseFailure(DatabaseErrorKind.CONNECTION)
        connection = connect(
            database_url, autocommit=True, row_factory=dict_row, connect_timeout=5,
            prepare_threshold=None, sslmode=sslmode, hostaddr="",
        )
    except Error:
        raise DatabaseFailure(DatabaseErrorKind.CONNECTION) from None

    return PostgreSQLReadingRepository(connection, Error)


class PostgreSQLReadingRepository(ReadingRepository):
    """Operate on an injected Psycopg connection with dictionary rows."""

    def __init__(self, connection: Connection, driver_error: type[Exception]):
        self._connection = connection
        self._driver_error = driver_error

    def _error_kind(self, error: Exception) -> DatabaseErrorKind:
        state = getattr(error, "sqlstate", None) or ""
        if state in {"42P01", "42703", "3F000"}:
            return DatabaseErrorKind.SCHEMA
        if state.startswith("23"):
            return DatabaseErrorKind.CONSTRAINT
        if state.startswith("08") or self._connection.closed:
            return DatabaseErrorKind.CONNECTION
        return DatabaseErrorKind.QUERY

    @contextmanager
    def transaction(self) -> Iterator[DatabaseTransaction]:
        ready_to_commit = False
        try:
            with self._connection.transaction() as transaction:
                yield transaction
                ready_to_commit = True
        except self._driver_error as error:
            state = getattr(error, "sqlstate", None) or ""
            if ready_to_commit and (not state or state.startswith("08") or state in _UNKNOWN_COMMIT_STATES):
                raise DatabaseFailure(DatabaseErrorKind.AMBIGUOUS_COMMIT) from None
            raise DatabaseFailure(DatabaseErrorKind.TRANSACTION) from None

    def _query(self, sql: str, params: tuple[Any, ...], *, many: bool = False):
        try:
            with self._connection.cursor() as cursor:
                cursor.execute(sql, params)
                return cursor.fetchall() if many else cursor.fetchone()
        except self._driver_error as error:
            raise DatabaseFailure(self._error_kind(error)) from None

    @staticmethod
    def _from_row(row: Mapping[str, Any]) -> Reading:
        try:
            return Reading.from_mapping(row)
        except (TypeError, ValueError, OverflowError):
            raise DatabaseFailure(DatabaseErrorKind.SCHEMA) from None

    def _insert_reading(self, reading: Reading, *, preserve_failed_quota: bool = False) -> Reading:
        try:
            received_at = as_utc(reading.received_at)
            heartbeat_at = as_utc(reading.heartbeat_at)
            quota_checked_at = as_utc(reading.quota_checked_at)
        except (TypeError, ValueError, OverflowError):
            raise DatabaseFailure(DatabaseErrorKind.VALIDATION) from None

        quota = reading.quota if reading.quota_status != "failed" or preserve_failed_quota else None
        row = self._query(
            f"""INSERT INTO readings ({_FIELDS})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING {_READ_FIELDS}""",
            (reading.device_id or reading.nodeId, reading.nodeId or reading.device_id, reading.source,
             reading.operator if reading.operator is not None else reading.provider,
             reading.provider if reading.provider is not None else reading.operator,
             reading.signal, reading.temperature, reading.humidity, quota, reading.quota_status,
             reading.quota_check_status, reading.expired_date, received_at, heartbeat_at,
             quota_checked_at, reading.status),
        )
        if row is None:
            raise DatabaseFailure(DatabaseErrorKind.QUERY)
        return self._from_row(row)

    def insert_reading(self, reading: Reading) -> Reading:
        with self.transaction():
            self._lock_device(reading.source, reading.device_id or reading.nodeId)
            return self._insert_reading(reading)

    def _lock_device(self, source: str, device_id: str | None) -> None:
        if not device_id:
            raise DatabaseFailure(DatabaseErrorKind.VALIDATION)
        # Take the lock before the SELECT so the first reading is serialized too.
        self._query("SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
                    (_READING_LOCK_NAMESPACE, f"{source}:{device_id}"))

    def record_reading(self, reading: Reading) -> Reading:
        device_id = reading.device_id or reading.nodeId
        with self.transaction():
            self._lock_device(reading.source, device_id)
            previous = self.get_latest_reading(reading.source, device_id)
            if reading.quota_status != "success" and previous and previous.quota_checked_at is not None:
                reading = replace(
                    reading,
                    quota=(previous.quota if reading.quota_status == "unknown" and reading.quota is None
                           else reading.quota),
                    expired_date=previous.expired_date if reading.expired_date is None else reading.expired_date,
                    quota_checked_at=previous.quota_checked_at,
                )
            return self._insert_reading(reading)

    def get_latest_reading(self, source: str, device_id: str | None = None) -> Reading | None:
        readings = self.list_readings(source, device_id, 1)
        return readings[0] if readings else None

    def list_readings(self, source: str, device_id: str | None, limit: int) -> list[Reading]:
        conditions = []
        params = []
        if source != "all":
            conditions.append("source = %s")
            params.append(source)
        if device_id is not None:
            conditions.append('(device_id = %s OR "nodeId" = %s)')
            params.extend((device_id, device_id))
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        rows = self._query(f"SELECT {_READ_FIELDS} FROM readings{where} ORDER BY id DESC LIMIT %s",
                           (*params, limit), many=True)
        return [self._from_row(row) for row in rows]

    def get_latest_hardware_reading(self) -> Reading | None:
        return self.get_latest_reading("hardware")

    def get_hardware_status_snapshot(self) -> HardwareStatusSnapshot:
        return HardwareStatusSnapshot(RepositoryAvailability.AVAILABLE, self.get_latest_hardware_reading())

    def get_simulation_summary(self) -> tuple[int, datetime | None]:
        row = self._query("SELECT COUNT(*) AS count, MAX(received_at) AS last_seen FROM readings WHERE source = %s",
                          ("simulation",))
        try:
            return row["count"], as_utc(row["last_seen"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise DatabaseFailure(DatabaseErrorKind.SCHEMA) from None

    def get_legacy_latest_reading(self, node_id: str) -> Reading | None:
        return self.get_latest_reading("hardware", node_id)

    def list_legacy_readings(self, node_id: str, limit: int) -> list[Reading]:
        return self.list_readings("hardware", node_id, limit)

    def record_legacy_heartbeat(self, node_id: str, values: Mapping[str, Any]) -> Reading:
        with self.transaction():
            self._lock_device("hardware", node_id)
            previous = self.get_legacy_latest_reading(node_id) or Reading()
            received_at = values.get("received_at") or datetime.now(timezone.utc)
            check = values.get("quotaCheck")
            reading = replace(
                previous, id=None, device_id=node_id, nodeId=node_id, source="hardware", status="Online",
                received_at=received_at, heartbeat_at=received_at, temperature=None, humidity=None,
                provider=values.get("provider", previous.provider), operator=values.get("provider", previous.operator),
                signal=values.get("signal", previous.signal), quota_status=check or previous.quota_status,
                quota_check_status=check or previous.quota_check_status,
            )
            if check == "success":
                reading = replace(reading, quota=values["quota"], expired_date=values["expiredDate"],
                                  quota_checked_at=received_at)
            return self._insert_reading(reading, preserve_failed_quota=True)

    def close(self) -> None:
        self._connection.close()
