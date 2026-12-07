"""SQLite implementation of ReadingRepository using an injected connection."""

from __future__ import annotations

import itertools
import sqlite3
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, Mapping, Sequence

from database_boundary import (
    DatabaseErrorKind,
    DatabaseFailure,
    HardwareStatusSnapshot,
    Reading,
    ReadingRepository,
    RepositoryAvailability,
    api_timestamp,
)

_SAVEPOINT_IDS = itertools.count(1)

_COLUMNS = (
    "id", "device_id", '"nodeId"', "source", "operator", "provider", "signal",
    "temperature", "humidity", "quota", "quota_status", "quota_check_status", '"expiredDate"',
    "received_at", "heartbeat_at", "quota_checked_at", "status",
)


def _db_values(reading: Reading, *, preserve_failed_quota: bool = False) -> tuple[Any, ...]:
    return (
        reading.device_id or reading.nodeId,
        reading.nodeId or reading.device_id,
        reading.source,
        reading.operator if reading.operator is not None else reading.provider,
        reading.provider if reading.provider is not None else reading.operator,
        reading.signal, reading.temperature, reading.humidity,
        reading.quota if preserve_failed_quota or reading.legacy_preserve_failed_quota else (None if reading.quota_status == "failed" else reading.quota),
        reading.quota_status, reading.quota_check_status, reading.expired_date,
        api_timestamp(reading.received_at), api_timestamp(reading.heartbeat_at),
        api_timestamp(reading.quota_checked_at), reading.status,
    )


def _from_row(row: sqlite3.Row | tuple[Any, ...]) -> Reading:
    if isinstance(row, Mapping):
        values = dict(row)
    elif isinstance(row, sqlite3.Row):
        values = dict(row)
    else:
        values = dict(zip(("id", "device_id", "nodeId", "source", "operator", "provider",
                           "signal", "temperature", "humidity", "quota", "quota_status", "quota_check_status",
                           "expiredDate", "received_at", "heartbeat_at", "quota_checked_at", "status"), row))
    if "expiredDate" in values:
        values["expired_date"] = values.pop("expiredDate")
    return Reading.from_mapping(values)


class _Transaction(AbstractContextManager["_Transaction"]):
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        self.savepoint: str | None = None

    def __enter__(self) -> "_Transaction":
        try:
            if self.connection.in_transaction:
                self.savepoint = f"repository_transaction_{next(_SAVEPOINT_IDS)}"
                self.connection.execute(f'SAVEPOINT "{self.savepoint}"')
            else:
                self.connection.execute("BEGIN")
            return self
        except sqlite3.Error as error:
            raise SQLiteReadingRepository._translate(error, transaction=True) from None

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        try:
            if exc_type is not None:
                if self.savepoint:
                    self.connection.execute(f'ROLLBACK TO SAVEPOINT "{self.savepoint}"')
                    self.connection.execute(f'RELEASE SAVEPOINT "{self.savepoint}"')
                elif self.connection.in_transaction:
                    self.connection.rollback()
            elif self.savepoint:
                self.connection.execute(f'RELEASE SAVEPOINT "{self.savepoint}"')
            elif self.connection.in_transaction:
                self.connection.commit()
        except sqlite3.Error as error:
            raise SQLiteReadingRepository._translate(error, transaction=True) from None
        return False


class SQLiteReadingRepository(ReadingRepository):
    """Repository bound to caller-owned SQLite connection; never opens a database."""

    def __init__(self, connection: sqlite3.Connection):
        if not isinstance(connection, sqlite3.Connection):
            raise DatabaseFailure(DatabaseErrorKind.VALIDATION)
        self._connection = connection
        self._connection.row_factory = sqlite3.Row

    def transaction(self) -> _Transaction:
        return _Transaction(self._connection)

    @staticmethod
    def _translate(error: sqlite3.Error, *, transaction: bool = False) -> DatabaseFailure:
        code = getattr(error, "sqlite_errorcode", None)
        primary_code = code & 0xFF if isinstance(code, int) else None
        if transaction:
            kind = DatabaseErrorKind.TRANSACTION
        elif isinstance(error, sqlite3.IntegrityError) or primary_code == sqlite3.SQLITE_CONSTRAINT:
            kind = DatabaseErrorKind.CONSTRAINT
        elif (isinstance(error, sqlite3.ProgrammingError)
              or primary_code in {sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_IOERR}
              or "closed" in str(error).lower()):
            kind = DatabaseErrorKind.CONNECTION
        else:
            kind = DatabaseErrorKind.QUERY
        return DatabaseFailure(kind)

    def _insert_reading(self, reading: Reading, *, preserve_failed_quota: bool = False) -> Reading:
        try:
            cur = self._connection.execute(
                '''INSERT INTO readings (
                    device_id, "nodeId", source, operator, provider, signal,
                    temperature, humidity, quota, quota_status, quota_check_status, "expiredDate",
                    received_at, heartbeat_at, quota_checked_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                _db_values(reading, preserve_failed_quota=preserve_failed_quota),
            )
            return _from_row(self._connection.execute(
                f"SELECT {', '.join(_COLUMNS)} FROM readings WHERE id = ?", (cur.lastrowid,)
            ).fetchone())
        except sqlite3.Error as error:
            raise self._translate(error) from None
        except (TypeError, ValueError):
            raise DatabaseFailure(DatabaseErrorKind.VALIDATION) from None

    def insert_reading(self, reading: Reading) -> Reading:
        try:
            with self.transaction():
                return self._insert_reading(reading)
        except DatabaseFailure:
            raise
        except (TypeError, ValueError):
            raise DatabaseFailure(DatabaseErrorKind.VALIDATION) from None

    def record_reading(self, reading: Reading) -> Reading:
        try:
            with self.transaction():
                previous = self.get_latest_reading(reading.source, reading.device_id or reading.nodeId)
                if reading.quota_status == "failed":
                    reading = Reading(**{
                        **reading.__dict__, "quota": None,
                        "expired_date": reading.expired_date or (previous.expired_date if previous else None),
                        "quota_checked_at": previous.quota_checked_at if previous else reading.quota_checked_at,
                    })
                elif reading.quota_status != "success" and previous:
                    reading = Reading(**{
                        **reading.__dict__,
                        "quota": previous.quota if reading.quota is None else reading.quota,
                        "expired_date": previous.expired_date if reading.expired_date is None else reading.expired_date,
                        "quota_checked_at": previous.quota_checked_at,
                    })
                return self._insert_reading(reading)
        except DatabaseFailure:
            raise
        except sqlite3.Error as error:
            raise self._translate(error) from None
        except (TypeError, ValueError):
            raise DatabaseFailure(DatabaseErrorKind.VALIDATION) from None

    def get_latest_reading(self, source: str, device_id: str | None = None) -> Reading | None:
        try:
            where, params = ("", ()) if source == "all" else ("WHERE source = ?", (source,))
            if device_id is not None:
                where += (" AND " if where else "WHERE ") + '(device_id = ? OR "nodeId" = ?)'
                params += (device_id, device_id)
            row = self._connection.execute(
                f"SELECT {', '.join(_COLUMNS)} FROM readings {where} ORDER BY id DESC LIMIT 1", params
            ).fetchone()
            return _from_row(row) if row else None
        except sqlite3.Error as error:
            raise self._translate(error) from None

    def list_readings(self, source: str, device_id: str | None, limit: int) -> Sequence[Reading]:
        try:
            where, params = ("", ()) if source == "all" else ("WHERE source = ?", (source,))
            if device_id is not None:
                where += (" AND " if where else "WHERE ") + '(device_id = ? OR "nodeId" = ?)'
                params += (device_id, device_id)
            rows = self._connection.execute(
                f"SELECT {', '.join(_COLUMNS)} FROM readings {where} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
            return [_from_row(row) for row in rows]
        except sqlite3.Error as error:
            raise self._translate(error) from None

    def get_latest_hardware_reading(self) -> Reading | None:
        return self.get_latest_reading("hardware")

    def get_hardware_status_snapshot(self) -> HardwareStatusSnapshot:
        try:
            table = self._connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = ? AND name = ?",
                ("table", "readings"),
            ).fetchone()
            if table is None:
                return HardwareStatusSnapshot(RepositoryAvailability.TABLE_MISSING, None)
            columns = {
                row["name"] for row in self._connection.execute(
                    "PRAGMA table_info(readings)"
                ).fetchall()
            }
            required = {"id", "source", "device_id", "nodeId", "heartbeat_at", "received_at"}
            if not required.issubset(columns):
                raise DatabaseFailure(DatabaseErrorKind.SCHEMA)
            row = self._connection.execute(
                f"SELECT {', '.join(_COLUMNS)} FROM readings "
                "WHERE source = ? ORDER BY id DESC LIMIT 1",
                ("hardware",),
            ).fetchone()
            return HardwareStatusSnapshot(
                RepositoryAvailability.AVAILABLE,
                _from_row(row) if row is not None else None,
            )
        except DatabaseFailure:
            raise
        except sqlite3.Error as error:
            raise self._translate(error) from None
        except (TypeError, ValueError, KeyError):
            raise DatabaseFailure(DatabaseErrorKind.SCHEMA) from None

    def get_simulation_summary(self) -> tuple[int, datetime | None]:
        try:
            row = self._connection.execute(
                "SELECT COUNT(*) AS count, MAX(received_at) AS last_seen FROM readings WHERE source = 'simulation'"
            ).fetchone()
            reading = _from_row({"received_at": row["last_seen"]}) if row["last_seen"] else None
            return row["count"], reading.received_at if reading else None
        except sqlite3.Error as error:
            raise self._translate(error) from None

    def close(self) -> None:
        self._connection.close()

    def get_legacy_latest_reading(self, node_id: str) -> Reading | None:
        return self.get_latest_reading("hardware", node_id)

    def list_legacy_readings(self, node_id: str, limit: int) -> Sequence[Reading]:
        return self.list_readings("hardware", node_id, limit)

    def record_legacy_heartbeat(self, node_id: str, values: Mapping[str, Any]) -> Reading:
        try:
            with self.transaction():
                previous = self.get_legacy_latest_reading(node_id)
                fields = {
                    name: getattr(previous, name) for name in Reading.__dataclass_fields__
                } if previous else {}
                now = values.get("received_at") or datetime.now().astimezone()
                fields.update(
                    id=None, device_id=node_id, nodeId=node_id, source="hardware",
                    status="Online", received_at=now, heartbeat_at=now,
                    temperature=None, humidity=None,
                    quota_status=previous.quota_status if previous else "unknown",
                    quota_check_status=previous.quota_check_status if previous else "unknown",
                )
                for name in ("provider", "signal"):
                    if name in values:
                        fields[name] = values[name]
                if "provider" in values:
                    fields["operator"] = values["provider"]
                if "signal" in values:
                    fields["signal"] = values["signal"]
                if values.get("quotaCheck"):
                    fields["quota_status"] = values["quotaCheck"]
                    fields["quota_check_status"] = values["quotaCheck"]
                    if values["quotaCheck"] == "failed":
                        fields["quota"] = None if previous is None else previous.quota
                        fields["expired_date"] = None if previous is None else previous.expired_date
                        fields["quota_checked_at"] = None if previous is None else previous.quota_checked_at
                        fields["legacy_preserve_failed_quota"] = True
                if values.get("quotaCheck") == "success":
                    fields.update(
                        quota=values["quota"], expired_date=values["expiredDate"],
                        quota_checked_at=now,
                    )
                return self._insert_reading(Reading.from_mapping({**fields, "legacy_preserve_failed_quota": True}))
        except DatabaseFailure:
            raise
        except sqlite3.Error as error:
            raise self._translate(error) from None
