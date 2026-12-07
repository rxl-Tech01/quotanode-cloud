import sqlite3
import unittest
from datetime import datetime, timezone

from database_boundary import DatabaseErrorKind, DatabaseFailure, Reading
from in_memory_repository import InMemoryReadingRepository
from sqlite_repository import SQLiteReadingRepository
from tests.test_sqlite_repository import SCHEMA


class SQLiteRepositoryHardeningTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.repo = SQLiteReadingRepository(self.db)
        self.now = datetime(2026, 12, 6, tzinfo=timezone.utc)

    def reading(self, **kwargs):
        fields = dict(device_id="N1", nodeId="N1", source="hardware", received_at=self.now,
                      heartbeat_at=self.now, status="Online")
        fields.update(kwargs)
        return Reading.from_mapping(fields)

    def test_operations_commit_without_caller_transaction(self):
        self.repo.insert_reading(self.reading())
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(len(self.repo.list_readings("all", None, 10)), 1)

    def test_caller_transaction_survives_repository_operation_and_can_continue(self):
        self.db.execute("BEGIN")
        self.repo.insert_reading(self.reading())
        self.db.execute("INSERT INTO readings (nodeId, received_at, device_id) VALUES (?, ?, ?)",
                        ("caller", "2026-12-06T00:00:00Z", "caller"))
        self.assertTrue(self.db.in_transaction)
        self.db.commit()
        self.assertEqual(len(self.repo.list_readings("all", None, 10)), 2)

    def test_repository_failure_rolls_back_only_its_savepoint(self):
        self.db.execute("BEGIN")
        self.repo.insert_reading(self.reading())
        with self.assertRaises(DatabaseFailure):
            with self.repo.transaction():
                self.repo.insert_reading(self.reading())
                raise DatabaseFailure(DatabaseErrorKind.QUERY)
        self.assertTrue(self.db.in_transaction)
        self.db.execute("INSERT INTO readings (nodeId, received_at, device_id) VALUES (?, ?, ?)",
                        ("caller", "2026-12-06T00:00:00Z", "caller"))
        self.db.commit()
        rows = self.repo.list_readings("all", None, 10)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row.device_id for row in rows}, {"N1", "caller"})

    def test_multiple_repository_operations_nested_under_caller_transaction(self):
        with self.db:
            first = self.repo.record_reading(self.reading(quota=5, quota_status="success", quota_checked_at=self.now))
            second = self.repo.record_reading(self.reading(quota=None, quota_status="unknown"))
        self.assertEqual(second.quota, 5)
        self.assertGreater(second.id, first.id)
        self.assertFalse(self.db.in_transaction)

    def test_nested_savepoints_have_distinct_names_and_scoped_rollback(self):
        self.db.execute("BEGIN")
        outer = self.repo.transaction()
        with outer:
            self.repo.insert_reading(self.reading())
            try:
                with self.repo.transaction():
                    self.repo.insert_reading(self.reading())
                    raise ValueError("nested abort")
            except ValueError:
                pass
            self.repo.insert_reading(self.reading())
        self.assertTrue(self.db.in_transaction)
        self.db.commit()
        self.assertEqual(len(self.repo.list_readings("all", None, 10)), 2)

    def test_constraint_and_connection_categories_and_safe_messages(self):
        with self.assertRaises(DatabaseFailure) as constraint:
            self.repo.insert_reading(self.reading(nodeId=None, device_id=None))
        self.assertEqual(constraint.exception.kind, DatabaseErrorKind.CONSTRAINT)
        self.db.close()
        with self.assertRaises(DatabaseFailure) as connection:
            self.repo.get_latest_reading("hardware")
        self.assertEqual(connection.exception.kind, DatabaseErrorKind.CONNECTION)
        self.assertNotIn("closed", str(connection.exception).lower())

    def test_legacy_heartbeat_matches_app_update_semantics(self):
        old = self.repo.insert_reading(self.reading(
            provider="old-provider", operator="old-provider", signal=-70, quota=9,
            quota_status="success", quota_check_status="success", expired_date="old-expiry",
            quota_checked_at=self.now, status="Offline",
        ))
        current = self.repo.record_legacy_heartbeat("N1", {
            "received_at": self.now, "provider": "new-provider", "signal": -55,
        })
        self.assertEqual(current.id, old.id + 1)
        self.assertEqual(current.status, "Online")
        self.assertEqual(current.heartbeat_at, self.now)
        self.assertEqual(current.provider, "new-provider")
        self.assertEqual(current.operator, "new-provider")
        self.assertEqual(current.signal, -55)
        self.assertEqual(current.quota, 9)
        self.assertEqual(current.expired_date, "old-expiry")
        self.assertEqual(current.quota_checked_at, self.now)
        self.assertIsNone(current.temperature)
        self.assertIsNone(current.humidity)

    def test_legacy_quota_success_updates_quota_expiry_and_checked_time(self):
        current_time = datetime(2026, 12, 7, tzinfo=timezone.utc)
        current = self.repo.record_legacy_heartbeat("N1", {
            "received_at": current_time, "quotaCheck": "success", "quota": 2.5,
            "expiredDate": "new-expiry", "provider": "carrier", "signal": -45,
        })
        self.assertEqual(current.quota, 2.5)
        self.assertEqual(current.quota_status, "success")
        self.assertEqual(current.quota_check_status, "success")
        self.assertEqual(current.expired_date, "new-expiry")
        self.assertEqual(current.quota_checked_at, current_time)
        self.assertEqual(current.heartbeat_at, current_time)

    def test_legacy_quota_failed_matches_old_app_field_retention(self):
        self.repo.insert_reading(self.reading(
            provider="carrier", operator="carrier", signal=-50, quota=7,
            quota_status="success", quota_check_status="success", expired_date="expiry",
            quota_checked_at=self.now,
        ))
        current = self.repo.record_legacy_heartbeat("N1", {
            "received_at": self.now, "quotaCheck": "failed",
        })
        self.assertEqual(current.quota, 7)
        self.assertEqual(current.expired_date, "expiry")
        self.assertEqual(current.quota_checked_at, self.now)
        self.assertEqual(current.quota_status, "failed")
        self.assertEqual(current.quota_check_status, "failed")

    def test_same_cases_yield_same_readings_in_memory_and_sqlite(self):
        memory = InMemoryReadingRepository()
        cases = [
            ("heartbeat", {"received_at": self.now, "provider": "carrier", "signal": -60}),
            ("success", {"received_at": self.now, "quotaCheck": "success", "quota": 4.25,
                          "expiredDate": "expiry", "provider": "carrier"}),
            ("failed", {"received_at": self.now, "quotaCheck": "failed"}),
        ]
        sqlite_result, memory_result = [], []
        for _, values in cases:
            sqlite_result.append(self.repo.record_legacy_heartbeat("N1", values))
            memory_result.append(memory.record_legacy_heartbeat("N1", values))
        for left, right in zip(sqlite_result, memory_result):
            for field in ("id", "device_id", "nodeId", "status", "provider", "operator", "signal",
                          "quota", "quota_status", "quota_check_status", "expired_date",
                          "received_at", "heartbeat_at", "quota_checked_at"):
                self.assertEqual(getattr(left, field), getattr(right, field), field)


if __name__ == "__main__":
    unittest.main()
