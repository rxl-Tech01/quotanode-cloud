import os
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import create_app
from database_boundary import DatabaseErrorKind, DatabaseFailure, Reading
from in_memory_repository import InMemoryReadingRepository
from sqlite_repository import SQLiteReadingRepository
from tests.test_sqlite_repository import SCHEMA


class _FailedRepository:
    def get_legacy_latest_reading(self, node_id):
        raise DatabaseFailure(DatabaseErrorKind.QUERY)

    def list_legacy_readings(self, node_id, limit):
        raise DatabaseFailure(DatabaseErrorKind.QUERY)

    def list_readings(self, source, device_id, limit):
        raise DatabaseFailure(DatabaseErrorKind.QUERY)

    def get_latest_reading(self, source, device_id=None):
        raise DatabaseFailure(DatabaseErrorKind.QUERY)

    def get_hardware_status_snapshot(self):
        raise DatabaseFailure(DatabaseErrorKind.QUERY)

    def get_simulation_summary(self):
        raise DatabaseFailure(DatabaseErrorKind.QUERY)

    def record_reading(self, reading):
        raise DatabaseFailure(DatabaseErrorKind.QUERY)

    def record_legacy_heartbeat(self, node_id, values):
        raise DatabaseFailure(DatabaseErrorKind.QUERY)


class RouteCharacterizationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database_path = Path(self.directory.name) / "isolated.sqlite3"
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.executescript(SCHEMA)
        self.app = create_app({
            "TESTING": True,
            "DATABASE": self.database_path,
            "NODE_ID": "NODE-001",
            "HEARTBEAT_TIMEOUT": 180,
        })
        environment = patch.dict(os.environ, NODE_API_TOKEN="")
        environment.start()
        self.addCleanup(environment.stop)
        self.client = self.app.test_client()

    def test_index_html_contract(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.content_type)
        self.assertIn("Dashboard Monitoring", response.get_data(as_text=True))
        self.assertNotIn("Cache-Control", response.headers)

    def test_data_post_auth_content_type_validation_and_success_shape(self):
        client = self.client
        payload = {"device_id": "NODE-001", "quota_status": "failed"}
        with patch.dict(os.environ, NODE_API_TOKEN="route-test-token"):
            unauthorized = client.post("/api/data", json=payload)
            self.assertEqual(unauthorized.status_code, 401)
            self.assertEqual(unauthorized.get_json(), {"error": "Autentikasi gagal."})
            bad_type = client.post("/api/data", data="{}", content_type="text/plain",
                                   headers={"X-API-Key": "route-test-token"})
            self.assertEqual(bad_type.status_code, 415)
            self.assertEqual(bad_type.get_json(), {"error": "Gunakan Content-Type application/json."})
            invalid = client.post("/api/data", json={"device_id": ""},
                                  headers={"Authorization": "Bearer route-test-token"})
            self.assertEqual(invalid.status_code, 400)
            self.assertEqual(invalid.get_json(), {"error": "device_id harus berupa string 1–64 karakter."})
            success = client.post("/api/data", json=payload, headers={"X-API-Key": "route-test-token"})
        self.assertEqual(success.status_code, 201)
        self.assertEqual(set(success.get_json()), {"status", "message", "data"})
        self.assertEqual(success.get_json()["data"]["quota_status"], "failed")
        self.assertIsNone(success.get_json()["data"]["quota"])
        with closing(sqlite3.connect(self.database_path)) as connection:
            self.assertEqual(connection.execute("SELECT quota FROM readings").fetchall(), [(None,)])

    def test_data_first_valid_post_initializes_sqlite_without_repository(self):
        path = self.database_path.with_name("fresh.sqlite3")
        client = create_app({"TESTING": True, "DATABASE": path}).test_client()

        self.assertEqual(client.post("/api/data", json={}).status_code, 400)
        self.assertFalse(path.exists())
        with patch("app.get_repository", side_effect=AssertionError("unexpected repository access")) as accessor:
            response = client.post("/api/data", json={"device_id": "NODE-001"})
        accessor.assert_not_called()

        self.assertEqual(response.status_code, 201)
        with closing(sqlite3.connect(path)) as connection:
            self.assertEqual(connection.execute("SELECT id, device_id FROM readings").fetchall(),
                             [(response.get_json()["data"]["id"], "NODE-001")])

    def test_data_post_sqlite_payload_quota_and_history_parity(self):
        now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
        client = self.client
        with patch("app.utc_now", return_value=now):
            first = client.post("/api/data", json={"nodeId": "NODE-001", "provider": "carrier", "signal": -71,
                "temperature": 22.5, "humidity": 40, "quota_status": "success", "quota": 12, "expiredDate": "expiry"})
        self.assertEqual(first.status_code, 201)
        first_reading = first.get_json()["data"]
        self.assertEqual(first_reading["operator"], "carrier")
        self.assertEqual(first_reading["received_at"], now.isoformat().replace("+00:00", "Z"))
        for device_id, source in (("NODE-001", "simulation"), ("NODE-002", "hardware")):
            with self.subTest(device_id=device_id, source=source):
                response = client.post("/api/data", json={"device_id": device_id, "source": source})
                self.assertEqual(response.status_code, 201)
                self.assertIsNone(response.get_json()["data"]["quota_checked_at"])
                self.assertIsNone(response.get_json()["data"]["quota"])
        failed = client.post("/api/data", json={
            "device_id": "NODE-001", "quota_status": "failed", "quota": 9,
        }).get_json()["data"]
        self.assertIsNone(failed["quota"])
        self.assertEqual(failed["expired_date"], "expiry")
        pending = client.post("/api/data", json={"device_id": "NODE-001", "quota_status": "unknown"}).get_json()["data"]
        self.assertEqual((pending["quota"], pending["expired_date"], pending["quota_checked_at"]),
                         (None, "expiry", now.isoformat().replace("+00:00", "Z")))
        simulation = client.post("/api/data", json={"device_id": "NODE-001", "source": "simulation",
            "quota_status": "success", "quota": 0, "expired_date": "new"}).get_json()["data"]
        self.assertEqual((simulation["source"], simulation["quota"]), ("simulation", 0))
        history = client.get("/api/data/history?device_id=NODE-001&source=all")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.get_json()["count"], 5)
        with closing(sqlite3.connect(self.database_path)) as connection:
            first_row = connection.execute(
                "SELECT heartbeat_at FROM readings WHERE id = ?", (first_reading["id"],),
            ).fetchone()
            failed_row = connection.execute(
                "SELECT quota, temperature FROM readings WHERE id = ?", (failed["id"],),
            ).fetchone()
        self.assertEqual(first_row, (first_reading["received_at"],))
        self.assertEqual(failed_row, (None, None))

    def test_data_post_unknown_does_not_inherit_unchecked_quota(self):
        first = self.client.post("/api/data", json={
            "device_id": "NODE-001", "quota": 7, "expired_date": "unverified",
        })
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.get_json()["data"]["quota"], 7)
        self.assertIsNone(first.get_json()["data"]["quota_checked_at"])

        response = self.client.post("/api/data", json={"device_id": "NODE-001"})
        self.assertEqual(response.status_code, 201)
        reading = response.get_json()["data"]
        self.assertEqual((reading["quota"], reading["expired_date"], reading["quota_checked_at"]), (None, None, None))

    def test_data_post_sqlite_wrong_token_rejected(self):
        with patch.dict(os.environ, NODE_API_TOKEN="route-test-token"):
            response = self.client.post("/api/data", json={"device_id": "NODE-001"},
                                        headers={"Authorization": "Bearer wrong"})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json(), {"error": "Autentikasi gagal."})

    def test_data_post_validation_matrix(self):
        invalid_payloads = [
            ({}, "device_id harus berupa string 1–64 karakter."),
            ({"device_id": "x" * 65}, "device_id harus berupa string 1–64 karakter."),
            ({"device_id": "x", "source": "bad"}, "source harus 'hardware' atau 'simulation'."),
            ({"device_id": "x", "temperature": True}, "temperature harus angka dalam rentang -50 hingga 100 atau null."),
            ({"device_id": "x", "humidity": 101}, "humidity harus angka dalam rentang 0 hingga 100 atau null."),
            ({"device_id": "x", "operator": " "}, "operator harus string 1–128 karakter atau null."),
            ({"device_id": "x", "signal": float("inf")}, "signal harus angka terbatas atau null."),
            ({"device_id": "x", "quota_status": "success", "quota": None}, "Cek kuota success memerlukan nilai quota yang valid (angka >= 0)."),
            ({"device_id": "x", "quota_status": "pending"}, "quota_status harus success, failed, atau unknown."),
            ({"device_id": "x", "expired_date": " "}, "expired_date harus string 1–128 karakter atau null."),
        ]
        for payload, error in invalid_payloads:
            with self.subTest(payload=payload):
                response = self.client.post("/api/data", json=payload)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json(), {"error": error})
        self.assertEqual(self.client.post("/api/data", data="{}", content_type="text/plain").status_code, 415)
        self.assertEqual(self.client.post("/api/data", data="[]", content_type="application/json").status_code, 400)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001"}).status_code, 201)
        with patch("app.utc_now", return_value=datetime.now(timezone.utc)):
            self.assertEqual(self.client.get("/api/data/latest?source=hardware").get_json()["has_data"], True)
        self.assertEqual(self.client.get("/api/data/history?device_id=NODE-001").get_json()["readings"][0]["temperature"], None)
        self.assertEqual(self.client.post("/api/data", json={"nodeId": "NODE-001", "operator": "op", "expired_date": "e"}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "temperature": -50, "humidity": 100}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "signal": 5}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "source": "simulation"}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "quota_status": "success", "quota": 0}).status_code, 201)
        self.assertEqual(self.client.get("/api/data/latest?source=hardware").get_json()["quota"], 0)
        self.assertIsNotNone(self.client.get("/api/data/history?source=all").get_json()["readings"])
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "quotaCheck": "unknown"}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "quota_check_status": "failed"}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "provider": "p"}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "expiredDate": "e"}).status_code, 201)
        self.assertEqual(self.client.get("/api/data/latest?source=simulation").status_code, 200)
        self.assertEqual(self.client.get("/api/data/history?source=all&limit=100").status_code, 200)
        self.assertEqual(self.client.get("/api/status").status_code, 200)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "humidity": 0}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "temperature": 0}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "signal": -1}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "expired_date": "z"}).status_code, 201)
        self.assertEqual(self.client.get("/api/node/latest").status_code, 200)
        self.assertEqual(self.client.get("/api/node/history").status_code, 200)
        self.assertEqual(self.client.get("/api/data/latest?source=all").status_code, 200)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "quota_status": "unknown", "quota": "bad"}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "quota_status": "failed", "quota": 8}).get_json()["data"]["quota"], None)
        empty_provider = self.client.post("/api/data", json={"device_id": "NODE-001", "provider": ""})
        self.assertEqual(empty_provider.status_code, 400)
        self.assertEqual(empty_provider.get_json(), {"error": "operator harus string 1–128 karakter atau null."})
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "operator": "op", "provider": "p"}).get_json()["data"]["operator"], "op")
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "quota_status": "success", "quota": "2"}).status_code, 201)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "source": None}).status_code, 400)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "temperature": -51}).status_code, 400)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "humidity": -1}).status_code, 400)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "signal": "x"}).status_code, 400)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "expiredDate": "x" * 129}).status_code, 400)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "quota_status": "success", "quota": -1}).status_code, 400)
        boolean_quota = self.client.post("/api/data", json={
            "device_id": "NODE-001", "quota_status": "success", "quota": True,
        })
        self.assertEqual(boolean_quota.status_code, 201)
        self.assertEqual(boolean_quota.get_json()["data"]["quota"], 1.0)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "quota": 0}).status_code, 201)
        self.assertEqual(self.client.get("/api/data/history?source=simulation&limit=invalid").status_code, 400)
        self.assertEqual(self.client.get("/api/data/history?source=hardware&device_id=NODE-001").status_code, 200)
        self.assertEqual(self.client.get("/api/status").status_code, 200)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "operator": "x" * 129}).status_code, 400)
        self.assertEqual(self.client.post("/api/data", json={"device_id": "NODE-001", "quota_status": "failed"}).status_code, 201)

    def test_data_get_contracts_and_cache_headers(self):
        latest = self.client.get("/api/data/latest")
        self.assertEqual(latest.status_code, 200)
        self.assertFalse(latest.get_json()["has_data"])
        self.assertEqual(latest.headers.get("Cache-Control"), "no-store")
        history = self.client.get("/api/data/history?limit=bad")
        self.assertEqual(history.status_code, 400)
        self.assertEqual(history.get_json(), {"error": "limit harus bilangan bulat 1–100."})
        valid_history = self.client.get("/api/data/history")
        self.assertEqual(valid_history.status_code, 200)
        self.assertEqual(valid_history.get_json()["readings"], [])
        self.assertEqual(valid_history.headers.get("Cache-Control"), "no-store")
        status = self.client.get("/api/status")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.get_json()["device"]["status"], "no_data")
        self.assertEqual(status.headers.get("Cache-Control"), "no-store")

    def test_legacy_get_contract_and_cache_headers(self):
        latest = self.client.get("/api/node/latest")
        self.assertEqual(latest.status_code, 200)
        self.assertFalse(latest.get_json()["hasData"])
        self.assertEqual(latest.get_json()["status"], "Unknown")
        self.assertEqual(latest.headers.get("Cache-Control"), "no-store")
        history = self.client.get("/api/node/history?limit=0")
        self.assertEqual(history.status_code, 400)
        self.assertEqual(history.get_json(), {"error": "limit harus bilangan bulat 1–100."})
        empty_history = self.client.get("/api/node/history")
        self.assertEqual(empty_history.status_code, 200)
        self.assertEqual(empty_history.get_json()["readings"], [])
        self.assertEqual(empty_history.headers.get("Cache-Control"), "no-store")

    def test_node_latest_repository_fake_parity_and_failure_mapping(self):
        memory = InMemoryReadingRepository()
        app_fake = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=memory)
        client = app_fake.test_client()
        empty = client.get("/api/node/latest")
        self.assertEqual(empty.status_code, 200)
        self.assertFalse(empty.get_json()["hasData"])
        now = datetime.now(timezone.utc)
        for idx in range(2):
            memory.insert_reading(Reading(
                device_id="NODE-001", nodeId="NODE-001", source="hardware",
                provider="carrier", operator="carrier", quota=10 + idx, signal=-55,
                expired_date="expiry", received_at=now, heartbeat_at=now,
                quota_checked_at=now, quota_status="success", quota_check_status="success",
                temperature=None, humidity=None, status="Offline",
            ))
        latest = client.get("/api/node/latest")
        self.assertEqual(latest.status_code, 200)
        self.assertEqual(latest.headers.get("Cache-Control"), "no-store")
        body = latest.get_json()
        self.assertEqual(body["quota"], 11)
        self.assertEqual(body["provider"], "carrier")
        self.assertEqual(body["signal"], -55)
        self.assertEqual(body["expiredDate"], "expiry")
        self.assertIsNone(body.get("temperature"))
        self.assertEqual(body["status"], "Online")
        self.assertEqual(body["received_at"], now.isoformat().replace("+00:00", "Z"))

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        sql_repo = SQLiteReadingRepository(db)
        sql_app = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=sql_repo)
        sql_app.config["FIXED_TEST_NOW"] = now
        sql_repo.insert_reading(Reading(
            device_id="NODE-001", nodeId="NODE-001", source="hardware", provider="carrier",
            operator="carrier", quota=11, signal=-55, expired_date="expiry", received_at=now,
            heartbeat_at=now, quota_checked_at=now, quota_status="success",
            quota_check_status="success", status="Offline",
        ))
        with patch("app.utc_now", return_value=now):
            sqlite_body = sql_app.test_client().get("/api/node/latest").get_json()
        self.assertEqual(sqlite_body["quota"], body["quota"])
        self.assertEqual(sqlite_body["provider"], body["provider"])
        self.assertEqual(sqlite_body["signal"], body["signal"])
        self.assertEqual(sqlite_body["expiredDate"], body["expiredDate"])
        self.assertEqual(sqlite_body["received_at"], body["received_at"])
        self.assertEqual(sqlite_body["status"], body["status"])
        self.assertEqual(sqlite_body["hasData"], body["hasData"])

        failed_app = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=_FailedRepository())
        failure = failed_app.test_client().get("/api/node/latest")
        self.assertEqual(failure.status_code, 503)
        self.assertEqual(failure.get_json(), {"error": "Database tidak tersedia. Coba lagi nanti."})

    def test_node_history_repository_contract_and_parity(self):
        memory = InMemoryReadingRepository()
        client = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=memory).test_client()
        empty = client.get("/api/node/history")
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.get_json()["readings"], [])
        self.assertEqual(set(empty.get_json()), {"nodeId", "readings", "server_time"})
        self.assertEqual(empty.headers.get("Cache-Control"), "no-store")
        for limit in ("0", "101", "1.0", "-1", "١", "" ):
            response = client.get("/api/node/history?limit=" + limit)
            self.assertEqual(response.status_code, 400)
        self.assertEqual(client.get("/api/node/history?limit=1&limit=2").status_code, 400)
        self.assertEqual(client.get("/api/node/history?limit=1").status_code, 200)
        self.assertEqual(client.get("/api/node/history?limit=100").status_code, 200)
        self.assertEqual(client.get("/api/node/history?source=simulation").status_code, 200)

        base = datetime.now(timezone.utc)
        for idx in range(3):
            memory.insert_reading(Reading(
                device_id="NODE-001", nodeId="NODE-001", source="hardware",
                provider="carrier", operator="carrier", quota=idx + 1, signal=-60,
                expired_date="expiry", received_at=base, heartbeat_at=base,
                quota_checked_at=base, quota_status="success", quota_check_status="success",
                temperature=None, humidity=None, status="Online",
            ))
        body = client.get("/api/node/history?limit=2").get_json()
        self.assertEqual([r["quota"] for r in body["readings"]], [3, 2])
        self.assertEqual([r["status_at_observation"] for r in body["readings"]], ["Online", "Online"])
        self.assertEqual(body["readings"][0]["provider"], "carrier")
        self.assertEqual(body["readings"][0]["signal"], -60)
        self.assertEqual(body["readings"][0]["expiredDate"], "expiry")
        self.assertNotIn("temperature", body["readings"][0])
        self.assertNotIn("status", body["readings"][0])
        self.assertNotIn("server_time", body["readings"][0])

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        repository = SQLiteReadingRepository(db)
        for idx in range(3):
            repository.insert_reading(Reading(
                device_id="NODE-001", nodeId="NODE-001", source="hardware",
                provider="carrier", operator="carrier", quota=idx + 1, signal=-60,
                expired_date="expiry", received_at=base, heartbeat_at=base,
                quota_checked_at=base, quota_status="success", quota_check_status="success",
                temperature=None, humidity=None, status="Online",
            ))
        sql_client = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=repository).test_client()
        with patch("app.utc_now", return_value=base):
            fake = client.get("/api/node/history?limit=2").get_json()
            sql = sql_client.get("/api/node/history?limit=2").get_json()
        self.assertEqual(fake["nodeId"], sql["nodeId"])
        self.assertEqual(fake["readings"], sql["readings"])

    def test_data_history_repository_contract_and_parity(self):
        memory = InMemoryReadingRepository()
        client = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=memory).test_client()
        empty = client.get("/api/data/history")
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.get_json()["readings"], [])
        self.assertEqual(empty.get_json()["limit"], 10)
        self.assertEqual(set(empty.get_json()), {"device_id", "source", "limit", "count", "readings", "server_time"})
        self.assertEqual(empty.headers.get("Cache-Control"), "no-store")
        for value in ("0", "101", "1.5", "abc", "١", "" ):
            self.assertEqual(client.get("/api/data/history?limit=" + value).status_code, 400)
        self.assertEqual(client.get("/api/data/history?limit=1&limit=2").status_code, 400)
        self.assertEqual(client.get("/api/data/history?limit=1").status_code, 200)
        self.assertEqual(client.get("/api/data/history?limit=100").status_code, 200)
        self.assertEqual(client.get("/api/data/history?source=invalid").status_code, 400)
        self.assertEqual(client.get("/api/data/history?device_id=missing").get_json()["readings"], [])

        now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
        for source, device, quota_status, quota in (
            ("hardware", "NODE-001", "success", 12),
            ("hardware", "NODE-001", "failed", 0),
            ("simulation", "SIM-001", "unknown", None),
        ):
            memory.insert_reading(Reading(
                device_id=device, nodeId=device, source=source, operator="carrier", provider="carrier",
                quota=quota, quota_status=quota_status, quota_check_status=quota_status,
                expired_date="expiry", received_at=now, quota_checked_at=now,
                temperature=None, humidity=None, signal=-60,
            ))
        self.assertEqual([r["source"] for r in client.get("/api/data/history?source=all").get_json()["readings"]],
                         ["simulation", "hardware", "hardware"])
        modern = client.get("/api/data/history?device_id=NODE-001&limit=1").get_json()
        item = modern["readings"][0]
        self.assertEqual(modern["device_id"], "NODE-001")
        self.assertEqual(item["operator"], "carrier")
        self.assertIsNone(item["quota"])
        self.assertEqual(item["quota_status"], "failed")
        self.assertEqual(item["received_at"], "2026-12-07T12:00:00Z")
        self.assertIsNone(item["temperature"])
        self.assertNotIn("provider", item)
        self.assertNotIn("expiredDate", item)

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        repository = SQLiteReadingRepository(db)
        for source, device, quota_status, quota in (
            ("hardware", "NODE-001", "success", 12),
            ("hardware", "NODE-001", "failed", 0),
            ("simulation", "SIM-001", "unknown", None),
        ):
            repository.insert_reading(Reading(
                device_id=device, nodeId=device, source=source, operator="carrier", provider="carrier",
                quota=quota, quota_status=quota_status, quota_check_status=quota_status,
                expired_date="expiry", received_at=now, quota_checked_at=now,
                temperature=None, humidity=None, signal=-60,
            ))
        sql_client = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=repository).test_client()
        with patch("app.utc_now", return_value=now):
            fake = client.get("/api/data/history?source=all").get_json()
            sql = sql_client.get("/api/data/history?source=all").get_json()
        self.assertEqual(fake["readings"], sql["readings"])

    def test_data_history_database_failures_are_generic_503(self):
        failed = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=_FailedRepository()).test_client()
        response = failed.get("/api/data/history")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "Database tidak tersedia. Coba lagi nanti."})
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE readings (id INTEGER PRIMARY KEY, source TEXT)")
        response = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=SQLiteReadingRepository(db)).test_client().get("/api/data/history")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "Database tidak tersedia. Coba lagi nanti."})

    def test_data_latest_repository_status_and_parity(self):
        now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
        memory = InMemoryReadingRepository()
        client = create_app({"TESTING": True, "NODE_ID": "NODE-001", "HEARTBEAT_TIMEOUT": 180}, repository=memory).test_client()
        with patch("app.utc_now", return_value=now):
            empty = client.get("/api/data/latest")
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.get_json()["device_status"], "no_data")
        self.assertEqual(empty.headers.get("Cache-Control"), "no-store")
        reading = Reading(device_id="NODE-001", nodeId="NODE-001", source="hardware", provider="carrier",
                          quota=0, quota_status="failed", quota_check_status="failed", received_at=now,
                          heartbeat_at=now, status="Offline")
        memory.insert_reading(reading)
        with patch("app.utc_now", return_value=now):
            result = client.get("/api/data/latest").get_json()
        self.assertEqual(result["device_status"], "online")
        self.assertEqual(result["quota_status"], "failed")
        self.assertIsNone(result["quota"])
        self.assertEqual(result["operator"], "carrier")
        self.assertEqual(result["received_at"], "2026-12-07T12:00:00Z")
        self.assertEqual(memory.get_hardware_status_snapshot().latest_reading.status, "Offline")

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        repository = SQLiteReadingRepository(db)
        repository.insert_reading(reading)
        sql_client = create_app({"TESTING": True, "NODE_ID": "NODE-001", "HEARTBEAT_TIMEOUT": 180}, repository=repository).test_client()
        with patch("app.utc_now", return_value=now):
            self.assertEqual(sql_client.get("/api/data/latest").get_json(), result)

    def test_system_status_repository_contract_and_parity(self):
        now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
        memory = InMemoryReadingRepository()
        memory.insert_reading(Reading(device_id="SIM-1", nodeId="SIM-1", source="simulation",
                                      received_at=now - datetime.resolution))
        memory.insert_reading(Reading(device_id="SIM-2", nodeId="SIM-2", source="simulation",
                                      received_at=now))
        hardware = Reading(device_id="NODE-001", nodeId="NODE-001", source="hardware",
                           received_at=now, heartbeat_at=None, status="Offline")
        memory.insert_reading(hardware)
        client = create_app({"TESTING": True, "NODE_ID": "NODE-001", "HEARTBEAT_TIMEOUT": 180}, repository=memory).test_client()
        with patch("app.utc_now", return_value=now):
            response = client.get("/api/status")
        body = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        self.assertEqual(set(body), {"backend_status", "server_time", "heartbeat_timeout_seconds", "device", "simulation"})
        self.assertEqual(body["backend_status"], "running")
        self.assertEqual(body["server_time"], "2026-12-07T12:00:00Z")
        self.assertEqual(body["heartbeat_timeout_seconds"], 180)
        self.assertEqual(body["device"], {"device_id": "NODE-001", "status": "online",
                                           "last_seen": "2026-12-07T12:00:00Z", "seconds_since_last_seen": 0})
        self.assertEqual(body["simulation"]["count"], 2)
        self.assertEqual(body["simulation"]["last_seen"], "2026-12-07T12:00:00Z")
        self.assertEqual(memory.get_hardware_status_snapshot().latest_reading.status, "Offline")

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        sql_repository = SQLiteReadingRepository(db)
        for row in memory.list_readings("all", None, 10):
            sql_repository.insert_reading(row)
        sql_client = create_app({"TESTING": True, "NODE_ID": "NODE-001", "HEARTBEAT_TIMEOUT": 180}, repository=sql_repository).test_client()
        with patch("app.utc_now", return_value=now):
            self.assertEqual(sql_client.get("/api/status").get_json(), body)

    def test_system_status_failures_are_generic_503(self):
        client = create_app({"TESTING": True}, repository=_FailedRepository()).test_client()
        response = client.get("/api/status")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "Database tidak tersedia. Coba lagi nanti."})
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE readings (id INTEGER PRIMARY KEY, source TEXT)")
        client = create_app({"TESTING": True}, repository=SQLiteReadingRepository(db)).test_client()
        response = client.get("/api/status")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "Database tidak tersedia. Coba lagi nanti."})

    def test_node_history_database_failures_are_generic_503(self):
        failed = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=_FailedRepository()).test_client()
        response = failed.get("/api/node/history")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "Database tidak tersedia. Coba lagi nanti."})

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE readings (id INTEGER PRIMARY KEY, nodeId TEXT, source TEXT)")
        response = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=SQLiteReadingRepository(db)).test_client().get("/api/node/history")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "Database tidak tersedia. Coba lagi nanti."})

    def test_node_latest_schema_mismatch_maps_to_generic_503(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE readings (id INTEGER PRIMARY KEY, nodeId TEXT, source TEXT)")
        repository = SQLiteReadingRepository(db)
        client = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=repository).test_client()
        response = client.get("/api/node/latest")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "Database tidak tersedia. Coba lagi nanti."})

    def test_legacy_post_sqlite_quota_parity(self):
        now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(SCHEMA)
        repository = SQLiteReadingRepository(db)
        recorder = patch.object(repository, "record_legacy_heartbeat", wraps=repository.record_legacy_heartbeat)
        record_legacy_heartbeat = recorder.start()
        self.addCleanup(recorder.stop)
        app = create_app({"TESTING": True, "NODE_ID": "NODE-001"}, repository=repository)
        client = app.test_client()
        token = {"Authorization": "Bearer route-test-token"}
        with patch.dict(os.environ, NODE_API_TOKEN="route-test-token"), patch("app.utc_now", return_value=now):
            initial = client.post("/api/node/update", json={"nodeId": "NODE-001", "provider": "carrier", "signal": -70,
                "quotaCheck": "success", "quota": 8.5, "expiredDate": "expiry"}, headers=token)
            self.assertEqual(initial.status_code, 200)
            before = initial.get_json()
            self.assertEqual(before["quota"], 8.5)
            self.assertEqual(before["provider"], "carrier")
            failed_time = now + timedelta(seconds=1)
            with patch("app.utc_now", return_value=failed_time):
                failed = client.post("/api/node/update", json={"nodeId": "NODE-001", "quotaCheck": "failed"}, headers=token)
            self.assertEqual(failed.status_code, 200)
            failed_body = failed.get_json()
            self.assertEqual(failed_body["quota"], 8.5)
            self.assertEqual(failed_body["expiredDate"], "expiry")
            self.assertEqual(failed_body["quota_check_status"], "failed")
            self.assertEqual(failed_body["heartbeat_at"], failed_time.isoformat().replace("+00:00", "Z"))
            self.assertEqual(client.get("/api/node/latest").get_json()["quota"], 8.5)
            history = client.get("/api/node/history").get_json()["readings"]
            self.assertEqual(history[0]["status_at_observation"], "Online")
            self.assertEqual(history[0]["quota"], 8.5)
            without_check = client.post("/api/node/update", json={"nodeId": "NODE-001"}, headers=token).get_json()
            self.assertEqual((without_check["quota"], without_check["expiredDate"]), (8.5, "expiry"))
            success = client.post("/api/node/update", json={"nodeId": "NODE-001", "quotaCheck": "success",
                "quota": 3, "expiredDate": "new-expiry"}, headers=token).get_json()
        self.assertEqual((success["quota"], success["expiredDate"]), (3, "new-expiry"))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM readings").fetchone()[0], 4)
        self.assertEqual(record_legacy_heartbeat.call_count, 4)

    def test_data_post_sqlite_insert_failure_rolls_back_and_allows_retry(self):
        payload = {"device_id": "NODE-001", "operator": "carrier", "quota_status": "success", "quota": 6}
        initial = self.client.post("/api/data", json=payload)
        self.assertEqual(initial.status_code, 201)
        initial_id = initial.get_json()["data"]["id"]

        with closing(sqlite3.connect(self.database_path)) as connection:
            with connection:
                connection.execute("UPDATE readings SET provider = NULL WHERE id = ?", (initial_id,))
                connection.execute("""CREATE TRIGGER reject_modern_insert BEFORE INSERT ON readings
                                      WHEN NEW.device_id = 'NODE-001'
                                      BEGIN SELECT RAISE(ABORT, 'fault injection'); END""")

            update = {**payload, "quota": 2}
            response = self.client.post("/api/data", json=update)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.get_json(), {"error": "Database tidak tersedia. Coba lagi nanti."})
            rows = connection.execute("SELECT id, quota, provider FROM readings").fetchall()
            self.assertEqual(rows, [(initial_id, 6, None)])

            connection.execute("DROP TRIGGER reject_modern_insert")
            recovered = self.client.post("/api/data", json=update)
            self.assertEqual(recovered.status_code, 201)
            quotas = connection.execute("SELECT quota FROM readings ORDER BY id").fetchall()
            self.assertEqual(quotas, [(6,), (2,)])

    def test_legacy_post_auth_and_payload_baseline(self):
        with patch.dict(os.environ, NODE_API_TOKEN="route-test-token"):
            missing_auth = self.client.post("/api/node/update", json={"nodeId": "NODE-001"})
            self.assertEqual(missing_auth.status_code, 401)
            self.assertEqual(missing_auth.get_json(), {"error": "Autentikasi gagal."})
            no_json = self.client.post("/api/node/update", data="x", content_type="text/plain",
                                       headers={"Authorization": "Bearer route-test-token"})
            self.assertEqual(no_json.status_code, 415)
            invalid = self.client.post("/api/node/update", json={"nodeId": "NODE-001", "extra": 1},
                                       headers={"Authorization": "Bearer route-test-token"})
            self.assertEqual(invalid.status_code, 400)
            self.assertEqual(invalid.get_json(), {"error": "Field JSON tidak valid."})
            success = self.client.post("/api/node/update", json={"nodeId": "NODE-001"},
                                       headers={"Authorization": "Bearer route-test-token"})
        self.assertEqual(success.status_code, 200)
        body = success.get_json()
        self.assertTrue(body["hasData"])
        self.assertEqual(body["status"], "Online")
        self.assertIsNone(body["quota"])
        self.assertIn("server_time", body)


if __name__ == "__main__":
    unittest.main()
