import os
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import create_app, database, migrate_database, parse_quota
from tests.test_sqlite_repository import SCHEMA


class Phase2ApiTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database_path = Path(directory.name) / "test_phase2.sqlite3"
        self.app = create_app({
            "TESTING": True,
            "DATABASE": self.database_path,
            "NODE_ID": "QuotaNode-01",
            "HEARTBEAT_TIMEOUT": 180,
        })
        environment = patch.dict(os.environ, NODE_API_TOKEN="")
        environment.start()
        self.addCleanup(environment.stop)
        self.client = self.app.test_client()

        self.now = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)
        clock = patch("app.utc_now", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def create_empty_schema(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.executescript(SCHEMA)

    def test_parse_quota_helper(self):
        self.assertEqual(parse_quota(10), 10.0)
        self.assertEqual(parse_quota(10.5), 10.5)
        self.assertEqual(parse_quota("10 GB"), 10.0)
        self.assertEqual(parse_quota("10.5GB"), 10.5)
        self.assertEqual(parse_quota("1024 MB"), 1.0)
        self.assertEqual(parse_quota("0"), 0.0)
        self.assertIsNone(parse_quota(None))
        self.assertIsNone(parse_quota("-5"))
        self.assertIsNone(parse_quota("invalid"))

    def test_empty_database_endpoints(self):
        self.create_empty_schema()
        # GET /api/data/latest on empty DB
        res = self.client.get("/api/data/latest")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertFalse(data["has_data"])
        self.assertEqual(data["device_status"], "no_data")
        self.assertIsNone(data["quota"])

        # GET /api/data/history on empty DB
        res_hist = self.client.get("/api/data/history")
        self.assertEqual(res_hist.status_code, 200)
        hist = res_hist.get_json()
        self.assertEqual(hist["count"], 0)
        self.assertEqual(hist["readings"], [])

        # GET /api/status on empty DB
        res_stat = self.client.get("/api/status")
        self.assertEqual(res_stat.status_code, 200)
        stat = res_stat.get_json()
        self.assertEqual(stat["backend_status"], "running")
        self.assertEqual(stat["device"]["status"], "no_data")
        self.assertIsNone(stat["device"]["last_seen"])

    def test_post_data_hardware_success(self):
        payload = {
            "device_id": "QuotaNode-01",
            "temperature": 29.5,
            "humidity": 75.0,
            "operator": "by.U",
            "signal": 31,
            "quota": "10.5 GB",
            "quota_status": "success",
            "expired_date": "25 Des 2026",
            "source": "hardware"
        }
        res = self.client.post("/api/data", json=payload)
        self.assertEqual(res.status_code, 201)
        resp_data = res.get_json()
        self.assertEqual(resp_data["status"], "success")
        self.assertEqual(resp_data["data"]["quota"], 10.5)
        self.assertEqual(resp_data["data"]["temperature"], 29.5)
        self.assertEqual(resp_data["data"]["humidity"], 75.0)

        # Verify GET /api/data/latest
        latest_res = self.client.get("/api/data/latest")
        self.assertEqual(latest_res.status_code, 200)
        latest = latest_res.get_json()
        self.assertTrue(latest["has_data"])
        self.assertEqual(latest["device_id"], "QuotaNode-01")
        self.assertEqual(latest["device_status"], "online")
        self.assertEqual(latest["quota"], 10.5)
        self.assertEqual(latest["temperature"], 29.5)
        self.assertEqual(latest["humidity"], 75.0)

    def test_post_data_ussd_failed_never_zero(self):
        # USSD failed should have quota as None, never 0
        payload = {
            "device_id": "QuotaNode-01",
            "operator": "by.U",
            "signal": 25,
            "quota_status": "failed",
            "source": "hardware"
        }
        res = self.client.post("/api/data", json=payload)
        self.assertEqual(res.status_code, 201)
        saved = res.get_json()["data"]
        self.assertIsNone(saved["quota"])
        self.assertEqual(saved["quota_status"], "failed")

    def test_optional_temperature_and_humidity(self):
        # Sensor values omitted or null
        payload = {
            "device_id": "QuotaNode-01",
            "operator": "by.U",
            "signal": 20,
            "quota": 5.0,
            "quota_status": "success"
        }
        res = self.client.post("/api/data", json=payload)
        self.assertEqual(res.status_code, 201)
        saved = res.get_json()["data"]
        self.assertIsNone(saved["temperature"])
        self.assertIsNone(saved["humidity"])

        # Invalid sensor value rejected
        res_bad = self.client.post("/api/data", json={**payload, "temperature": 150})
        self.assertEqual(res_bad.status_code, 400)
        res_bad_hum = self.client.post("/api/data", json={**payload, "humidity": -10})
        self.assertEqual(res_bad_hum.status_code, 400)

    def test_simulation_mode_isolation(self):
        # Post simulation data
        sim_payload = {
            "device_id": "QuotaNode-SIM",
            "temperature": 27.0,
            "humidity": 60.0,
            "operator": "SIMULATOR",
            "signal": 30,
            "quota": 50.0,
            "quota_status": "success",
            "source": "simulation"
        }
        res = self.client.post("/api/data", json=sim_payload)
        self.assertEqual(res.status_code, 201)

        # GET /api/data/latest (default hardware) must NOT return simulation data
        hw_latest = self.client.get("/api/data/latest").get_json()
        self.assertFalse(hw_latest["has_data"])
        self.assertEqual(hw_latest["device_status"], "no_data")

        # GET /api/status device status must remain 'no_data' (simulation data does not make device online)
        status_res = self.client.get("/api/status").get_json()
        self.assertEqual(status_res["device"]["status"], "no_data")
        self.assertEqual(status_res["simulation"]["count"], 1)

        # Query explicit source=simulation
        sim_latest = self.client.get("/api/data/latest?source=simulation").get_json()
        self.assertTrue(sim_latest["has_data"])
        self.assertEqual(sim_latest["device_id"], "QuotaNode-SIM")
        self.assertEqual(sim_latest["quota"], 50.0)

    def test_device_online_offline_status_timeout(self):
        # Post hardware data at t=0
        payload = {
            "device_id": "QuotaNode-01",
            "operator": "by.U",
            "signal": 28,
            "quota": 8.0,
            "quota_status": "success",
            "source": "hardware"
        }
        self.client.post("/api/data", json=payload)

        # At t=0s: online
        stat = self.client.get("/api/status").get_json()
        self.assertEqual(stat["device"]["status"], "online")
        self.assertEqual(stat["device"]["seconds_since_last_seen"], 0)

        # At t=179s: still online
        self.clock.return_value = self.now + timedelta(seconds=179)
        stat = self.client.get("/api/status").get_json()
        self.assertEqual(stat["device"]["status"], "online")
        self.assertEqual(stat["device"]["seconds_since_last_seen"], 179)

        # At t=181s: offline
        self.clock.return_value = self.now + timedelta(seconds=181)
        stat = self.client.get("/api/status").get_json()
        self.assertEqual(stat["device"]["status"], "offline")
        self.assertEqual(stat["device"]["seconds_since_last_seen"], 181)

        latest = self.client.get("/api/data/latest").get_json()
        self.assertEqual(latest["device_status"], "offline")

    def test_history_limit_and_source_filter(self):
        # Insert 3 hardware records and 2 simulation records
        for i in range(3):
            self.client.post("/api/data", json={
                "device_id": "QuotaNode-01",
                "quota": float(i + 1),
                "quota_status": "success",
                "source": "hardware"
            })
        for i in range(2):
            self.client.post("/api/data", json={
                "device_id": "QuotaNode-SIM",
                "quota": float(i + 10),
                "quota_status": "success",
                "source": "simulation"
            })

        # Hardware history
        hw_hist = self.client.get("/api/data/history?limit=10").get_json()
        self.assertEqual(hw_hist["count"], 3)
        self.assertTrue(all(r["source"] == "hardware" for r in hw_hist["readings"]))

        # Simulation history
        sim_hist = self.client.get("/api/data/history?source=simulation&limit=10").get_json()
        self.assertEqual(sim_hist["count"], 2)
        self.assertTrue(all(r["source"] == "simulation" for r in sim_hist["readings"]))

        # Limit parameter works
        hw_hist_lim = self.client.get("/api/data/history?limit=2").get_json()
        self.assertEqual(hw_hist_lim["count"], 2)

    def test_latest_filters_source_device_and_all(self):
        records = (
            {"device_id": "NODE-HW-1", "source": "hardware", "quota": 1, "quota_status": "success"},
            {"device_id": "NODE-HW-2", "source": "hardware", "quota": 2, "quota_status": "success"},
            {"device_id": "NODE-SIM-1", "source": "simulation", "quota": 3, "quota_status": "success"},
        )
        for payload in records:
            self.assertEqual(self.client.post("/api/data", json=payload).status_code, 201)

        cases = (
            ("?source=hardware", "NODE-HW-2"),
            ("?source=simulation", "NODE-SIM-1"),
            ("?source=all", "NODE-SIM-1"),
            ("?source=all&device_id=NODE-HW-1", "NODE-HW-1"),
            ("?source=hardware&device_id=NODE-HW-1", "NODE-HW-1"),
        )
        for query, expected_device in cases:
            with self.subTest(query=query):
                response = self.client.get("/api/data/latest" + query)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.get_json()["has_data"])
                self.assertEqual(response.get_json()["device_id"], expected_device)

        self.assertEqual(self.client.get("/api/data/latest?source=invalid").status_code, 400)

    def test_history_combined_filters_limits_and_id_order(self):
        for index in range(12):
            payload = {
                "device_id": "NODE-HW" if index % 2 == 0 else "NODE-OTHER",
                "source": "hardware" if index < 10 else "simulation",
                "quota": index,
                "quota_status": "success",
            }
            response = self.client.post("/api/data", json=payload)
            self.assertEqual(response.status_code, 201)

        default_history = self.client.get("/api/data/history").get_json()
        self.assertEqual(default_history["limit"], 10)
        self.assertEqual(default_history["count"], 10)
        self.assertEqual(
            [row["id"] for row in default_history["readings"]],
            sorted((row["id"] for row in default_history["readings"]), reverse=True),
        )

        self.assertEqual(self.client.get("/api/data/history?limit=1").get_json()["count"], 1)
        all_history = self.client.get("/api/data/history?source=all&limit=100").get_json()
        self.assertEqual(all_history["count"], 12)
        filtered = self.client.get(
            "/api/data/history?source=hardware&device_id=NODE-HW&limit=100"
        ).get_json()
        self.assertEqual(filtered["count"], 5)
        self.assertTrue(all(
            row["source"] == "hardware" and row["device_id"] == "NODE-HW"
            for row in filtered["readings"]
        ))
        for query in (
            "?limit=0", "?limit=101", "?limit=text", "?limit=1.5",
            "?limit=1&limit=2",
        ):
            with self.subTest(query=query):
                self.assertEqual(self.client.get("/api/data/history" + query).status_code, 400)

    def test_phase2_get_endpoints_disable_cache(self):
        self.create_empty_schema()
        for path in ("/api/data/latest", "/api/data/history", "/api/status"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers.get("Cache-Control"), "no-store")

    def test_quota_unknown_inherits_success_and_failed_retains_only_metadata(self):
        success = self.client.post("/api/data", json={
            "device_id": "NODE-QUOTA",
            "quota_status": "success",
            "quota": 6.25,
            "expired_date": "2026-12-31",
        })
        self.assertEqual(success.status_code, 201)
        saved_success = success.get_json()["data"]
        self.assertEqual(saved_success["quota"], 6.25)
        self.assertEqual(saved_success["quota_checked_at"], "2026-11-25T12:00:00Z")

        for status, expected_quota in (("unknown", 6.25), ("failed", None)):
            with self.subTest(status=status):
                response = self.client.post("/api/data", json={
                    "device_id": "NODE-QUOTA",
                    "quota_status": status,
                })
                self.assertEqual(response.status_code, 201)
                data = response.get_json()["data"]
                self.assertEqual(data["quota"], expected_quota)
                self.assertEqual(data["expired_date"], "2026-12-31")
                self.assertEqual(data["quota_checked_at"], saved_success["quota_checked_at"])
                self.assertEqual(data["quota_status"], status)

        no_history = self.client.post("/api/data", json={
            "device_id": "NODE-NO-SUCCESS",
            "quota_status": "failed",
        })
        self.assertEqual(no_history.status_code, 201)
        self.assertIsNone(no_history.get_json()["data"]["quota"])

    def test_heartbeat_exact_timeout_and_simulation_does_not_set_hardware_online(self):
        simulation = self.client.post("/api/data", json={
            "device_id": "NODE-SIM",
            "source": "simulation",
            "quota_status": "unknown",
        })
        self.assertEqual(simulation.status_code, 201)
        self.assertEqual(self.client.get("/api/status").get_json()["device"]["status"], "no_data")

        hardware = self.client.post("/api/data", json={
            "device_id": "NODE-HW",
            "source": "hardware",
            "quota_status": "unknown",
        })
        self.assertEqual(hardware.status_code, 201)
        self.clock.return_value = self.now + timedelta(seconds=180)
        status = self.client.get("/api/status").get_json()
        self.assertEqual(status["device"]["status"], "online")
        self.assertEqual(status["device"]["seconds_since_last_seen"], 180)

        self.clock.return_value = self.now + timedelta(seconds=180, microseconds=1)
        status = self.client.get("/api/status").get_json()
        self.assertEqual(status["device"]["status"], "offline")

    def test_migration_idempotent(self):
        with self.app.app_context(), database(write=True) as conn:
            migrate_database(conn)
            migrate_database(conn)
            migrate_database(conn)
        self.assertTrue(self.database_path.exists())

    def test_rebuild_nullable_constraints_preserves_records_and_tuple_conn(self):
        # Create DB mirroring the exact pre-fix Phase 2 schema with NOT NULL on provider, quota, expiredDate
        conn = sqlite3.connect(self.database_path)
        conn.execute("""
            CREATE TABLE readings (
                id INTEGER PRIMARY KEY,
                nodeId TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('Online', 'Offline')),
                provider TEXT NOT NULL,
                quota REAL NOT NULL CHECK (quota >= 0),
                signal REAL,
                expiredDate TEXT NOT NULL,
                received_at TEXT NOT NULL,
                device_id TEXT,
                operator TEXT,
                temperature REAL,
                humidity REAL,
                quota_status TEXT DEFAULT 'unknown',
                quota_check_status TEXT DEFAULT 'unknown',
                source TEXT DEFAULT 'hardware',
                heartbeat_at TEXT,
                quota_checked_at TEXT
            )
        """)
        conn.execute("""
            INSERT INTO readings (id, nodeId, status, provider, quota, signal, expiredDate, received_at, device_id, operator, source)
            VALUES (1, 'QuotaNode-01', 'Online', 'by.U', 12.5, -75, '2026-12-31', '2026-11-20T10:00:00Z', 'QuotaNode-01', 'by.U', 'hardware')
        """)
        conn.commit()
        # Run migrate_database directly with plain tuple connection (no row_factory)
        migrate_database(conn)
        migrate_database(conn)
        conn.commit()

        # Verify record count and data preserved
        rows = conn.execute("SELECT id, nodeId, device_id, provider, operator, quota, source FROM readings").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0], (1, "QuotaNode-01", "QuotaNode-01", "by.U", "by.U", 12.5, "hardware"))

        # Verify provider, quota, expiredDate are now nullable (notnull == 0)
        info = {r[1]: r[3] for r in conn.execute("PRAGMA table_info(readings)").fetchall()}
        self.assertEqual(info["provider"], 0)
        self.assertEqual(info["quota"], 0)
        self.assertEqual(info["expiredDate"], 0)
        conn.close()

        # Now test POST /api/data with quota_status=failed (quota=NULL) and NO operator
        res = self.client.post("/api/data", json={
            "device_id": "QuotaNode-02",
            "quota_status": "failed",
            "source": "hardware"
        })
        self.assertEqual(res.status_code, 201)
        saved = res.get_json()["data"]
        self.assertIsNone(saved["quota"])
        self.assertIsNone(saved["operator"])
        self.assertEqual(saved["quota_status"], "failed")


if __name__ == "__main__":
    unittest.main()
