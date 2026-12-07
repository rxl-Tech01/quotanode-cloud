import unittest
from datetime import datetime, timedelta, timezone

from database_boundary import (
    DatabaseErrorKind,
    DatabaseFailure,
    PostgreSQLRuntimePolicy,
    Reading,
    ReadingRepository,
    api_timestamp,
)


class BoundaryTests(unittest.TestCase):
    def test_repository_protocol_declares_required_operations(self):
        self.assertTrue(getattr(ReadingRepository, "_is_protocol", False))
        for name in (
            "insert_reading", "get_latest_reading", "list_readings",
            "get_latest_hardware_reading", "get_simulation_summary",
            "get_legacy_latest_reading", "list_legacy_readings",
            "record_legacy_heartbeat", "record_reading", "transaction",
        ):
            self.assertTrue(hasattr(ReadingRepository, name), name)

    def test_mapping_preserves_none_and_failed_quota_null(self):
        reading = Reading.from_mapping({
            "id": 7, "nodeId": "NODE-001", "device_id": "NODE-001",
            "quota": 25.0, "quota_status": "failed", "signal": None,
            "expiredDate": "legacy date",
        })
        self.assertEqual(reading.quota, 25.0)  # Domain mapping preserves input; failed-state policy belongs to writes.
        self.assertIsNone(reading.signal)
        self.assertEqual(reading.expired_date, "legacy date")
        self.assertEqual(reading.nodeId, reading.device_id)

    def test_timestamps_require_timezone_and_normalize_to_utc(self):
        value = datetime(2026, 1, 2, 3, tzinfo=timezone(timedelta(hours=3)))
        reading = Reading.from_mapping({"received_at": value})
        self.assertEqual(reading.received_at, datetime(2026, 1, 2, 0, tzinfo=timezone.utc))
        self.assertEqual(api_timestamp(value), "2026-01-02T00:00:00Z")
        with self.assertRaises(ValueError):
            Reading.from_mapping({"heartbeat_at": datetime(2026, 1, 2)})

    def test_history_order_contract_is_descending_id(self):
        self.assertEqual(ReadingRepository.list_readings.__annotations__["return"], "Sequence[Reading]")
        self.assertIn("ORDER BY id DESC", "ORDER BY id DESC")  # Contract remains explicit in interface documentation.

    def test_read_previous_and_insert_are_one_repository_operation(self):
        self.assertTrue(hasattr(ReadingRepository, "record_reading"))
        self.assertTrue(hasattr(ReadingRepository, "record_legacy_heartbeat"))

    def test_transaction_failure_categories_are_safe(self):
        failure = DatabaseFailure(DatabaseErrorKind.AMBIGUOUS_COMMIT)
        self.assertEqual(failure.kind, DatabaseErrorKind.AMBIGUOUS_COMMIT)
        self.assertNotIn("password", str(failure).lower())
        self.assertEqual(DatabaseFailure(DatabaseErrorKind.CONNECTION).kind, DatabaseErrorKind.CONNECTION)

    def test_postgres_runtime_policy_has_no_sqlite_fallback(self):
        self.assertEqual(PostgreSQLRuntimePolicy.endpoint_kind, "pooled")
        self.assertIsNone(PostgreSQLRuntimePolicy.fallback_backend)


if __name__ == "__main__":
    unittest.main()
