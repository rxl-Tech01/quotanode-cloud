import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from database_boundary import DatabaseErrorKind, DatabaseFailure, Reading
from in_memory_repository import InMemoryReadingRepository
from sqlite_repository import SQLiteReadingRepository


SCHEMA = '''
CREATE TABLE readings (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 "nodeId" TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'Offline' CHECK (status IN ('Online','Offline')),
 provider TEXT, quota REAL CHECK (quota IS NULL OR quota >= 0), signal REAL,
 "expiredDate" TEXT, received_at TEXT NOT NULL, heartbeat_at TEXT,
 quota_checked_at TEXT, quota_check_status TEXT NOT NULL DEFAULT 'unknown'
 CHECK (quota_check_status IN ('unknown','success','failed')),
 device_id TEXT, operator TEXT, temperature REAL, humidity REAL,
 quota_status TEXT NOT NULL DEFAULT 'unknown' CHECK (quota_status IN ('unknown','success','failed')),
 source TEXT NOT NULL DEFAULT 'hardware' CHECK (source IN ('hardware','simulation'))
);
'''


class SQLiteRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        self.connection.executescript(SCHEMA)
        self.repo = SQLiteReadingRepository(self.connection)
        self.now = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)

    def reading(self, **changes):
        values = {
            "device_id": "NODE-001", "nodeId": "NODE-001", "source": "hardware",
            "received_at": self.now, "heartbeat_at": self.now, "status": "Online",
            "quota_status": "unknown",
        }
        values.update(changes)
        return Reading.from_mapping(values)

    def test_protocol_and_insert_read(self):
        inserted = self.repo.insert_reading(self.reading())
        self.assertEqual(inserted.id, 1)
        self.assertEqual(self.repo.get_latest_reading("hardware"), inserted)

    def test_all_repository_operations(self):
        self.repo.insert_reading(self.reading())
        self.repo.insert_reading(self.reading(source="simulation"))
        self.assertIsNotNone(self.repo.get_latest_hardware_reading())
        self.assertEqual(len(self.repo.list_readings("all", None, 10)), 2)
        self.assertEqual(self.repo.get_simulation_summary(), (1, self.now))
        self.assertIsNotNone(self.repo.get_legacy_latest_reading("NODE-001"))
        self.assertEqual(len(self.repo.list_legacy_readings("NODE-001", 10)), 1)
        self.assertIsNotNone(self.repo.record_legacy_heartbeat("NODE-001", {"received_at": self.now}))

    def test_record_reading_preserves_previous_quota_and_failed_null(self):
        previous = self.repo.record_reading(self.reading(
            quota=8.5, quota_status="success", expired_date="expiry", quota_checked_at=self.now,
        ))
        failed = self.repo.record_reading(self.reading(
            quota=0, quota_status="failed", expired_date=None, quota_checked_at=None,
        ))
        self.assertEqual(failed.id, previous.id + 1)
        self.assertIsNone(failed.quota)
        row = self.connection.execute("SELECT quota FROM readings WHERE id = ?", (failed.id,)).fetchone()
        self.assertIsNone(row[0])
        self.assertEqual(failed.expired_date, "expiry")
        self.assertEqual(failed.quota_checked_at, self.now)

    def test_non_success_status_preserves_previous_quota(self):
        self.repo.record_reading(self.reading(quota=3, quota_status="success", quota_checked_at=self.now))
        latest = self.repo.record_reading(self.reading(quota=None, quota_status="unknown"))
        self.assertEqual(latest.quota, 3)
        self.assertEqual(latest.quota_checked_at, self.now)

    def test_latest_and_history_order_descending_id(self):
        one = self.repo.insert_reading(self.reading())
        two = self.repo.insert_reading(self.reading())
        three = self.repo.insert_reading(self.reading())
        self.assertEqual(self.repo.get_latest_reading("hardware"), three)
        self.assertEqual(self.repo.list_readings("hardware", None, 10), [three, two, one])

    def test_aliases_and_timestamp_utc_mapping(self):
        offset = datetime(2026, 12, 6, 15, tzinfo=timezone(timedelta(hours=3)))
        inserted = self.repo.insert_reading(self.reading(
            device_id=None, nodeId="LEGACY", operator="carrier", provider=None,
            expired_date="date", received_at=offset,
        ))
        self.assertEqual(inserted.device_id, "LEGACY")
        self.assertEqual(inserted.operator, "carrier")
        self.assertEqual(inserted.provider, "carrier")
        self.assertEqual(inserted.expired_date, "date")
        self.assertEqual(inserted.received_at, self.now)

    def test_transaction_commit_and_rollback(self):
        with self.repo.transaction():
            self.repo.insert_reading(self.reading())
        self.assertEqual(len(self.repo.list_readings("all", None, 10)), 1)
        with self.assertRaisesRegex(RuntimeError, "rollback marker"):
            with self.repo.transaction():
                self.repo.insert_reading(self.reading())
                raise RuntimeError("rollback marker")
        self.assertEqual(len(self.repo.list_readings("all", None, 10)), 1)

    def test_record_legacy_heartbeat_rolls_back_insert_failure_and_keeps_connection(self):
        previous = self.repo.record_legacy_heartbeat("NODE-001", {
            "received_at": self.now, "provider": "carrier", "quotaCheck": "success",
            "quota": 5, "expiredDate": "expiry",
        })
        self.connection.execute("""CREATE TRIGGER reject_legacy_insert BEFORE INSERT ON readings
                                 WHEN NEW.status = 'Online'
                                 BEGIN SELECT RAISE(ABORT, 'fault injection'); END""")
        with self.assertRaises(DatabaseFailure):
            self.repo.record_legacy_heartbeat("NODE-001", {
                "received_at": self.now + timedelta(seconds=1), "quotaCheck": "failed",
            })
        self.assertEqual(self.repo.get_legacy_latest_reading("NODE-001"), previous)
        self.assertEqual(len(self.repo.list_legacy_readings("NODE-001", 10)), 1)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM readings").fetchone()[0], 1)
        self.connection.execute("DROP TRIGGER reject_legacy_insert")
        self.assertEqual(self.repo.record_legacy_heartbeat("NODE-001", {
            "received_at": self.now + timedelta(seconds=2),
        }).id, previous.id + 1)

    def test_record_legacy_heartbeat_uses_savepoint_inside_caller_transaction(self):
        with self.repo.transaction():
            previous = self.repo.record_legacy_heartbeat("NODE-001", {
                "received_at": self.now, "quotaCheck": "success", "quota": 5, "expiredDate": "expiry",
            })
            with self.assertRaises(RuntimeError):
                with self.repo.transaction():
                    self.repo.record_legacy_heartbeat("NODE-001", {
                        "received_at": self.now + timedelta(seconds=1), "quotaCheck": "failed",
                    })
                    raise RuntimeError("caller rollback")
            self.assertEqual(self.repo.get_legacy_latest_reading("NODE-001"), previous)
        self.assertEqual(len(self.repo.list_legacy_readings("NODE-001", 10)), 1)

    def test_errors_are_categorized_without_raw_sqlite_details(self):
        broken = SQLiteReadingRepository(self.connection)
        self.connection.close()
        with self.assertRaises(DatabaseFailure) as raised:
            broken.get_latest_reading("hardware")
        self.assertEqual(raised.exception.kind, DatabaseErrorKind.CONNECTION)
        self.assertNotIn("closed", str(raised.exception).lower())

    def test_behavior_matches_in_memory_for_basic_contract(self):
        memory = InMemoryReadingRepository()
        cases = [self.reading(quota=4.5, quota_status="success", quota_checked_at=self.now),
                 self.reading(quota=None, quota_status="unknown")]
        sqlite_rows = [self.repo.record_reading(item) for item in cases]
        memory_rows = [memory.record_reading(item) for item in cases]
        self.assertEqual([r.id for r in sqlite_rows], [r.id for r in memory_rows])
        self.assertEqual([r.quota for r in sqlite_rows], [r.quota for r in memory_rows])
        self.assertEqual([r.quota_checked_at for r in sqlite_rows], [r.quota_checked_at for r in memory_rows])


if __name__ == "__main__":
    unittest.main()
