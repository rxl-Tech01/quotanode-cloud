"""Test-only in-memory ReadingRepository; provides no database connectivity."""

from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import datetime
from threading import RLock
from typing import Any, Mapping, Sequence

from database_boundary import (
    HardwareStatusSnapshot,
    Reading,
    ReadingRepository,
    RepositoryAvailability,
)


class _Transaction(AbstractContextManager["_Transaction"]):
    def __init__(self, repository: "InMemoryReadingRepository") -> None:
        self._repository = repository
        self._snapshot: tuple[list[Reading], int] | None = None
        self._entered = False

    def __enter__(self) -> "_Transaction":
        if self._entered:
            raise RuntimeError("Transaction already entered.")
        self._repository._lock.acquire()
        self._entered = True
        self._snapshot = (self._repository._readings.copy(), self._repository._next_id)
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        try:
            if exc_type is not None:
                assert self._snapshot is not None
                self._repository._readings, self._repository._next_id = self._snapshot
        finally:
            self._repository._lock.release()
            self._entered = False
        return False


class InMemoryReadingRepository(ReadingRepository):
    """Deterministic contract-test fake. Not evidence of SQL or PostgreSQL behavior."""

    def __init__(self) -> None:
        self._readings: list[Reading] = []
        self._next_id = 1
        self._lock = RLock()

    def transaction(self) -> _Transaction:
        return _Transaction(self)

    @staticmethod
    def _normalize(reading: Reading) -> Reading:
        return Reading.from_mapping({
            name: getattr(reading, name) for name in Reading.__dataclass_fields__
        })

    def _insert(self, reading: Reading, *, preserve_failed_quota: bool = False) -> Reading:
        with self._lock:
            normalized = self._normalize(reading)
            if normalized.quota_status == "failed" and normalized.quota is not None and not (preserve_failed_quota or normalized.legacy_preserve_failed_quota):
                normalized = Reading(**{**normalized.__dict__, "quota": None})
            inserted = Reading.from_mapping({
                **{name: getattr(normalized, name) for name in Reading.__dataclass_fields__},
                "id": self._next_id,
            })
            self._readings.append(inserted)
            self._next_id += 1
            return inserted

    def insert_reading(self, reading: Reading) -> Reading:
        return self._insert(reading)

    def record_reading(self, reading: Reading) -> Reading:
        with self.transaction():
            previous = self.get_latest_reading(reading.source, reading.device_id or reading.nodeId)
            new = self._normalize(reading)
            if new.quota_status == "failed":
                new = Reading(**{
                    **new.__dict__,
                    "quota": None,
                    "expired_date": new.expired_date or (previous.expired_date if previous else None),
                    "quota_checked_at": previous.quota_checked_at if previous else new.quota_checked_at,
                })
            elif new.quota_status != "success" and previous:
                new = Reading(**{
                    **new.__dict__,
                    "quota": previous.quota if new.quota is None else new.quota,
                    "expired_date": previous.expired_date if new.expired_date is None else new.expired_date,
                    "quota_checked_at": previous.quota_checked_at,
                })
            return self.insert_reading(new)

    def get_latest_reading(self, source: str, device_id: str | None = None) -> Reading | None:
        with self._lock:
            rows = [r for r in self._readings if (source == "all" or r.source == source)
                    and (device_id is None or device_id in (r.device_id, r.nodeId))]
            return max(rows, key=lambda r: r.id or 0, default=None)

    def list_readings(self, source: str, device_id: str | None, limit: int) -> Sequence[Reading]:
        with self._lock:
            rows = [r for r in self._readings if (source == "all" or r.source == source)
                    and (device_id is None or device_id in (r.device_id, r.nodeId))]
            return sorted(rows, key=lambda r: r.id or 0, reverse=True)[:limit]

    def get_latest_hardware_reading(self) -> Reading | None:
        return self.get_latest_reading("hardware")

    def get_hardware_status_snapshot(self) -> HardwareStatusSnapshot:
        return HardwareStatusSnapshot(
            RepositoryAvailability.AVAILABLE,
            self.get_latest_hardware_reading(),
        )

    def get_simulation_summary(self) -> tuple[int, datetime | None]:
        with self._lock:
            rows = [r for r in self._readings if r.source == "simulation"]
            latest = max(rows, key=lambda r: r.id or 0, default=None)
            return len(rows), latest.received_at if latest else None

    def get_legacy_latest_reading(self, node_id: str) -> Reading | None:
        return self.get_latest_reading("hardware", node_id)

    def list_legacy_readings(self, node_id: str, limit: int) -> Sequence[Reading]:
        return self.list_readings("hardware", node_id, limit)

    def record_legacy_heartbeat(self, node_id: str, values: Mapping[str, Any]) -> Reading:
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
            if values.get("quotaCheck") == "success":
                fields["quota_status"] = "success"
                fields["quota_check_status"] = "success"
                fields.update(quota=values["quota"], expired_date=values["expiredDate"], quota_checked_at=now)
            elif values.get("quotaCheck") == "failed":
                fields["quota_status"] = "failed"
                fields["quota_check_status"] = "failed"
                fields["quota"] = previous.quota if previous else None
                fields["expired_date"] = previous.expired_date if previous else None
                fields["quota_checked_at"] = previous.quota_checked_at if previous else None
                fields["legacy_preserve_failed_quota"] = True
            reading = Reading.from_mapping(fields)
            if values.get("quotaCheck") == "failed":
                reading = Reading(**{**reading.__dict__, "legacy_preserve_failed_quota": True})
                return self._insert(reading)
            return self.insert_reading(reading)

