"""Explicit PostgreSQL schema migration runner; never imported by app.py."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote_to_bytes, urlsplit

MIGRATION_VERSION = "V001"
MIGRATION_FILE = Path(__file__).resolve().parent / "migrations" / "V001.sql"
# Dedicated two-int advisory-lock namespace; runtime device locks must use another namespace.
MIGRATION_LOCK_NAMESPACE = 1_381_255_249
MIGRATION_LOCK_KEY = 1
EXPECTED_DATABASE = "neondb"
EXPECTED_ROLE = "neondb_owner"
EXPECTED_PORT = 5432
CONNECT_TIMEOUT_SECONDS = 10
MAX_CONNECT_TIMEOUT_SECONDS = 30
# Migration target is Direct only; runtime app target remains separate and currently SQLite.
MIGRATION_ENDPOINT_KIND = "direct"
RUNTIME_ENDPOINT_KIND = "pooled"
# Deliberately unset until exact Direct endpoint hostname is independently approved.
TRUSTED_DIRECT_HOST = ""
ALLOWED_URI_PARAMETERS = {"sslmode", "channel_binding"}
# Reject libpq environment and service-file discovery until connector isolation is reviewed.
LIBPQ_ENV_VARS = frozenset({
    "PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD",
    "PGPASSFILE", "PGSERVICE", "PGSERVICEFILE", "PGSSLMODE", "PGSSLROOTCERT",
    "PGSSLCRL", "PGSSLCRLDIR", "PGSSLCERT", "PGSSLKEY", "PGSSLMINPROTOCOLVERSION",
    "PGSSLMAXPROTOCOLVERSION", "PGGSSENCMODE", "PGREQUIRESSL", "PGCHANNELBINDING",
    "PGOPTIONS", "PGAPPNAME", "PGCONNECT_TIMEOUT", "PGTARGETSESSIONATTRS",
    "PGLOADBALANCEHOSTS", "PGCLIENTENCODING", "PGKRBSRVNAME", "PGREQUIREAUTH",
})


@dataclass(frozen=True)
class ConnectionOptions:
    """Non-secret policy options. sslrootcert is intentionally unresolved, not runtime-ready."""
    host: str
    port: int
    dbname: str
    user: str
    sslmode: str = "verify-full"
    channel_binding: str = "require"
    sslrootcert: str = "system"  # Placeholder only; no CA/runtime verification has approved it.
    connect_timeout: int = CONNECT_TIMEOUT_SECONDS


def validate_connection_policy(
    *, host: str, trusted_host: str, port: int, sslmode: str,
    sslrootcert: str, connect_timeout: int,
) -> ConnectionOptions:
    """Offline policy validator; rejects unresolved CA configuration and pooled migration hosts."""
    try:
        canonical_host = _canonical_dns_name(host)
        approved_host = _canonical_dns_name(trusted_host)
        if not approved_host or canonical_host != approved_host or "-pooler" in canonical_host:
            raise ValueError
        if _validated_port(port) != EXPECTED_PORT or sslmode != "verify-full":
            raise ValueError
        if not sslrootcert or sslrootcert == "system":
            raise ValueError
        if not 1 <= connect_timeout <= MAX_CONNECT_TIMEOUT_SECONDS:
            raise ValueError
        return ConnectionOptions(
            host=canonical_host, port=EXPECTED_PORT, dbname=EXPECTED_DATABASE,
            user=EXPECTED_ROLE, sslmode=sslmode, channel_binding="require",
            sslrootcert=sslrootcert, connect_timeout=connect_timeout,
        )
    except (ValueError, UnicodeError, TypeError, AttributeError, OverflowError):
        raise MigrationError("Database target configuration rejected.") from None


@dataclass(frozen=True, repr=False)
class DatabaseCredential:
    _password: str = field(repr=False)

    def __repr__(self) -> str:
        return "DatabaseCredential(<redacted>)"


def _decode_component(value: str, *, forbidden: str) -> str:
    if re.search(r"%(?![0-9A-Fa-f]{2})", value):
        raise ValueError
    # Raw credentials permit only URI unreserved bytes; encoded printable ASCII is explicit.
    if any(char not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~%" for char in value):
        raise ValueError
    decoded = unquote_to_bytes(value).decode("utf-8", errors="strict")
    unreserved = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
    if any(char not in unreserved for char in decoded):
        raise ValueError
    return decoded


def _validated_port(port: int) -> int:
    if not 1 <= port <= 65535:
        raise ValueError
    return port


def _canonical_dns_name(host: str) -> str:
    if not host or host.endswith(".") or any(char in host for char in "%[]:,\\"):
        raise ValueError
    ascii_host = host.encode("idna").decode("ascii").lower()
    if len(ascii_host) > 253:
        raise ValueError
    labels = ascii_host.split(".")
    if any(not label or len(label) > 63 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) for label in labels):
        raise ValueError
    if re.fullmatch(r"[0-9.]+", ascii_host):
        raise ValueError
    return ascii_host


def _parse_database_url(database_url: str, *, trusted_host: str) -> tuple[ConnectionOptions, DatabaseCredential]:
    """Parse one narrow PostgreSQL URI grammar; never include input in diagnostics."""
    try:
        if not isinstance(database_url, str) or not database_url or not trusted_host:
            raise ValueError
        if any(name.upper() in LIBPQ_ENV_VARS for name in os.environ):
            raise ValueError
        if any(ord(char) < 33 or ord(char) == 127 for char in database_url) or "\\" in database_url or "#" in database_url:
            raise ValueError
        match = re.fullmatch(r"(postgres|postgresql)://([^/?#\\]+)(/[^?#\\]*)\?([^#\\]+)", database_url)
        if not match:
            raise ValueError
        authority, path, query = match.group(2), match.group(3), match.group(4)
        if authority.count("@") != 1 or "," in authority or "[" in authority or "]" in authority:
            raise ValueError
        userinfo, hostport = authority.rsplit("@", 1)
        if userinfo.count(":") != 1 or hostport.count(":") != 1:
            raise ValueError
        raw_user, raw_password = userinfo.split(":", 1)
        raw_host, raw_port = hostport.rsplit(":", 1)
        if not raw_user or not raw_password or not raw_port.isascii() or not raw_port.isdigit():
            raise ValueError
        host = _canonical_dns_name(raw_host)
        trusted = _canonical_dns_name(trusted_host)
        port = _validated_port(int(raw_port))
        if host != trusted or "-pooler" in host or port != EXPECTED_PORT:
            raise ValueError
        if path.count("/") != 1:
            raise ValueError
        username = _decode_component(raw_user, forbidden="@:/?#[]")
        password = _decode_component(raw_password, forbidden="@:/?#[]")
        database = _decode_component(path[1:], forbidden="/\\?#[]")
        if database != EXPECTED_DATABASE or username != EXPECTED_ROLE:
            raise ValueError
        if ";" in query:
            raise ValueError
        raw_items = query.split("&")
        if any(not item or item.count("=") != 1 for item in raw_items):
            raise ValueError
        pairs = []
        for item in raw_items:
            raw_key, raw_value = item.split("=", 1)
            key = _decode_component(raw_key, forbidden="&=;/?#[]").lower()
            value = _decode_component(raw_value, forbidden="&=;/?#[]")
            if not key or not value:
                raise ValueError
            pairs.append((key, value))
        keys = [key for key, _ in pairs]
        if len(keys) != len(set(keys)) or set(keys) != {"sslmode", "channel_binding"}:
            raise ValueError
        params = dict(pairs)
        if params["sslmode"] != "verify-full" or params["channel_binding"] != "require":
            raise ValueError
        options = ConnectionOptions(
            host=host, port=EXPECTED_PORT, dbname=database, user=username,
            sslmode=params["sslmode"], channel_binding=params["channel_binding"],
            sslrootcert="system", connect_timeout=CONNECT_TIMEOUT_SECONDS,
        )
        return options, DatabaseCredential(password)
    except (ValueError, UnicodeError, TypeError, AttributeError, OverflowError):
        raise MigrationError("Database target configuration rejected.") from None


def parse_database_url(database_url: str, *, trusted_host: str = TRUSTED_DIRECT_HOST) -> ConnectionOptions:
    """Return non-secret options only; empty approved-host allowlist rejects."""
    return _parse_database_url(database_url, trusted_host=trusted_host)[0]


def _credential_from_database_url(database_url: str, *, trusted_host: str = TRUSTED_DIRECT_HOST) -> DatabaseCredential:
    """Return credential separately; repr is redacted, but Python cannot guarantee zeroization."""
    return _parse_database_url(database_url, trusted_host=trusted_host)[1]


class MigrationError(RuntimeError):
    """Safe, non-secret migration failure."""


def migration_checksum(path: Path = MIGRATION_FILE) -> str:
    """SHA-256 exact UTF-8 bytes; LF only, with no BOM or line-ending normalization."""
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf") or b"\r" in raw:
        raise MigrationError("Migration file must be UTF-8 without BOM and use LF line endings.")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        raise MigrationError("Migration file is not valid UTF-8.") from None
    return hashlib.sha256(raw).hexdigest()


def _schema_relations(cur) -> list[tuple[str, str]]:
    cur.execute(
        """SELECT c.relname, c.relkind
           FROM pg_catalog.pg_class c
           JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
           WHERE n.nspname = current_schema()
             AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
           ORDER BY c.relname"""
    )
    return cur.fetchall()


def _schema_is_empty(cur) -> bool:
    return not _schema_relations(cur)


def _schema_migrations_exists(cur) -> bool:
    cur.execute("SELECT to_regclass(current_schema() || '.schema_migrations')")
    return cur.fetchone()[0] is not None


def _verify_migration_table(cur) -> None:
    cur.execute(
        """SELECT column_name, ordinal_position, data_type, is_nullable, column_default
           FROM information_schema.columns
           WHERE table_schema = current_schema() AND table_name = 'schema_migrations'
           ORDER BY ordinal_position"""
    )
    expected = [
        ("version", "text", "NO"),
        ("checksum", "text", "NO"),
        ("applied_at", "timestamp with time zone", "NO"),
    ]
    actual = [(r[0], r[2], r[3]) for r in cur.fetchall()]
    if actual != expected:
        raise MigrationError("Migration metadata schema mismatch.")
    cur.execute(
        """SELECT indexdef FROM pg_catalog.pg_indexes
           WHERE schemaname = current_schema() AND tablename = 'schema_migrations'
             AND indexname = 'schema_migrations_pkey'"""
    )
    row = cur.fetchone()
    if row is None or "primary key (version)" not in row[0].lower():
        raise MigrationError("Migration metadata primary key mismatch.")
    cur.execute(
        """SELECT column_default FROM information_schema.columns
           WHERE table_schema = current_schema() AND table_name = 'schema_migrations'
             AND column_name = 'applied_at'"""
    )
    row = cur.fetchone()
    if row is None or not row[0] or "current_timestamp" not in row[0].lower():
        raise MigrationError("Migration metadata default mismatch.")


def _verify_v001(cur) -> None:
    """Verify V001 schema properties; stop on drift rather than repairing it."""
    cur.execute(
        """SELECT column_name, ordinal_position, data_type, is_nullable, column_default,
                  is_identity, identity_generation
           FROM information_schema.columns
           WHERE table_schema = current_schema() AND table_name = 'readings'
           ORDER BY ordinal_position"""
    )
    expected = [
        ("id", "bigint", "NO", "YES", "BY DEFAULT"),
        ("nodeId", "text", "NO", "NO", None),
        ("status", "text", "NO", "NO", None),
        ("provider", "text", "YES", "NO", None),
        ("quota", "double precision", "YES", "NO", None),
        ("signal", "double precision", "YES", "NO", None),
        ("expiredDate", "text", "YES", "NO", None),
        ("received_at", "timestamp with time zone", "NO", "NO", None),
        ("heartbeat_at", "timestamp with time zone", "YES", "NO", None),
        ("quota_checked_at", "timestamp with time zone", "YES", "NO", None),
        ("quota_check_status", "text", "NO", "NO", None),
        ("device_id", "text", "YES", "NO", None),
        ("operator", "text", "YES", "NO", None),
        ("temperature", "double precision", "YES", "NO", None),
        ("humidity", "double precision", "YES", "NO", None),
        ("quota_status", "text", "NO", "NO", None),
        ("source", "text", "NO", "NO", None),
    ]
    columns = cur.fetchall()
    actual = [(r[0], r[2], r[3], r[5], r[6]) for r in columns]
    if actual != expected:
        raise MigrationError("V001 schema mismatch: readings columns differ.")
    expected_defaults = {
        "status": "'Offline'::text",
        "quota_check_status": "'unknown'::text",
        "quota_status": "'unknown'::text",
        "source": "'hardware'::text",
    }
    for row in columns:
        name, default = row[0], row[4]
        if default != expected_defaults.get(name):
            raise MigrationError(f"V001 schema mismatch: default for {name} differs.")

    cur.execute(
        """SELECT conname, contype, pg_get_constraintdef(oid)
           FROM pg_catalog.pg_constraint
           WHERE conrelid = 'readings'::regclass"""
    )
    constraints = {name: (kind, definition) for name, kind, definition in cur.fetchall()}
    primary = constraints.get("readings_pkey")
    if primary is None or primary[0] != "p" or primary[1].lower() != "primary key (id)":
        raise MigrationError("V001 schema mismatch: primary key differs.")
    expected_check_values = {
        "readings_status_check": ("online", "offline"),
        "readings_quota_check": ("quota is null", "quota >=", "0"),
        "readings_quota_check_status_check": ("quota_check_status", "unknown", "success", "failed"),
        "readings_quota_status_check": ("quota_status", "unknown", "success", "failed"),
        "readings_source_check": ("source", "hardware", "simulation"),
    }
    if set(name for name, (kind, _) in constraints.items() if kind == "c") != set(expected_check_values):
        raise MigrationError("V001 schema mismatch: CHECK constraints differ.")
    for name, fragments in expected_check_values.items():
        item = constraints.get(name)
        if item is None or item[0] != "c":
            raise MigrationError(f"V001 schema mismatch: CHECK {name} is missing.")
        definition = item[1].lower().replace('"', "")
        if not all(fragment in definition for fragment in fragments):
            raise MigrationError(f"V001 schema mismatch: CHECK {name} differs.")
        if name in {"readings_quota_check_status_check", "readings_quota_status_check"}:
            if "any" not in definition or definition.count("'::text") < 3:
                raise MigrationError(f"V001 schema mismatch: CHECK {name} differs.")
        if name == "readings_status_check" and "any" not in definition:
            raise MigrationError(f"V001 schema mismatch: CHECK {name} differs.")

    cur.execute(
        """SELECT indexname, indexdef FROM pg_catalog.pg_indexes
           WHERE schemaname = current_schema() AND tablename = 'readings'"""
    )
    indexes = {name: definition.lower() for name, definition in cur.fetchall()}
    expected_indexes = {
        "idx_readings_device_source": "(device_id, source, id desc)",
        "idx_readings_node_source": '("nodeid", source, id desc)',
        "idx_readings_hw_time": "(source, received_at desc)",
    }
    expected_names = set(expected_indexes) | {"readings_pkey"}
    if set(indexes) != expected_names:
        raise MigrationError("V001 schema mismatch: readings indexes differ.")
    for name, fragment in expected_indexes.items():
        if fragment not in indexes[name]:
            raise MigrationError(f"V001 schema mismatch: index {name} differs.")


def _fresh_install_allowed(cur) -> bool:
    relations = _schema_relations(cur)
    if not _schema_migrations_exists(cur):
        return not relations
    _verify_migration_table(cur)
    cur.execute("SELECT COUNT(*) FROM schema_migrations")
    return cur.fetchone()[0] == 0 and relations == [("schema_migrations", "r")]




def _authorize_target() -> None:
    """No target authorization is approved; runner remains disabled."""
    raise MigrationError("Target authorization is unavailable; connection refused.")


def run_migration() -> str:
    """Run V001 only after an internal trusted target authorization is available."""
    _authorize_target()
    raise AssertionError("Unreachable: authorization gate must refuse until implemented.")


def _split_sql(sql: str) -> list[str]:
    # V001 contains only simple DDL statements and no procedural bodies or embedded semicolons.
    return [statement.strip() for statement in sql.split(";") if statement.strip()]


def _statements_for_existing_metadata(sql: str) -> list[str]:
    statements = _split_sql(sql)
    if not statements or not statements[0].lower().startswith("create table schema_migrations"):
        raise MigrationError("V001 metadata declaration is missing or reordered.")
    return statements[1:]


def main() -> int:
    parser = argparse.ArgumentParser(description="Explicit QuotaNode PostgreSQL schema migration")
    parser.parse_args()
    try:
        run_migration()
    except MigrationError as exc:
        raise SystemExit(str(exc)) from None
    raise SystemExit("Migration did not complete.")


if __name__ == "__main__":
    raise SystemExit(main())
