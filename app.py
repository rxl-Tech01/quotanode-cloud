import hmac
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from sys import float_info

from flask import Blueprint, Flask, current_app, g, jsonify, render_template, request

from database_boundary import DatabaseFailure, Reading, ReadingRepository, api_timestamp
from hardware_status import observe_hardware_status
from postgresql_repository import connect_postgresql_repository
from sqlite_repository import SQLiteReadingRepository

bp = Blueprint("quotanode", __name__)


def _sqlite_repository_for_request() -> ReadingRepository:
    connection = sqlite3.connect(current_app.config["DATABASE"])
    connection.row_factory = sqlite3.Row
    return SQLiteReadingRepository(connection)


def _configured_repository_for_request() -> ReadingRepository:
    if current_app.config["DATABASE_BACKEND"] == "postgresql":
        return connect_postgresql_repository(os.environ.get("DATABASE_URL"))
    return _sqlite_repository_for_request()


def get_repository() -> ReadingRepository:
    """Return injected request repository; factory-created instances are teardown-owned."""
    if "reading_repository" not in g:
        injected = current_app.config.get("INJECTED_REPOSITORY")
        if injected is not None:
            g.reading_repository = injected
            g.reading_repository_owned = False
        else:
            factory = current_app.config.get("REPOSITORY_FACTORY")
            if factory is None:
                raise RuntimeError("No repository factory configured.")
            g.reading_repository = factory()
            g.reading_repository_owned = True
    return g.reading_repository


def create_app(config: dict | None = None, *, repository: ReadingRepository | None = None,
               repository_factory=None, _defer_routes: bool = False) -> Flask:
    application = Flask(__name__)
    application.config.update(
        DATABASE=Path(application.root_path) / "monitoring.sqlite3",
        DATABASE_BACKEND=os.environ.get("QUOTANODE_DB_BACKEND", "sqlite"),
        NODE_ID=os.environ.get("NODE_ID", "NODE-001"),
        HEARTBEAT_TIMEOUT=int(os.environ.get("HEARTBEAT_TIMEOUT", 180)),
        MAX_CONTENT_LENGTH=16384,
        SIMULATION=False,
        DEMO_MODE=os.environ.get("DEMO_MODE", "false").lower() == "true",
    )
    if config:
        application.config.update(config)
    if application.config["DATABASE_BACKEND"] not in ("sqlite", "postgresql"):
        raise ValueError("QUOTANODE_DB_BACKEND harus sqlite atau postgresql.")
    if repository is not None:
        application.config["INJECTED_REPOSITORY"] = repository
    elif repository_factory is not None:
        application.config["REPOSITORY_FACTORY"] = repository_factory
    else:
        application.config["REPOSITORY_FACTORY"] = _configured_repository_for_request

    @application.teardown_appcontext
    def close_owned_repository(error=None):
        instance = g.pop("reading_repository", None)
        owned = g.pop("reading_repository_owned", False)
        if owned and instance is not None:
            close = getattr(instance, "close", None)
            if close is not None:
                close()
            else:
                connection = getattr(instance, "_connection", None)
                if connection is not None:
                    connection.close()

    if not _defer_routes:
        application.register_blueprint(bp)
        application.add_url_rule("/", endpoint="index", view_func=index, methods=["GET"])

    @application.errorhandler(sqlite3.Error)
    def _database_error(error):
        application.logger.error("Operasi database gagal (%s).", type(error).__name__)
        return jsonify({"error": "Database tidak tersedia. Coba lagi nanti."}), 503

    @application.errorhandler(DatabaseFailure)
    def _repository_error(error):
        application.logger.error("Operasi repository gagal (%s).", error.kind.value)
        return jsonify({"error": "Database tidak tersedia. Coba lagi nanti."}), 503

    return application


def utc_now():
    return datetime.now(timezone.utc)


def migrate_database(connection):
    columns = connection.execute("PRAGMA table_info(readings)").fetchall()
    if not columns:
        connection.execute("""
            CREATE TABLE readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nodeId TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Offline' CHECK (status IN ('Online', 'Offline')),
                provider TEXT,
                quota REAL CHECK (quota IS NULL OR quota >= 0),
                signal REAL,
                expiredDate TEXT,
                received_at TEXT NOT NULL,
                heartbeat_at TEXT,
                quota_checked_at TEXT,
                quota_check_status TEXT NOT NULL DEFAULT 'unknown' CHECK (quota_check_status IN ('unknown', 'success', 'failed')),
                device_id TEXT,
                operator TEXT,
                temperature REAL,
                humidity REAL,
                quota_status TEXT NOT NULL DEFAULT 'unknown' CHECK (quota_status IN ('unknown', 'success', 'failed')),
                source TEXT NOT NULL DEFAULT 'hardware' CHECK (source IN ('hardware', 'simulation'))
            )
        """)
    else:
        existing = {row[1]: row[3] for row in columns}
        needs_rebuild = (
            "quota_checked_at" not in existing
            or any(existing.get(col) == 1 for col in ("provider", "quota", "expiredDate"))
        )
        if needs_rebuild:
            connection.execute("""
                CREATE TABLE readings_phase1 (
                    id INTEGER PRIMARY KEY,
                    nodeId TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'Offline' CHECK (status IN ('Online', 'Offline')),
                    provider TEXT,
                    quota REAL CHECK (quota IS NULL OR quota >= 0),
                    signal REAL,
                    expiredDate TEXT,
                    received_at TEXT NOT NULL,
                    heartbeat_at TEXT,
                    quota_checked_at TEXT,
                    quota_check_status TEXT NOT NULL DEFAULT 'unknown' CHECK (quota_check_status IN ('unknown', 'success', 'failed')),
                    device_id TEXT,
                    operator TEXT,
                    temperature REAL,
                    humidity REAL,
                    quota_status TEXT NOT NULL DEFAULT 'unknown' CHECK (quota_status IN ('unknown', 'success', 'failed')),
                    source TEXT NOT NULL DEFAULT 'hardware' CHECK (source IN ('hardware', 'simulation'))
                )
            """)
            dest_cols = [
                "id", "nodeId", "status", "provider", "quota", "signal", "expiredDate",
                "received_at", "heartbeat_at", "quota_checked_at", "quota_check_status",
                "device_id", "operator", "temperature", "humidity", "quota_status", "source",
            ]
            select_map = {
                "id": "id",
                "nodeId": "COALESCE(nodeId, device_id, 'NODE-001')" if "device_id" in existing else "nodeId",
                "status": "COALESCE(status, 'Offline')",
                "provider": "COALESCE(provider, operator)" if "operator" in existing else "provider",
                "quota": "quota",
                "signal": "signal",
                "expiredDate": "expiredDate",
                "received_at": "received_at",
                "heartbeat_at": "heartbeat_at" if "heartbeat_at" in existing else "NULL",
                "quota_checked_at": "quota_checked_at" if "quota_checked_at" in existing else "NULL",
                "quota_check_status": (
                    "COALESCE(quota_check_status, 'unknown')"
                    if "quota_check_status" in existing else "'unknown'"
                ),
                "device_id": "COALESCE(device_id, nodeId, 'NODE-001')" if "device_id" in existing else "nodeId",
                "operator": "COALESCE(operator, provider)" if "operator" in existing else "provider",
                "temperature": "temperature" if "temperature" in existing else "NULL",
                "humidity": "humidity" if "humidity" in existing else "NULL",
                "quota_status": (
                    "COALESCE(quota_status, quota_check_status, 'unknown')"
                    if "quota_status" in existing else (
                        "COALESCE(quota_check_status, 'unknown')" if "quota_check_status" in existing else "'unknown'"
                    )
                ),
                "source": "COALESCE(source, 'hardware')" if "source" in existing else "'hardware'",
            }
            dest_str = ", ".join(dest_cols)
            src_str = ", ".join(select_map[c] for c in dest_cols)
            connection.execute(f"INSERT INTO readings_phase1 ({dest_str}) SELECT {src_str} FROM readings")
            connection.execute("DROP TABLE readings")
            connection.execute("ALTER TABLE readings_phase1 RENAME TO readings")
        else:
            needed = [
                ("device_id", "TEXT"),
                ("operator", "TEXT"),
                ("temperature", "REAL"),
                ("humidity", "REAL"),
                ("quota_status", "TEXT NOT NULL DEFAULT 'unknown'"),
                ("source", "TEXT NOT NULL DEFAULT 'hardware'"),
            ]
            for col_name, col_def in needed:
                if col_name not in existing:
                    connection.execute(f"ALTER TABLE readings ADD COLUMN {col_name} {col_def}")
                    existing[col_name] = 0

            connection.execute("""
                UPDATE readings SET
                    device_id = COALESCE(device_id, nodeId, 'NODE-001'),
                    nodeId = COALESCE(nodeId, device_id, 'NODE-001'),
                    operator = COALESCE(operator, provider),
                    provider = COALESCE(provider, operator),
                    quota_status = COALESCE(quota_status, quota_check_status, 'unknown'),
                    quota_check_status = COALESCE(quota_check_status, quota_status, 'unknown'),
                    source = COALESCE(source, 'hardware')
                WHERE device_id IS NULL OR nodeId IS NULL OR operator IS NULL OR provider IS NULL
                   OR quota_status IS NULL OR quota_check_status IS NULL OR source IS NULL
            """)

    connection.execute("CREATE INDEX IF NOT EXISTS idx_readings_device_source ON readings(device_id, source, id DESC)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_readings_node_source ON readings(nodeId, source, id DESC)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_readings_hw_time ON readings(source, received_at DESC)")


@contextmanager
def database(write=False):
    try:
        path = Path(current_app.config["DATABASE"])
    except RuntimeError:
        path = Path(app.config["DATABASE"])
    target = str(path) if write else path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(target, uri=not write)) as connection:
        connection.row_factory = sqlite3.Row
        with connection:
            if write:
                if not connection.in_transaction:
                    connection.execute("BEGIN IMMEDIATE")
                migrate_database(connection)
            yield connection


def parse_quota(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val) if val >= 0 else None
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
        try:
            num = float(val)
            return num if num >= 0 else None
        except ValueError:
            pass
        match = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([a-zA-Z]+)?$", val)
        if match:
            num = float(match.group(1))
            unit = (match.group(2) or "").upper()
            if unit == "MB":
                return round(num / 1024, 2)
            elif unit == "KB":
                return round(num / (1024 * 1024), 4)
            return num
    return None


def get_hardware_status(connection):
    now = utc_now()
    timeout = current_app.config.get("HEARTBEAT_TIMEOUT", 180)
    has_table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'readings'"
    ).fetchone()
    if not has_table:
        return {
            "status": "no_data",
            "last_seen": None,
            "seconds_since_last_seen": None,
            "latest_reading": None,
        }

    row = connection.execute(
        "SELECT * FROM readings WHERE source = 'hardware' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row:
        return {
            "status": "no_data",
            "last_seen": None,
            "seconds_since_last_seen": None,
            "latest_reading": None,
        }

    row_dict = dict(row)
    last_time_str = row_dict.get("heartbeat_at") or row_dict.get("received_at")
    if not last_time_str:
        return {
            "status": "no_data",
            "last_seen": None,
            "seconds_since_last_seen": None,
            "latest_reading": row_dict,
        }

    try:
        last_dt = datetime.fromisoformat(last_time_str.replace("Z", "+00:00"))
        age = (now - last_dt).total_seconds()
        status = "online" if 0 <= age <= timeout else "offline"
        return {
            "status": status,
            "last_seen": last_time_str,
            "seconds_since_last_seen": max(0, int(age)),
            "latest_reading": row_dict,
        }
    except Exception:
        return {
            "status": "offline",
            "last_seen": last_time_str,
            "seconds_since_last_seen": None,
            "latest_reading": row_dict,
        }


def latest_reading(connection):
    columns = {row[1] for row in connection.execute("PRAGMA table_info(readings)").fetchall()}
    where_clause = "(nodeId = ? OR device_id = ?)" if "device_id" in columns else "nodeId = ?"
    params = (current_app.config["NODE_ID"], current_app.config["NODE_ID"]) if "device_id" in columns else (current_app.config["NODE_ID"],)
    row = connection.execute(
        f"SELECT * FROM readings WHERE {where_clause} ORDER BY id DESC LIMIT 1",
        params,
    ).fetchone()
    return dict(row) if row else None


def node_response(reading):
    now = utc_now()
    timeout = current_app.config.get("HEARTBEAT_TIMEOUT", 180)
    result = {
        "nodeId": current_app.config["NODE_ID"], "hasData": reading is not None,
        "status": "Unknown", "provider": None, "quota": None, "signal": None,
        "expiredDate": None, "received_at": None, "heartbeat_at": None,
        "quota_checked_at": None, "quota_check_status": "unknown",
        "server_time": now.isoformat().replace("+00:00", "Z"),
    }
    if reading:
        if isinstance(reading, Reading):
            values = {
                "nodeId": reading.nodeId or reading.device_id,
                "provider": reading.provider or reading.operator,
                "quota": reading.quota,
                "signal": reading.signal,
                "expiredDate": reading.expired_date,
                "received_at": api_timestamp(reading.received_at),
                "heartbeat_at": api_timestamp(reading.heartbeat_at),
                "quota_checked_at": api_timestamp(reading.quota_checked_at),
                "quota_check_status": reading.quota_check_status,
                "status": reading.status,
            }
            result.update({key: values[key] for key in result if key in values
                           and key not in {"hasData", "server_time", "nodeId", "status"}})
            result["nodeId"] = values["nodeId"] or result["nodeId"]
        else:
            result.update({key: reading[key] for key in result
                           if key in reading and key not in {"hasData", "server_time", "nodeId", "status"}})
        heartbeat = result["heartbeat_at"]
        result["status"] = "Offline"
        if heartbeat:
            if isinstance(heartbeat, datetime):
                heartbeat = api_timestamp(heartbeat)
            age = (now - datetime.fromisoformat(heartbeat.replace("Z", "+00:00"))).total_seconds()
            if 0 <= age <= timeout:
                result["status"] = "Online"
    return result


@bp.app_errorhandler(sqlite3.Error)
def database_error(error):
    current_app.logger.error("Operasi database gagal (%s).", type(error).__name__)
    return jsonify({"error": "Database tidak tersedia. Coba lagi nanti."}), 503


@bp.get("/")
def index():
    return render_template("index.html", simulation=current_app.config["SIMULATION"],
                           demo_mode=current_app.config["DEMO_MODE"] or current_app.config["SIMULATION"])


# =========================================================================
# REST API FASE 2: /api/data, /api/data/latest, /api/data/history, /api/status
# =========================================================================

@bp.post("/api/data")
def receive_data():
    token = os.environ.get("NODE_API_TOKEN", "").strip()
    if token:
        authorization = request.headers.get("Authorization", "")
        api_key = request.headers.get("X-API-Key", "")
        auth_ok = False
        if authorization and hmac.compare_digest(authorization.encode("utf-8"), f"Bearer {token}".encode("utf-8")):
            auth_ok = True
        elif api_key and hmac.compare_digest(api_key.encode("utf-8"), token.encode("utf-8")):
            auth_ok = True
        if not auth_ok:
            return jsonify({"error": "Autentikasi gagal."}), 401

    if not request.is_json:
        return jsonify({"error": "Gunakan Content-Type application/json."}), 415

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Payload JSON tidak valid."}), 400

    device_id = payload.get("device_id") or payload.get("nodeId")
    if not device_id or not isinstance(device_id, str) or not device_id.strip() or len(device_id) > 64:
        return jsonify({"error": "device_id harus berupa string 1–64 karakter."}), 400
    device_id = device_id.strip()

    source = payload.get("source", "hardware")
    if source not in ("hardware", "simulation"):
        return jsonify({"error": "source harus 'hardware' atau 'simulation'."}), 400

    temperature = payload.get("temperature")
    if temperature is not None:
        if type(temperature) not in (int, float) or not -50.0 <= temperature <= 100.0:
            return jsonify({"error": "temperature harus angka dalam rentang -50 hingga 100 atau null."}), 400
        temperature = float(temperature)

    humidity = payload.get("humidity")
    if humidity is not None:
        if type(humidity) not in (int, float) or not 0.0 <= humidity <= 100.0:
            return jsonify({"error": "humidity harus angka dalam rentang 0 hingga 100 atau null."}), 400
        humidity = float(humidity)

    operator = payload.get("operator") or payload.get("provider")
    if operator is not None:
        if not isinstance(operator, str) or not operator.strip() or len(operator) > 128:
            return jsonify({"error": "operator harus string 1–128 karakter atau null."}), 400
        operator = operator.strip()

    signal = payload.get("signal")
    if signal is not None:
        if type(signal) not in (int, float) or not -float_info.max <= signal <= float_info.max:
            return jsonify({"error": "signal harus angka terbatas atau null."}), 400
        signal = float(signal)

    raw_quota_status = payload.get("quota_status") or payload.get("quotaCheck") or payload.get("quota_check_status") or "unknown"
    if raw_quota_status not in ("success", "failed", "unknown"):
        return jsonify({"error": "quota_status harus success, failed, atau unknown."}), 400
    quota_status = raw_quota_status

    raw_quota = payload.get("quota")
    if quota_status == "failed":
        # Data USSD yang gagal dibaca tidak boleh dianggap sebagai kuota nol.
        quota = None
    elif quota_status == "success":
        quota = parse_quota(raw_quota)
        if quota is None:
            return jsonify({"error": "Cek kuota success memerlukan nilai quota yang valid (angka >= 0)."}), 400
    else:
        quota = parse_quota(raw_quota)

    expired_date = payload.get("expired_date") or payload.get("expiredDate")
    if expired_date is not None:
        if not isinstance(expired_date, str) or not expired_date.strip() or len(expired_date) > 128:
            return jsonify({"error": "expired_date harus string 1–128 karakter atau null."}), 400
        expired_date = expired_date.strip()

    now = utc_now()
    if current_app.config["DATABASE_BACKEND"] == "postgresql":
        reading = get_repository().record_reading(Reading(
            device_id=device_id, nodeId=device_id, source=source, operator=operator, provider=operator,
            temperature=temperature, humidity=humidity, signal=signal, quota=quota,
            quota_status=quota_status, quota_check_status=quota_status, expired_date=expired_date,
            received_at=now, heartbeat_at=now, quota_checked_at=now if quota_status == "success" else None,
            status="Online",
        ))
        inserted_id = reading.id
        quota = reading.quota
        expired_date = reading.expired_date
        received_at = api_timestamp(reading.received_at)
        quota_checked_at = api_timestamp(reading.quota_checked_at)
    else:
        received_at = api_timestamp(now)
        quota_checked_at = received_at if quota_status == "success" else None
        with database(write=True) as connection:
            previous = connection.execute(
                '''SELECT quota, quota_checked_at, "expiredDate" FROM readings
                   WHERE (device_id = ? OR "nodeId" = ?) AND source = ?
                   ORDER BY id DESC LIMIT 1''',
                (device_id, device_id, source),
            ).fetchone()
            if quota_status != "success" and previous and previous["quota_checked_at"]:
                quota_checked_at = previous["quota_checked_at"]
                if quota_status == "unknown" and quota is None:
                    quota = previous["quota"]
                if expired_date is None:
                    expired_date = previous["expiredDate"]

            cursor = connection.execute(
                '''INSERT INTO readings (
                       device_id, "nodeId", source, operator, provider, signal,
                       temperature, humidity, quota, quota_status, quota_check_status,
                       "expiredDate", received_at, heartbeat_at, quota_checked_at, status
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (device_id, device_id, source, operator, operator, signal,
                 temperature, humidity, quota, quota_status, quota_status, expired_date,
                 received_at, received_at, quota_checked_at, "Online"),
            )
            inserted_id = cursor.lastrowid

    return jsonify({
        "status": "success",
        "message": "Data berhasil disimpan.",
        "data": {
            "id": inserted_id,
            "device_id": device_id,
            "temperature": temperature,
            "humidity": humidity,
            "operator": operator,
            "signal": signal,
            "quota": quota,
            "quota_status": quota_status,
            "expired_date": expired_date,
            "source": source,
            "received_at": received_at,
            "quota_checked_at": quota_checked_at,
        }
    }), 201


@bp.get("/api/data/latest")
def get_data_latest():
    source = request.args.get("source", "hardware")
    device_id = request.args.get("device_id")
    if source not in ("hardware", "simulation", "all"):
        return jsonify({"error": "source harus 'hardware', 'simulation', atau 'all'."}), 400

    repository = get_repository()
    now_dt = utc_now()
    now = now_dt.isoformat().replace("+00:00", "Z")
    snapshot = repository.get_hardware_status_snapshot()
    observed = observe_hardware_status(
        snapshot, now_dt, current_app.config.get("HEARTBEAT_TIMEOUT", 180)
    )
    hw_status = {"status": observed.status.value, "last_seen": api_timestamp(observed.last_seen),
                 "seconds_since_last_seen": observed.seconds_since_last_seen}
    if source == "hardware" and not device_id:
        reading = snapshot.latest_reading
    elif source == "hardware":
        reading = repository.get_latest_reading("hardware", device_id)
    else:
        reading = repository.get_latest_reading(source, device_id)

    if not reading:
        response = jsonify({
            "has_data": False,
            "device_id": device_id or current_app.config["NODE_ID"],
            "temperature": None,
            "humidity": None,
            "operator": None,
            "signal": None,
            "quota": None,
            "quota_status": "unknown",
            "expired_date": None,
            "source": source if source != "all" else "hardware",
            "received_at": None,
            "quota_checked_at": None,
            "device_status": hw_status["status"],
            "server_time": now,
        })
    else:
        values = ({**reading.__dict__, "expiredDate": reading.expired_date,
                   "received_at": api_timestamp(reading.received_at),
                   "quota_checked_at": api_timestamp(reading.quota_checked_at)}
                  if isinstance(reading, Reading) else reading)
        response = jsonify({
            "has_data": True,
            "device_id": values.get("device_id") or values.get("nodeId"),
            "temperature": values.get("temperature"),
            "humidity": values.get("humidity"),
            "operator": values.get("operator") or values.get("provider"),
            "signal": values.get("signal"),
            "quota": values.get("quota"),
            "quota_status": values.get("quota_status") or values.get("quota_check_status") or "unknown",
            "expired_date": values.get("expiredDate"),
            "source": values.get("source", "hardware"),
            "received_at": values.get("received_at"),
            "quota_checked_at": values.get("quota_checked_at"),
            "device_status": hw_status["status"],
            "server_time": now,
        })

    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/api/data/history")
def get_data_history():
    source = request.args.get("source", "hardware")
    device_id = request.args.get("device_id")
    if source not in ("hardware", "simulation", "all"):
        return jsonify({"error": "source harus 'hardware', 'simulation', atau 'all'."}), 400

    limits = request.args.getlist("limit")
    raw_limit = limits[0] if limits else "10"
    if len(limits) > 1 or not raw_limit.isascii() or not raw_limit.isdecimal() or len(raw_limit) > 3:
        return jsonify({"error": "limit harus bilangan bulat 1–100."}), 400
    limit = int(raw_limit)
    if not 1 <= limit <= 100:
        return jsonify({"error": "limit harus bilangan bulat 1–100."}), 400

    now = utc_now().isoformat().replace("+00:00", "Z")
    rows = get_repository().list_readings(source, device_id or None, limit)
    readings = []
    for row in rows:
        if isinstance(row, Reading):
            values = {**row.__dict__, "expiredDate": row.expired_date}
            values["received_at"] = api_timestamp(row.received_at)
            values["quota_checked_at"] = api_timestamp(row.quota_checked_at)
        else:
            values = dict(row)
        readings.append({
            "id": values["id"],
            "device_id": values.get("device_id") or values.get("nodeId"),
            "temperature": values.get("temperature"),
            "humidity": values.get("humidity"),
            "operator": values.get("operator") or values.get("provider"),
            "signal": values.get("signal"),
            "quota": None if (values.get("quota_status") or values.get("quota_check_status")) == "failed" else values.get("quota"),
            "quota_status": values.get("quota_status") or values.get("quota_check_status") or "unknown",
            "expired_date": values.get("expiredDate"),
            "source": values.get("source", "hardware"),
            "received_at": values.get("received_at"),
            "quota_checked_at": values.get("quota_checked_at"),
        })

    response = jsonify({
        "device_id": device_id or current_app.config["NODE_ID"],
        "source": source,
        "limit": limit,
        "count": len(readings),
        "readings": readings,
        "server_time": now,
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/api/status")
def get_system_status():
    repository = get_repository()
    now_dt = utc_now()
    snapshot = repository.get_hardware_status_snapshot()
    observation = observe_hardware_status(
        snapshot, now_dt, current_app.config.get("HEARTBEAT_TIMEOUT", 180)
    )
    sim_count, sim_last_seen = repository.get_simulation_summary()
    latest = snapshot.latest_reading
    now = now_dt.isoformat().replace("+00:00", "Z")
    response = jsonify({
        "backend_status": "running",
        "server_time": now,
        "heartbeat_timeout_seconds": current_app.config.get("HEARTBEAT_TIMEOUT", 180),
        "device": {
            "device_id": (latest.device_id or latest.nodeId if latest else None) or current_app.config["NODE_ID"],
            "status": observation.status.value,
            "last_seen": api_timestamp(observation.last_seen),
            "seconds_since_last_seen": observation.seconds_since_last_seen,
        },
        "simulation": {
            "count": sim_count,
            "last_seen": api_timestamp(sim_last_seen),
        }
    })
    response.headers["Cache-Control"] = "no-store"
    return response


# =========================================================================
# BACKWARD COMPATIBILITY: /api/node/latest, /api/node/history, /api/node/update
# =========================================================================

@bp.get("/api/node/latest")
def latest_node():
    reading = get_repository().get_legacy_latest_reading(current_app.config["NODE_ID"])
    response = jsonify(node_response(reading))
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/api/node/history")
def node_history():
    limits = request.args.getlist("limit")
    raw_limit = limits[0] if limits else "10"
    if len(limits) > 1 or not raw_limit.isascii() or not raw_limit.isdecimal() or len(raw_limit) > 3:
        return jsonify({"error": "limit harus bilangan bulat 1–100."}), 400
    limit = int(raw_limit)
    if not 1 <= limit <= 100:
        return jsonify({"error": "limit harus bilangan bulat 1–100."}), 400
    readings = []
    for row in get_repository().list_legacy_readings(current_app.config["NODE_ID"], limit):
        reading = node_response(row)
        reading["status_at_observation"] = row.status if isinstance(row, Reading) else row["status"]
        del reading["status"]
        del reading["server_time"]
        readings.append(reading)
    response = jsonify(nodeId=current_app.config["NODE_ID"], readings=readings,
                       server_time=utc_now().isoformat().replace("+00:00", "Z"))
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/api/node/update")
def update_node():
    token = os.environ.get("NODE_API_TOKEN", "")
    if not token.strip():
        return jsonify({"error": "Penerimaan data belum dikonfigurasi."}), 503
    authorization = request.headers.get("Authorization", "")
    if not hmac.compare_digest(authorization.encode("utf-8"), ("Bearer " + token).encode("utf-8")):
        return jsonify({"error": "Autentikasi gagal."}), 401
    if not request.is_json:
        return jsonify({"error": "Gunakan Content-Type application/json."}), 415
    data = request.get_json(silent=True)
    allowed = {"nodeId", "provider", "signal", "quotaCheck", "quota", "expiredDate"}
    if not isinstance(data, dict) or "nodeId" not in data or set(data) - allowed:
        return jsonify({"error": "Field JSON tidak valid."}), 400
    if data["nodeId"] != current_app.config["NODE_ID"]:
        return jsonify({"error": "nodeId tidak sesuai konfigurasi."}), 400
    check = data.get("quotaCheck")
    if "quotaCheck" in data and check not in ("success", "failed"):
        return jsonify({"error": "quotaCheck harus success atau failed."}), 400
    if check == "success":
        quota = data.get("quota")
        if type(quota) not in (int, float) or not 0 <= quota <= float_info.max or "expiredDate" not in data:
            return jsonify({"error": "Cek sukses memerlukan quota terbatas >= 0 dan expiredDate."}), 400
    elif "quota" in data or "expiredDate" in data:
        return jsonify({"error": "quota dan expiredDate hanya untuk cek sukses."}), 400
    for field in ("provider", "expiredDate"):
        value = data.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 128):
            return jsonify({"error": f"{field} harus teks 1–128 karakter atau null."}), 400
    signal = data.get("signal")
    if signal is not None and (type(signal) not in (int, float) or not -float_info.max <= signal <= float_info.max):
        return jsonify({"error": "signal harus angka terbatas atau null."}), 400
    now = utc_now()
    reading = get_repository().record_legacy_heartbeat(current_app.config["NODE_ID"], {
        **{field: data[field] for field in ("provider", "signal") if field in data},
        **({"quotaCheck": check} if check else {}),
        **({"quota": float(data["quota"]), "expiredDate": data["expiredDate"]} if check == "success" else {}),
        "received_at": now,
    })
    return jsonify(node_response(reading))


app = create_app()


if __name__ == "__main__":
    host = os.environ.get("FLASK_HOST", "127.0.0.1")
    port = int(os.environ.get("FLASK_PORT", 5000))
    app.run(host=host, port=port, debug=False)
