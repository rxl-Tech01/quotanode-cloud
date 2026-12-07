import unittest
from datetime import datetime, timedelta, timezone

from database_boundary import DatabaseErrorKind, DatabaseFailure, Reading
from in_memory_repository import InMemoryReadingRepository


class InMemoryRepositoryContractTests(unittest.TestCase):
    def setUp(self):
        self.repo = InMemoryReadingRepository()
        self.now = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)

    def reading(self, **changes):
        values = {
            "device_id": "NODE-001", "nodeId": "NODE-001", "source": "hardware",
            "quota": None, "quota_status": "unknown", "received_at": self.now,
            "heartbeat_at": self.now, "status": "Online",
        }
        values.update(changes)
        return Reading.from_mapping(values)

    def test_insert_and_read(self):
        inserted = self.repo.insert_reading(self.reading())
        self.assertEqual(inserted.id, 1)
        self.assertEqual(self.repo.get_latest_reading("hardware"), inserted)

    def test_record_reading_preserves_previous_quota_atomically(self):
        previous = self.repo.record_reading(self.reading(
            quota=12.5, quota_status="success", expired_date="date",
            quota_checked_at=self.now,
        ))
        current = self.repo.record_reading(self.reading(quota_status="unknown", quota=None))
        self.assertEqual(current.id, previous.id + 1)
        self.assertEqual(current.quota, 12.5)
        self.assertEqual(current.expired_date, "date")
        self.assertEqual(current.quota_checked_at, self.now)

    def test_latest_history_and_simulation_filters_order_by_id_desc(self):
        first = self.repo.insert_reading(self.reading())
        second = self.repo.insert_reading(self.reading(source="simulation"))
        third = self.repo.insert_reading(self.reading())
        self.assertEqual(self.repo.get_latest_reading("all"), third)
        self.assertEqual(self.repo.list_readings("all", None, 10), [third, second, first])
        self.assertEqual(self.repo.list_readings("hardware", "NODE-001", 1), [third])
        self.assertEqual(self.repo.get_latest_hardware_reading(), third)
        self.assertEqual(self.repo.get_simulation_summary(), (1, self.now))

    def test_exception_rolls_back_rows_and_identity_counter(self):
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.repo.transaction():
                self.repo.insert_reading(self.reading())
                raise RuntimeError("abort")
        self.assertIsNone(self.repo.get_latest_reading("all"))
        self.assertEqual(self.repo.insert_reading(self.reading()).id, 1)

    def test_normal_exit_commits(self):
        with self.repo.transaction():
            self.repo.insert_reading(self.reading())
        self.assertEqual(len(self.repo.list_readings("all", None, 10)), 1)

    def test_failed_quota_is_none_not_zero(self):
        failed = self.repo.insert_reading(self.reading(quota=0, quota_status="failed"))
        self.assertIsNone(failed.quota)

    def test_legacy_reading_aliases_and_utc_timestamp(self):
        offset_time = datetime(2026, 12, 6, 15, tzinfo=timezone(timedelta(hours=3)))
        legacy = self.repo.record_legacy_heartbeat("NODE-LEGACY", {
            "provider": "carrier", "received_at": offset_time, "heartbeat_at": offset_time,
        })
        self.assertEqual(legacy.device_id, "NODE-LEGACY")
        self.assertEqual(legacy.nodeId, "NODE-LEGACY")
        self.assertEqual(legacy.received_at, self.now)
        self.assertEqual(legacy.provider, "carrier")
        self.assertEqual(self.repo.get_legacy_latest_reading("NODE-LEGACY"), legacy)
        self.assertEqual(self.repo.list_legacy_readings("NODE-LEGACY", 10), [legacy])

    def test_error_categories_have_safe_messages(self):
        for kind in DatabaseErrorKind:
            error = DatabaseFailure(kind)
            self.assertEqual(error.kind, kind)
            self.assertNotIn("password", str(error).lower())
            self.assertNotIn("postgresql://", str(error).lower())


if __name__ == "__main__":
    unittest.main()
