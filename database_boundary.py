"""Offline database boundary contracts; no driver, connection, or backend selection."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, Protocol, Sequence


def as_utc(value: datetime | str | None) -> datetime | None:
    """Normalize database timestamps to aware UTC datetimes."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        raise ValueError("Invalid timestamp.")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Naive timestamp rejected.")
    return value.astimezone(timezone.utc)


def api_timestamp(value: datetime | str | None) -> str | None:
    """Keep API timestamp format as ISO UTC ending in Z."""
    normalized = as_utc(value)
    return normalized.isoformat().replace("+00:00", "Z") if normalized else None


@dataclass(frozen=True)
class Reading:
    id: int | None = None
    device_id: str | None = None
    nodeId: str | None = None
    source: str = "hardware"
    operator: str | None = None
    provider: str | None = None
    signal: float | None = None
    temperature: float | None = None
    humidity: float | None = None
    quota: float | None = None
    quota_status: str = "unknown"
    quota_check_status: str = "unknown"
    expired_date: str | None = None
    received_at: datetime | None = None
    heartbeat_at: datetime | None = None
    quota_checked_at: datetime | None = None
    status: str = "Offline"
    legacy_preserve_failed_quota: bool = False

    @classmethod
    def from_mapping(cls, row: Mapping[str, Any]) -> "Reading":
        values = dict(row)
        if "expiredDate" in values and "expired_date" not in values:
            values["expired_date"] = values.pop("expiredDate")
        for name in ("received_at", "heartbeat_at", "quota_checked_at"):
            if name in values:
                values[name] = as_utc(values[name])
        return cls(**{name: values[name] for name in cls.__dataclass_fields__ if name in values})


class RepositoryAvailability(str, Enum):
    AVAILABLE = "available"
    TABLE_MISSING = "table_missing"


@dataclass(frozen=True)
class HardwareStatusSnapshot:
    availability: RepositoryAvailability
    latest_reading: Reading | None

    def __post_init__(self) -> None:
        if self.availability is RepositoryAvailability.TABLE_MISSING and self.latest_reading is not None:
            raise ValueError("Missing table cannot have a latest reading.")


class DatabaseErrorKind(str, Enum):
    VALIDATION = "validation"
    CONNECTION = "connection"
    QUERY = "query"
    CONSTRAINT = "constraint"
    TRANSACTION = "transaction"
    SCHEMA = "schema"
    AMBIGUOUS_COMMIT = "ambiguous_commit"


class DatabaseFailure(RuntimeError):
    """Safe internal category; never wrap raw driver text or parameters."""

    def __init__(self, kind: DatabaseErrorKind):
        self.kind = kind
        super().__init__(f"Database operation failed ({kind.value}).")


class DatabaseTransaction(Protocol):
    """Commit on clean exit; rollback on exception; never retry ambiguous commit."""

    def __enter__(self) -> "DatabaseTransaction": ...
    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool | None: ...


class ReadingRepository(Protocol):
    """Repository contract only. Implementations own binding and atomic writes.

    list_readings and list_legacy_readings return rows ordered by id descending.
    record_reading owns read-previous quota preservation plus insert in one transaction.
    """

    def transaction(self) -> AbstractContextManager[DatabaseTransaction]: ...
    def insert_reading(self, reading: Reading) -> Reading: ...
    def record_reading(self, reading: Reading) -> Reading: ...
    def get_latest_reading(self, source: str, device_id: str | None = None) -> Reading | None: ...
    def list_readings(self, source: str, device_id: str | None, limit: int) -> Sequence[Reading]: ...
    def get_latest_hardware_reading(self) -> Reading | None: ...
    def get_hardware_status_snapshot(self) -> HardwareStatusSnapshot: ...
    def get_simulation_summary(self) -> tuple[int, datetime | None]: ...
    def get_legacy_latest_reading(self, node_id: str) -> Reading | None: ...
    def list_legacy_readings(self, node_id: str, limit: int) -> Sequence[Reading]: ...
    def record_legacy_heartbeat(self, node_id: str, values: Mapping[str, Any]) -> Reading: ...


class PostgreSQLRuntimePolicy:
    """Marker policy: PostgreSQL-only backend; deliberately has no SQLite fallback."""
    endpoint_kind = "pooled"
    fallback_backend = None
