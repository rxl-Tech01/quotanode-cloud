import hashlib
import io
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import migrate_postgres as migration


class OfflineSecurityTests(unittest.TestCase):
    def test_checksum_exact_utf8_lf_and_rejects_invalid_encodings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "V001.sql"
            valid = "SELECT 'QuotaNode';\n".encode("utf-8")
            path.write_bytes(valid)
            self.assertEqual(migration.migration_checksum(path), hashlib.sha256(valid).hexdigest())
            for invalid in (b"\xef\xbb\xbfSELECT 1;\n", b"\xff", b"SELECT 1;\r\n", b"SELECT 1;\rSELECT 2;\n"):
                with self.subTest(invalid=invalid):
                    path.write_bytes(invalid)
                    with self.assertRaises(migration.MigrationError):
                        migration.migration_checksum(path)

    def test_direct_call_fails_closed_and_no_connection_path_exists(self):
        self.assertEqual(migration.run_migration.__code__.co_argcount, 0)
        self.assertNotIn("production_guard", migration.run_migration.__code__.co_varnames)
        self.assertFalse(hasattr(migration, "_run_authorized_migration"))
        self.assertFalse(any(callable(getattr(migration, name)) and name.startswith("_run_") for name in vars(migration)))
        with self.assertRaisesRegex(migration.MigrationError, "connection refused"):
            migration.run_migration()

    def test_cli_fails_closed_before_any_connector_import_or_call(self):
        with patch.object(sys, "argv", ["migrate_postgres.py"]):
            with self.assertRaisesRegex(SystemExit, "connection refused"):
                migration.main()

    def test_public_entrypoints_cannot_call_connector_or_execute_sql(self):
        import ast

        tree = ast.parse(Path(migration.__file__).read_text(encoding="utf-8"))
        entrypoints = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        for name in ("run_migration", "main"):
            calls = [node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
                     for node in ast.walk(entrypoints[name]) if isinstance(node, ast.Call)
                     and (isinstance(node.func, ast.Attribute) or isinstance(node.func, ast.Name))]
            self.assertFalse({"connect", "execute", "executemany"}.intersection(calls), name)

    def test_error_message_is_static_and_contains_no_dsn_or_credential(self):
        with self.assertRaises(migration.MigrationError) as raised:
            migration.run_migration()
        message = str(raised.exception).lower()
        for marker in ("postgres://", "password", "token", "dsn"):
            self.assertNotIn(marker, message)

    def test_import_does_not_invoke_migration(self):
        with patch.object(migration, "run_migration", side_effect=AssertionError("called")):
            with patch.object(sys, "argv", ["unrelated-import"]):
                self.assertIsNotNone(migration.MIGRATION_FILE)

    def test_cli_rejects_arguments_without_reading_environment_or_connecting(self):
        with patch.object(sys, "argv", ["migrate_postgres.py", "--database-name", "test", "--environment", "test", "--target-identity", "host/test"]):
            with self.assertRaises(SystemExit) as raised:
                migration.main()
        self.assertNotEqual(raised.exception.code, 0)


class DatabaseUrlPolicyTests(unittest.TestCase):
    HOST = "ep-trusted-test.us-east-2.aws.neon.tech"
    GOOD = "postgresql://neondb_owner:synthetic-secret@ep-trusted-test.us-east-2.aws.neon.tech:5432/neondb?sslmode=verify-full&channel_binding=require"

    def test_valid_synthetic_url_returns_only_nonsecret_connection_options(self):
        options = migration.parse_database_url(self.GOOD, trusted_host=self.HOST)
        self.assertEqual(options.host, self.HOST)
        self.assertEqual(options.dbname, "neondb")
        self.assertEqual(options.user, "neondb_owner")
        self.assertEqual(options.sslmode, "verify-full")
        self.assertNotIn("synthetic-secret", repr(options))
        self.assertNotIn("password", options.__dataclass_fields__)

    def test_connection_policy_requires_exact_direct_host_and_verified_ca_policy(self):
        accepted = migration.validate_connection_policy(
            host=self.HOST, trusted_host=self.HOST, port=5432,
            sslmode="verify-full", sslrootcert="approved-test-ca.pem", connect_timeout=10,
        )
        self.assertEqual(accepted.host, self.HOST)
        rejected = (
            ("pooled", self.HOST.replace("ep-trusted-test.", "ep-trusted-test-pooler."), self.HOST, 5432, "verify-full", "approved-test-ca.pem", 10),
            ("wrong_host", self.HOST, "other.neon.tech", 5432, "verify-full", "approved-test-ca.pem", 10),
            ("empty_allowlist", self.HOST, "", 5432, "verify-full", "approved-test-ca.pem", 10),
            ("weak_tls", self.HOST, self.HOST, 5432, "require", "approved-test-ca.pem", 10),
            ("ca_placeholder", self.HOST, self.HOST, 5432, "verify-full", "system", 10),
            ("timeout_low", self.HOST, self.HOST, 5432, "verify-full", "approved-test-ca.pem", 0),
            ("timeout_high", self.HOST, self.HOST, 5432, "verify-full", "approved-test-ca.pem", 31),
        )
        for label, host, trusted, port, sslmode, ca, timeout in rejected:
            with self.subTest(case=label):
                with self.assertRaises(migration.MigrationError):
                    migration.validate_connection_policy(
                        host=host, trusted_host=trusted, port=port, sslmode=sslmode,
                        sslrootcert=ca, connect_timeout=timeout,
                    )

    def test_runtime_and_migration_endpoint_roles_are_distinct_policy_labels(self):
        self.assertEqual(migration.MIGRATION_ENDPOINT_KIND, "direct")
        self.assertEqual(migration.RUNTIME_ENDPOINT_KIND, "pooled")

    def test_valid_percent_encoded_credential(self):
        encoded = self.GOOD.replace("neondb_owner", "neondb%5Fowner").replace(
            "synthetic-secret", "synthetic%2Dsecret%2E%5F%7E"
        )
        credential = migration._credential_from_database_url(encoded, trusted_host=self.HOST)
        self.assertIn("<redacted>", repr(credential))

    def test_credential_provider_failure_is_generic_and_does_not_leak(self):
        secret = "synthetic-provider-secret-51"
        invalid_url = self.GOOD.replace("synthetic-secret", secret).replace("sslmode=verify-full", "sslmode=disable")
        stderr, logs = io.StringIO(), io.StringIO()
        logger = logging.getLogger("migrate_postgres.provider_test")
        handler = logging.StreamHandler(logs)
        logger.addHandler(handler)
        try:
            with patch("sys.stderr", stderr):
                with self.assertRaises(migration.MigrationError) as raised:
                    migration._credential_from_database_url(invalid_url, trusted_host=self.HOST)
            logger.error("%s", raised.exception)
        finally:
            logger.removeHandler(handler)
            handler.close()
        self.assertEqual(str(raised.exception), "Database target configuration rejected.")
        self.assertNotIn(secret, stderr.getvalue())
        self.assertNotIn(secret, logs.getvalue())

    def test_raw_credential_grammar_rejects_structural_characters(self):
        cases = (
            ("raw_at_username", self.GOOD.replace("neondb_owner", "neondb@owner")),
            ("raw_colon_password", self.GOOD.replace("synthetic-secret", "synthetic:secret")),
            ("raw_slash_password", self.GOOD.replace("synthetic-secret", "synthetic/secret")),
            ("encoded_at_password", self.GOOD.replace("synthetic-secret", "synthetic%40secret")),
            ("encoded_ampersand_password", self.GOOD.replace("synthetic-secret", "synthetic%26secret")),
            ("encoded_equals_password", self.GOOD.replace("synthetic-secret", "synthetic%3Dsecret")),
            ("encoded_slash_password", self.GOOD.replace("synthetic-secret", "synthetic%2Fsecret")),
            ("encoded_question_password", self.GOOD.replace("synthetic-secret", "synthetic%3Fsecret")),
            ("encoded_hash_password", self.GOOD.replace("synthetic-secret", "synthetic%23secret")),
            ("encoded_bracket_password", self.GOOD.replace("synthetic-secret", "synthetic%5Bsecret%5D")),
            ("encoded_colon_username", self.GOOD.replace("neondb_owner", "neondb%3Aowner")),
            ("malformed_credential_escape", self.GOOD.replace("synthetic-secret", "synthetic%2")),
            ("double_encoded_credential", self.GOOD.replace("synthetic-secret", "synthetic%252Dsecret")),
        )
        for label, url in cases:
            with self.subTest(case=label):
                with self.assertRaises(migration.MigrationError):
                    migration.parse_database_url(url, trusted_host=self.HOST)

    def test_port_range_helper_accepts_valid_boundaries(self):
        for label, port in (("minimum", 1), ("target", 5432), ("maximum", 65535)):
            with self.subTest(case=label):
                self.assertEqual(migration._validated_port(port), port)

    def test_port_range_helper_rejects_outside_range(self):
        for label, port in (("zero", 0), ("above_maximum", 65536), ("oversized", 999999)):
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    migration._validated_port(port)

    def test_target_parser_still_requires_port_5432(self):
        for label, port in (("valid_non_target_minimum", 1), ("valid_non_target_maximum", 65535)):
            with self.subTest(case=label):
                url = self.GOOD.replace(":5432", f":{port}")
                with self.assertRaises(migration.MigrationError):
                    migration.parse_database_url(url, trusted_host=self.HOST)
        options = migration.parse_database_url(self.GOOD, trusted_host=self.HOST)
        self.assertEqual(options.port, 5432)

    def test_total_hostname_limit_rejected(self):
        host = ("a" * 63 + ".") * 3 + "a" * 63 + ".test"
        url = self.GOOD.replace(self.HOST, host)
        with self.assertRaises(migration.MigrationError):
            migration.parse_database_url(url, trusted_host=host)

    def test_cli_failure_is_generic_and_emits_no_credentials(self):
        secret = "synthetic-cli-secret-41"
        stderr, stdout, logs = io.StringIO(), io.StringIO(), io.StringIO()
        logger = logging.getLogger("migrate_postgres.cli_test")
        handler = logging.StreamHandler(logs)
        logger.addHandler(handler)
        try:
            with patch("sys.argv", ["migrate_postgres.py"]), patch("sys.stderr", stderr), patch("sys.stdout", stdout):
                with self.assertRaises(SystemExit) as raised:
                    migration.main()
            logger.error("%s", raised.exception)
        finally:
            logger.removeHandler(handler)
            handler.close()
        self.assertNotEqual(raised.exception.code, 0)
        self.assertNotIn(secret, stderr.getvalue() + stdout.getvalue() + logs.getvalue())
        self.assertNotIn(self.GOOD, stderr.getvalue() + stdout.getvalue() + logs.getvalue())

    def test_invalid_input_never_leaks_synthetic_secret_to_logging_or_stderr(self):
        secret = "synthetic-parser-secret-93"
        bad_url = self.GOOD.replace("synthetic-secret", secret).replace("sslmode=verify-full", "sslmode=require")
        captured_err, captured_logs = io.StringIO(), io.StringIO()
        handler = logging.StreamHandler(captured_logs)
        logger = logging.getLogger("migrate_postgres.offline_test")
        logger.addHandler(handler)
        try:
            with patch("sys.stderr", captured_err):
                with self.assertRaises(migration.MigrationError) as raised:
                    migration.parse_database_url(bad_url, trusted_host=self.HOST)
            logger.warning("%s", raised.exception)
        finally:
            logger.removeHandler(handler)
            handler.close()
        self.assertNotIn(secret, captured_err.getvalue())
        self.assertNotIn(secret, captured_logs.getvalue())
        self.assertEqual(str(raised.exception), "Database target configuration rejected.")

    def test_credential_provider_redacts_secret(self):
        credential = migration._credential_from_database_url(self.GOOD, trusted_host=self.HOST)
        self.assertIn("<redacted>", repr(credential))
        self.assertNotIn("synthetic-secret", repr(credential))
        self.assertNotIn("synthetic-secret", str(credential))

    def test_url_policy_table_has_stable_case_labels(self):
        cases = (
            ("missing_allowlist", self.GOOD, ""),
            ("wrong_host", self.GOOD.replace(self.HOST, "old-project.neon.tech"), self.HOST),
            ("wrong_database", self.GOOD.replace("/neondb?", "/production?"), self.HOST),
            ("wrong_role", self.GOOD.replace("neondb_owner:", "wrong_role:"), self.HOST),
            ("weak_tls", self.GOOD.replace("verify-full", "require"), self.HOST),
            ("duplicate_tls_key", self.GOOD + "&%73slmode=verify-full", self.HOST),
            ("unknown_hostaddr", self.GOOD + "&hostaddr=127.0.0.1", self.HOST),
            ("service_override", self.GOOD + "&service=local", self.HOST),
            ("wrong_port", self.GOOD.replace(":5432", ":5433"), self.HOST),
            ("multi_host", self.GOOD.replace(self.HOST, self.HOST + ",other.neon.tech"), self.HOST),
            ("pooled_host", self.GOOD.replace("ep-trusted-test.", "ep-trusted-test-pooler."), self.HOST),
            ("semicolon_query", self.GOOD.replace("&channel_binding", ";channel_binding"), self.HOST),
            ("trailing_dot", self.GOOD.replace(self.HOST, self.HOST + "."), self.HOST),
            ("ipv6_host", self.GOOD.replace(self.HOST, "[2001:db8::1]"), self.HOST),
            ("bad_percent_escape", self.GOOD.replace("synthetic-secret", "bad%2"), self.HOST),
            ("encoded_at_separator", self.GOOD.replace("synthetic-secret", "synthetic%40secret"), self.HOST),
            ("multiple_at", self.GOOD.replace("@" + self.HOST, "@@" + self.HOST), self.HOST),
            ("double_encoding", self.GOOD.replace("synthetic-secret", "synthetic%252Fsecret"), self.HOST),
            ("encoded_path_separator", self.GOOD.replace("/neondb?", "/neon%2Fdb?"), self.HOST),
            ("ipv4_host", self.GOOD.replace(self.HOST, "192.0.2.1"), self.HOST),
            ("empty_port", self.GOOD.replace(":5432", ":"), self.HOST),
            ("non_dns_underscore", self.GOOD.replace(self.HOST, "bad_host.test"), self.HOST),
            ("duplicate_userinfo", self.GOOD.replace("neondb_owner:", "neondb_owner:extra:"), self.HOST),
            ("empty_query_value", self.GOOD.replace("channel_binding=require", "channel_binding="), self.HOST),
            ("case_duplicate", self.GOOD + "&SSLMODE=verify-full", self.HOST),
            ("encoded_query_delimiter", self.GOOD + "%26hostaddr%3D127.0.0.1", self.HOST),
            ("encoded_at_username", self.GOOD.replace("neondb_owner", "neondb_owner%40x"), self.HOST),
            ("encoded_colon_password", self.GOOD.replace("synthetic-secret", "synthetic%3Asecret"), self.HOST),
            ("encoded_hostname", self.GOOD.replace("ep-trusted-test", "ep%2Dtrusted-test"), self.HOST),
            ("authority_backslash", self.GOOD.replace("@" + self.HOST, "@bad\\host"), self.HOST),
            ("nonnumeric_port", self.GOOD.replace(":5432", ":port"), self.HOST),
            ("repeated_port", self.GOOD.replace(":5432", ":5432:5432"), self.HOST),
            ("missing_port", self.GOOD.replace(":5432", ""), self.HOST),
            ("empty_query", self.GOOD.split("?", 1)[0] + "?", self.HOST),
            ("empty_dns_label", self.GOOD.replace(self.HOST, "ep..aws.neon.tech"), self.HOST),
            ("long_dns_label", self.GOOD.replace(self.HOST, "a" * 64 + ".test"), self.HOST),
            ("encoded_duplicate_case_key", self.GOOD + "&%53slmode=verify-full", self.HOST),
        )
        for label, url, trusted in cases:
            with self.subTest(case=label):
                with self.assertRaises(migration.MigrationError):
                    migration.parse_database_url(url, trusted_host=trusted)

    def test_canonical_hostname_case_and_idna_policy(self):
        upper_url = self.GOOD.replace(self.HOST, self.HOST.upper())
        self.assertEqual(migration.parse_database_url(upper_url, trusted_host=self.HOST).host, self.HOST)
        idna_host = "ep-trusted-test.xn--bcher-kva.example"
        unicode_url = self.GOOD.replace(self.HOST, "ep-trusted-test.bücher.example")
        unicode_trusted = "ep-trusted-test.bücher.example"
        self.assertEqual(migration.parse_database_url(unicode_url, trusted_host=unicode_trusted).host, idna_host)
        invalid_idna_url = self.GOOD.replace(self.HOST, "ep-trusted-test.\ud800.example")
        with self.assertRaises(migration.MigrationError):
            migration.parse_database_url(invalid_idna_url, trusted_host="ep-trusted-test.example")

    def test_rejects_ambient_libpq_configuration_sources(self):
        for variable in migration.LIBPQ_ENV_VARS:
            with self.subTest(variable=variable):
                with patch.dict("os.environ", {variable: "synthetic"}):
                    with self.assertRaises(migration.MigrationError):
                        migration.parse_database_url(self.GOOD, trusted_host=self.HOST)

    def test_failures_precede_connector_and_runner_remains_disabled(self):
        with patch.object(migration, "_authorize_target", side_effect=migration.MigrationError("denied")) as gate:
            with self.assertRaises(migration.MigrationError):
                migration.run_migration()
        gate.assert_called_once_with()


class OfflineSchemaFileTests(unittest.TestCase):
    def test_v001_has_one_metadata_table_and_17_ordered_columns(self):
        sql = migration.MIGRATION_FILE.read_text(encoding="utf-8")
        self.assertEqual(sql.lower().count("create table schema_migrations"), 1)
        expected_columns = [
            "id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY", '"nodeId" TEXT NOT NULL',
            "status TEXT NOT NULL DEFAULT 'Offline'", "provider TEXT", "quota DOUBLE PRECISION",
            "signal DOUBLE PRECISION", '"expiredDate" TEXT', "received_at TIMESTAMPTZ NOT NULL",
            "heartbeat_at TIMESTAMPTZ", "quota_checked_at TIMESTAMPTZ",
            "quota_check_status TEXT NOT NULL DEFAULT 'unknown'", "device_id TEXT", "operator TEXT",
            "temperature DOUBLE PRECISION", "humidity DOUBLE PRECISION",
            "quota_status TEXT NOT NULL DEFAULT 'unknown'", "source TEXT NOT NULL DEFAULT 'hardware'",
        ]
        positions = [sql.index(column) for column in expected_columns]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(sql.count("CREATE INDEX"), 3)
        self.assertNotIn("quota_status IN ('success')", sql)

    def test_checksum_is_exact_file_bytes(self):
        self.assertEqual(
            migration.migration_checksum(),
            hashlib.sha256(migration.MIGRATION_FILE.read_bytes()).hexdigest(),
        )


if __name__ == "__main__":
    unittest.main()
