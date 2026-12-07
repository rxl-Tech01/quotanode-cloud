import os
import sqlite3
import sys
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import ModuleType
from unittest.mock import Mock, patch

from app import create_app
from database_boundary import DatabaseErrorKind, DatabaseFailure, Reading, RepositoryAvailability
from postgresql_repository import PostgreSQLReadingRepository, connect_postgresql_repository
from tests.test_sqlite_repository import SCHEMA


class _DriverError(Exception):
    def __init__(self, sqlstate=None):
        self.sqlstate = sqlstate
        super().__init__("private driver details")


class _ConnectionDouble:
    """Exercise shared DML on SQLite while recording PostgreSQL-specific calls."""

    def __init__(self, db):
        self.db = db
        self.closed = False
        self.statements = []
        self.fail_next_insert = None
        self.fail_next_commit = None

    @contextmanager
    def transaction(self):
        nested = self.db.in_transaction
        self.db.execute("SAVEPOINT nested" if nested else "BEGIN")
        try:
            yield self
        except BaseException:
            if nested:
                self.db.execute("ROLLBACK TO SAVEPOINT nested")
                self.db.execute("RELEASE SAVEPOINT nested")
            else:
                self.db.rollback()
            raise
        else:
            if nested:
                self.db.execute("RELEASE SAVEPOINT nested")
            else:
                self.db.commit()
                if self.fail_next_commit:
                    error, self.fail_next_commit = self.fail_next_commit, None
                    raise error

    @contextmanager
    def cursor(self):
        with closing(self.db.cursor()) as cursor:
            yield _CursorDouble(self, cursor)

    def close(self):
        self.closed = True


class _CursorDouble:
    def __init__(self, connection, cursor):
        self.connection = connection
        self.cursor = cursor

    def execute(self, sql, params):
        connection = self.connection
        if connection.closed:
            raise _DriverError("08003")
        connection.statements.append((sql, params, connection.db.in_transaction))
        if sql.startswith("SELECT pg_advisory_xact_lock"):
            self.cursor.execute("SELECT NULL")
            return
        if sql.startswith("INSERT") and connection.fail_next_insert:
            error, connection.fail_next_insert = connection.fail_next_insert, None
            raise error
        params = tuple(value.isoformat() if isinstance(value, datetime) else value for value in params)
        try:
            self.cursor.execute(sql.replace("%s", "?"), params)
        except sqlite3.OperationalError as error:
            if "no such table" in str(error):
                raise _DriverError("42P01") from None
            raise

    def fetchone(self):
        row = self.cursor.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self):
        return [dict(row) for row in self.cursor.fetchall()]


@contextmanager
def _driver_double(**options):
    driver = ModuleType("psycopg")
    driver.Error = _DriverError
    driver.connect = Mock()
    conninfo = ModuleType("psycopg.conninfo")
    conninfo.conninfo_to_dict = Mock(return_value={"host": "fixture-pooler.invalid", **options})
    rows = ModuleType("psycopg.rows")
    rows.dict_row = Mock()
    with patch.dict(sys.modules, {"psycopg": driver, "psycopg.conninfo": conninfo, "psycopg.rows": rows}):
        yield driver, rows.dict_row


class PostgreSQLReadingRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.connection = _ConnectionDouble(self.db)
        self.repo = PostgreSQLReadingRepository(self.connection, _DriverError)
        self.now = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
        self.reading = Reading(nodeId="NODE-001", received_at=self.now, heartbeat_at=self.now)

    def test_modern_quota_uses_only_checked_history_and_preserves_zero(self):
        unchecked = self.repo.record_reading(replace(self.reading, quota=7, expired_date="unverified"))
        unknown = self.repo.record_reading(self.reading)
        self.assertEqual(unchecked.quota, 7)
        self.assertEqual((unknown.quota, unknown.expired_date, unknown.quota_checked_at), (None, None, None))

        success = replace(self.reading, quota=0, quota_status="success", quota_check_status="success",
                          quota_checked_at=self.now, expired_date="expiration")
        self.repo.record_reading(success)
        pending = self.repo.record_reading(self.reading)
        failed = self.repo.record_reading(replace(self.reading, quota=9, quota_status="failed"))
        self.assertEqual((pending.quota, pending.expired_date, pending.quota_checked_at), (0, "expiration", self.now))
        self.assertEqual((failed.quota, failed.expired_date, failed.quota_checked_at), (None, "expiration", self.now))
        self.assertIsNone(self.repo.get_latest_reading("hardware").quota)

        lock, lookup, insert = self.connection.statements[:3]
        self.assertIn("pg_advisory_xact_lock", lock[0])
        self.assertEqual(lock[1][1], "hardware:NODE-001")
        self.assertIn("ORDER BY id DESC", lookup[0])
        self.assertIn("RETURNING", insert[0])
        self.assertTrue(all(statement[2] for statement in (lock, lookup, insert)))

    def test_reading_filters_aliases_timestamp_and_simulation_summary(self):
        local = self.now.astimezone(timezone(timedelta(hours=7)))
        hardware = self.repo.insert_reading(replace(self.reading, provider="Operator", received_at=local))
        success = replace(self.reading, device_id="NODE-001", quota=5, quota_status="success",
                          quota_checked_at=self.now)
        self.repo.record_reading(success)
        simulation = self.repo.record_reading(replace(self.reading, source="simulation"))
        other = self.repo.record_reading(replace(self.reading, nodeId="NODE-002"))

        self.assertEqual((hardware.device_id, hardware.operator, hardware.received_at),
                         ("NODE-001", "Operator", self.now))
        self.assertIsNone(simulation.quota)
        self.assertIsNone(other.quota)
        self.assertEqual([row.id for row in self.repo.list_readings("all", "NODE-001", 2)],
                         [simulation.id, simulation.id - 1])
        snapshot = self.repo.get_hardware_status_snapshot()
        self.assertEqual(snapshot.availability, RepositoryAvailability.AVAILABLE)
        self.assertEqual(snapshot.latest_reading, other)
        self.assertEqual(self.repo.get_simulation_summary(), (1, self.now))

    def test_legacy_heartbeat_keeps_last_success_after_failure(self):
        self.repo.record_legacy_heartbeat("NODE-001", {
            "quotaCheck": "success", "quota": 0, "expiredDate": "expiration",
            "received_at": self.now, "provider": "Operator", "signal": -75,
        })
        failed = self.repo.record_legacy_heartbeat("NODE-001", {
            "quotaCheck": "failed", "received_at": self.now + timedelta(seconds=1),
        })
        self.assertEqual((failed.quota, failed.expired_date, failed.quota_checked_at), (0, "expiration", self.now))
        self.assertEqual((failed.quota_status, failed.quota_check_status), ("failed", "failed"))
        heartbeat = self.repo.record_legacy_heartbeat("NODE-001", {"provider": None})
        self.assertEqual((heartbeat.provider, heartbeat.operator, heartbeat.signal), (None, None, -75))
        self.assertEqual(heartbeat.quota, 0)
        self.assertEqual(self.repo.get_legacy_latest_reading("NODE-001"), heartbeat)
        self.assertEqual(self.repo.list_legacy_readings("NODE-001", 2), [heartbeat, failed])

    def test_insert_failure_rolls_back_nested_write_and_can_continue(self):
        with self.repo.transaction():
            initial = self.repo.record_reading(self.reading)
            self.connection.fail_next_insert = _DriverError("23514")
            with self.assertRaises(DatabaseFailure) as caught:
                self.repo.record_reading(self.reading)
            self.assertEqual(caught.exception.kind, DatabaseErrorKind.CONSTRAINT)
            self.assertNotIn("private driver details", str(caught.exception))
            self.assertEqual(self.repo.list_readings("all", None, 10), [initial])
            self.repo.record_reading(self.reading)
        self.assertEqual(len(self.repo.list_readings("all", None, 10)), 2)

    def test_ambiguous_commit_is_not_retried(self):
        self.connection.fail_next_commit = _DriverError("08006")
        with self.assertRaises(DatabaseFailure) as caught:
            self.repo.record_reading(self.reading)
        self.assertEqual(caught.exception.kind, DatabaseErrorKind.AMBIGUOUS_COMMIT)
        self.assertEqual(sum(sql.startswith("INSERT") for sql, _, _ in self.connection.statements), 1)

    def test_missing_readings_table_is_schema_error(self):
        self.db.execute("DROP TABLE readings")
        with self.assertRaises(DatabaseFailure) as caught:
            self.repo.get_hardware_status_snapshot()
        self.assertEqual(caught.exception.kind, DatabaseErrorKind.SCHEMA)


class PostgreSQLFlaskTests(unittest.TestCase):
    def test_opt_in_lazily_uses_postgresql_for_writes_and_reads(self):
        db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        now = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
        connections = []

        def connect(*args, **kwargs):
            connection = _ConnectionDouble(db)
            connections.append(connection)
            return connection

        with _driver_double(sslmode="verify-full") as (driver, dict_row), patch.dict(os.environ, {
            "QUOTANODE_DB_BACKEND": "postgresql", "DATABASE_URL": "offline-fixture", "NODE_API_TOKEN": "test-only",
        }), patch("app.utc_now", return_value=now), patch("app.sqlite3.connect") as sqlite_connect:
            driver.connect.side_effect = connect
            client = create_app({"TESTING": True, "NODE_ID": "NODE-001"}).test_client()
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.post("/api/data", json={"device_id": "NODE-001"}).status_code, 401)
            driver.connect.assert_not_called()

            headers = {"Authorization": "Bearer test-only"}
            success = client.post("/api/data", headers=headers, json={
                "nodeId": "NODE-001", "provider": "Operator", "quotaCheck": "success", "quota": 0,
                "expiredDate": "expiration",
            })
            self.assertEqual(success.status_code, 201)
            self.assertEqual(success.json["data"]["quota"], 0)
            driver.connect.assert_called_once_with(
                "offline-fixture", autocommit=True, row_factory=dict_row, connect_timeout=5,
                prepare_threshold=None, sslmode="verify-full", hostaddr="",
            )

            legacy = client.post("/api/node/update", headers=headers, json={"nodeId": "NODE-001", "quotaCheck": "failed"})
            self.assertEqual(legacy.status_code, 200)
            self.assertEqual(legacy.json["quota"], 0)
            self.assertEqual(client.get("/api/node/latest").json["quota"], 0)
            self.assertEqual(client.get("/api/node/history").json["readings"][0]["quota"], 0)

            failed = client.post("/api/data", headers=headers, json={"device_id": "NODE-001", "quota_status": "failed"})
            self.assertEqual(failed.status_code, 201)
            self.assertIsNone(failed.json["data"]["quota"])
            self.assertEqual(failed.json["data"]["quota_checked_at"], "2026-12-07T09:00:00Z")
            self.assertEqual(failed.json["data"]["expired_date"], "expiration")
            latest = client.get("/api/data/latest").json
            self.assertIsNone(latest["quota"])
            self.assertEqual(latest["device_status"], "online")
            history = client.get("/api/data/history?device_id=NODE-001").json["readings"]
            self.assertEqual(history[0]["id"], failed.json["data"]["id"])
            self.assertIsNone(history[0]["quota"])
            self.assertEqual(client.get("/api/status").json["device"]["status"], "online")
            sqlite_connect.assert_not_called()
        self.assertEqual(len(connections), 8)
        self.assertTrue(all(connection.closed for connection in connections))

    def test_unconfigured_postgresql_returns_503_without_sqlite_fallback(self):
        with patch.dict(os.environ, {"DATABASE_URL": "", "NODE_API_TOKEN": ""}), patch("app.sqlite3.connect") as sqlite_connect:
            client = create_app({"TESTING": True, "DATABASE_BACKEND": "postgresql"}).test_client()
            for method, path, payload in (
                ("GET", "/api/data/latest", None),
                ("GET", "/api/status", None),
                ("POST", "/api/data", {"device_id": "NODE-001"}),
            ):
                with self.subTest(method=method, path=path):
                    response = client.open(path, method=method, json=payload)
                    self.assertEqual(response.status_code, 503)
                    self.assertEqual(response.json, {"error": "Database tidak tersedia. Coba lagi nanti."})
            sqlite_connect.assert_not_called()

    def test_pooler_configuration_and_driver_failure_are_sanitized(self):
        for options in ({"host": "fixture.invalid"}, {"sslmode": "disable"}, {"hostaddr": "127.0.0.1"}):
            with self.subTest(options=options), _driver_double(**options) as (driver, _):
                with self.assertRaises(DatabaseFailure) as caught:
                    connect_postgresql_repository("offline-fixture")
                self.assertEqual(caught.exception.kind, DatabaseErrorKind.CONNECTION)
                driver.connect.assert_not_called()
        with _driver_double() as (driver, _), patch.dict(os.environ, {"DATABASE_URL": "offline-fixture"}):
            driver.connect.side_effect = _DriverError("08006")
            client = create_app({"TESTING": True, "DATABASE_BACKEND": "postgresql"}).test_client()
            with self.assertLogs(client.application.logger, level="ERROR") as logs:
                response = client.get("/api/data/history")
            self.assertEqual(response.status_code, 503)
            self.assertNotIn("private driver details", str(logs.output))
            self.assertNotIn("offline-fixture", str(logs.output))


if __name__ == "__main__":
    unittest.main()
