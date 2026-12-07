"""Deterministic hardware heartbeat status observation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from database_boundary import HardwareStatusSnapshot, RepositoryAvailability, as_utc


class HardwareStatus(str, Enum):
    TABLE_MISSING = "table_missing"
    NO_DATA = "no_data"
    ONLINE = "online"
    OFFLINE = "offline"


@dataclass(frozen=True)
class HardwareStatusObservation:
    status: HardwareStatus
    last_seen: datetime | None
    seconds_since_last_seen: int | None


def observe_hardware_status(
    snapshot: HardwareStatusSnapshot,
    now: datetime,
    heartbeat_timeout: int | float,
) -> HardwareStatusObservation:
    """Apply app.py heartbeat timing rules without changing stored Reading.status."""
    current = as_utc(now)
    if current is None:
        raise ValueError("Invalid current time.")
    if heartbeat_timeout < 0:
        raise ValueError("Heartbeat timeout must not be negative.")
    if snapshot.availability is RepositoryAvailability.TABLE_MISSING:
        return HardwareStatusObservation(HardwareStatus.TABLE_MISSING, None, None)
    reading = snapshot.latest_reading
    if reading is None:
        return HardwareStatusObservation(HardwareStatus.NO_DATA, None, None)
    raw_last_seen = reading.heartbeat_at if reading.heartbeat_at is not None else reading.received_at
    if raw_last_seen is None:
        return HardwareStatusObservation(HardwareStatus.NO_DATA, None, None)
    try:
        last_seen = as_utc(raw_last_seen)
    except (TypeError, ValueError, OverflowError):
        return HardwareStatusObservation(HardwareStatus.OFFLINE, None, None)
    if last_seen is None:
        return HardwareStatusObservation(HardwareStatus.NO_DATA, None, None)
    age = (current - last_seen).total_seconds()
    # Match app.py: future timestamps are offline; timeout boundary is inclusive.
    status = HardwareStatus.ONLINE if 0 <= age <= heartbeat_timeout else HardwareStatus.OFFLINE
    return HardwareStatusObservation(status, last_seen, max(0, int(age)))
