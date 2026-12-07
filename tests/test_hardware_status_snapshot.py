import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from database_boundary import DatabaseErrorKind, DatabaseFailure, HardwareStatusSnapshot, Reading, RepositoryAvailability
from hardware_status import HardwareStatus, observe_hardware_status
from in_memory_repository import InMemoryReadingRepository
from sqlite_repository import SQLiteReadingRepository
from tests.test_sqlite_repository import SCHEMA


class SnapshotRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.repo = SQLiteReadingRepository(self.db)
        self.now = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)

    def reading(self, **changes):
        values = dict(device_id="N1", nodeId="N1", source="hardware", received_at=self.now,
                      heartbeat_at=self.now, status="Offline")
        values.update(changes)
        return Reading.from_mapping(values)

    def test_snapshot_selects_highest_hardware_id_and_keeps_stored_status(self):
        self.repo.insert_reading(self.reading(status="Online"))
        self.repo.insert_reading(self.reading(source="simulation", status="Offline"))
        latest = self.repo.insert_reading(self.reading(status="Offline"))
        snapshot = self.repo.get_hardware_status_snapshot()
        self.assertEqual(snapshot.availability, RepositoryAvailability.AVAILABLE)
        self.assertEqual(snapshot.latest_reading, latest)
        self.assertEqual(snapshot.latest_reading.status, "Offline")

    def test_empty_and_missing_table_are_distinct(self):
        self.assertEqual(self.repo.get_hardware_status_snapshot(), HardwareStatusSnapshot(RepositoryAvailability.AVAILABLE, None))
        missing_db = sqlite3.connect(":memory:")
        self.addCleanup(missing_db.close)
        self.assertEqual(SQLiteReadingRepository(missing_db).get_hardware_status_snapshot(),
                         HardwareStatusSnapshot(RepositoryAvailability.TABLE_MISSING, None))

    def test_schema_mismatch_is_schema_failure(self):
        self.db.execute("DROP TABLE readings")
        self.db.execute("CREATE TABLE readings (id INTEGER PRIMARY KEY, source TEXT)")
        with self.assertRaises(DatabaseFailure) as raised:
            self.repo.get_hardware_status_snapshot()
        self.assertEqual(raised.exception.kind, DatabaseErrorKind.SCHEMA)

    def test_closed_connection_is_connection_failure(self):
        self.db.close()
        with self.assertRaises(DatabaseFailure) as raised:
            self.repo.get_hardware_status_snapshot()
        self.assertEqual(raised.exception.kind, DatabaseErrorKind.CONNECTION)

    def test_query_error_is_not_reported_as_missing_table(self):
        self.repo.insert_reading(self.reading())
        self.db.set_authorizer(
            lambda action, table, column, database, trigger:
            sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and table == "readings" else sqlite3.SQLITE_OK
        )
        with self.assertRaises(DatabaseFailure) as raised:
            self.repo.get_hardware_status_snapshot()
        self.assertEqual(raised.exception.kind, DatabaseErrorKind.QUERY)

    def test_in_memory_snapshot_available_empty_and_latest(self):
        memory = InMemoryReadingRepository()
        self.assertEqual(memory.get_hardware_status_snapshot(), HardwareStatusSnapshot(RepositoryAvailability.AVAILABLE, None))
        first = memory.insert_reading(self.reading())
        latest = memory.insert_reading(self.reading())
        self.assertEqual(memory.get_hardware_status_snapshot().latest_reading, latest)
        self.assertGreater(latest.id, first.id)

    def test_matching_sqlite_and_memory_snapshot(self):
        memory = InMemoryReadingRepository()
        row = self.reading(heartbeat_at=None, status="Offline")
        self.repo.insert_reading(row)
        memory.insert_reading(row)
        self.assertEqual(self.repo.get_hardware_status_snapshot().latest_reading,
                         memory.get_hardware_status_snapshot().latest_reading)


class HardwareStatusObservationTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)

    def snapshot(self, availability=RepositoryAvailability.AVAILABLE, reading=None):
        return HardwareStatusSnapshot(availability, reading)

    def test_missing_empty_and_missing_timestamp(self):
        self.assertEqual(observe_hardware_status(self.snapshot(RepositoryAvailability.TABLE_MISSING), self.now, 180).status,
                         HardwareStatus.TABLE_MISSING)
        self.assertEqual(observe_hardware_status(self.snapshot(), self.now, 180).status, HardwareStatus.NO_DATA)
        self.assertEqual(observe_hardware_status(self.snapshot(reading=Reading()), self.now, 180).status,
                         HardwareStatus.NO_DATA)

    def test_heartbeat_priority_and_inclusive_timeout_boundary(self):
        reading = Reading(heartbeat_at=self.now - timedelta(seconds=180),
                          received_at=self.now - timedelta(days=1), status="Offline")
        result = observe_hardware_status(self.snapshot(reading=reading), self.now, 180)
        self.assertEqual(result.status, HardwareStatus.ONLINE)
        self.assertEqual(result.seconds_since_last_seen, 180)
        self.assertEqual(reading.status, "Offline")
        self.assertEqual(observe_hardware_status(self.snapshot(reading=reading), self.now, 179).status,
                         HardwareStatus.OFFLINE)

    def test_fallback_and_non_utc_normalization(self):
        offset = timezone(timedelta(hours=3))
        reading = Reading(heartbeat_at=None, received_at=datetime(2026, 12, 6, 15, tzinfo=offset))
        result = observe_hardware_status(self.snapshot(reading=reading), self.now, 180)
        self.assertEqual(result.status, HardwareStatus.ONLINE)
        self.assertEqual(result.last_seen, self.now)
        self.assertIs(result.last_seen.tzinfo, timezone.utc)

    def test_future_timestamp_matches_helper_offline_rule(self):
        result = observe_hardware_status(
            self.snapshot(reading=Reading(heartbeat_at=self.now + timedelta(seconds=1))), self.now, 180)
        self.assertEqual(result.status, HardwareStatus.OFFLINE)
        self.assertEqual(result.seconds_since_last_seen, 0)

    def test_invalid_timestamp_is_offline(self):
        for value in ("not-a-timestamp", datetime(2026, 12, 6, 12)):
            with self.subTest(value=value):
                result = observe_hardware_status(self.snapshot(reading=Reading(heartbeat_at=value)), self.now, 180)
                self.assertEqual(result.status, HardwareStatus.OFFLINE)

    def test_missing_table_snapshot_invariant(self):
        with self.assertRaises(ValueError):
            HardwareStatusSnapshot(RepositoryAvailability.TABLE_MISSING, Reading())


if __name__ == "__main__":
    unittest.main()
