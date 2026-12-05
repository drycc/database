#!/usr/bin/env python3
"""Disposable real PostgreSQL 18.6 checks for post_init and backup privileges.

Run explicitly with ``python3 tests/postgres18_integration.py``. Podman is the
only supported container engine. Raw server logs and generated secret markers
are never printed.
"""

import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
import uuid


PROJECT_ROOT = Path(__file__).resolve().parents[1]
POST_INIT = Path(
    os.environ.get(
        "POST_INIT_SCRIPT",
        PROJECT_ROOT / "rootfs/usr/share/scripts/patroni/post_init.sh",
    )
)
IMAGE = os.environ.get("POSTGRES_IMAGE", "docker.io/library/postgres:18.6")
DATABASES = ("customer orders", 'customer "orders"')


class PostgresIntegration:
    def __init__(self):
        self.name = f"final-fix-pg18-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="final-fix-pg18-", dir="/tmp/opencode"
        )
        self.root = Path(self.temporary_directory.name)
        self.created = False
        self.superuser_password = secrets.token_urlsafe(24)
        self.markers = {
            "normal initialization": "o'reilly",
            "successful password update": "POST_INIT_SUCCESS_" + secrets.token_hex(16),
            "intentionally failed password update": (
                "POST_INIT_FAILURE_" + secrets.token_hex(16)
            ),
        }
        self.log_markers = {
            **self.markers,
            "normal initialization escaped literal": "o''reilly",
        }
        self.log_probe = "LOG_CAPTURE_PROBE_" + secrets.token_hex(16)

    def sanitize(self, value):
        sanitized = value or ""
        for secret in [
            self.superuser_password,
            *self.log_markers.values(),
            self.log_probe,
        ]:
            sanitized = sanitized.replace(secret, "<redacted>")
        return sanitized

    def run(self, arguments, expected=0):
        result = subprocess.run(
            arguments,
            text=True,
            capture_output=True,
            check=False,
        )
        if expected is not None and result.returncode != expected:
            raise AssertionError(
                f"command exited {result.returncode}, expected {expected}: "
                + self.sanitize(result.stderr)
            )
        return result

    def env_file(self, label, values):
        path = self.root / f"{label}.env"
        with path.open("x", encoding="utf-8") as stream:
            for name, value in values.items():
                if "\n" in value or "\r" in value:
                    raise ValueError("environment values must not contain newlines")
                stream.write(f"{name}={value}\n")
        path.chmod(0o600)
        return path

    def psql(
        self,
        sql,
        *,
        user="postgres",
        database="postgres",
        host=None,
        env=None,
        expected=0,
    ):
        arguments = ["podman", "exec", "--user", "postgres"]
        if env is not None:
            arguments.extend(["--env-file", str(env)])
        arguments.extend([self.name, "psql", "-X", "-w", "-At", "-v", "ON_ERROR_STOP=1"])
        arguments.extend(["-U", user])
        if database is not None:
            arguments.extend(["-d", database])
        if host is not None:
            arguments.extend(["-h", host])
        arguments.extend(["-c", sql])
        return self.run(arguments, expected=expected)

    def post_init(self, env, connection="postgres", expected=0):
        return self.run(
            [
                "podman",
                "exec",
                "--user",
                "postgres",
                "--env-file",
                str(env),
                self.name,
                "bash",
                "/final-fix/post_init.sh",
                connection,
            ],
            expected=expected,
        )

    def app_env(self, label, password):
        return self.env_file(
            label,
            {
                "DRYCC_DATABASE_USER": "task8_app",
                "DRYCC_DATABASE_PASSWORD": password,
                "DRYCC_DATABASE_REPLICATOR": "standby",
                "DRYCC_DATABASE_INIT_NAMES": ",".join(DATABASES),
                "DRYCC_DATABASE_EXTENSIONS": "uuid-ossp",
            },
        )

    def assert_application_login(self, password, label):
        login_env = self.env_file(label, {"PGPASSWORD": password})
        for database in DATABASES:
            result = self.psql(
                "SELECT current_user, current_database(), "
                "(SELECT count(*) FROM pg_extension WHERE extname = 'uuid-ossp');",
                user="task8_app",
                database=database,
                host="127.0.0.1",
                env=login_env,
            )
            expected = f"task8_app|{database}|1"
            if result.stdout.strip() != expected:
                raise AssertionError("SCRAM login or database/extension assertion failed")

    def start(self):
        exists = self.run(["podman", "container", "exists", self.name], expected=None)
        if exists.returncode == 0:
            raise AssertionError("refusing to reuse a pre-existing container")
        server_env = self.env_file(
            "server", {"POSTGRES_PASSWORD": self.superuser_password}
        )
        self.run(
            [
                "podman",
                "run",
                "-d",
                "--name",
                self.name,
                "--env-file",
                str(server_env),
                "--tmpfs",
                "/var/lib/postgresql/18/docker:rw",
                "--volume",
                f"{POST_INIT}:/final-fix/post_init.sh:ro",
                IMAGE,
                "postgres",
                "-c",
                "shared_preload_libraries=pg_stat_statements",
                "-c",
                "pg_stat_statements.track_utility=on",
                "-c",
                "log_statement=all",
                "-c",
                "log_min_duration_statement=0",
                "-c",
                "log_min_error_statement=error",
                "-c",
                "log_error_verbosity=verbose",
            ]
        )
        self.created = True
        ready = False
        for _ in range(60):
            result = self.run(
                ["podman", "exec", "--user", "postgres", self.name, "pg_isready", "-q"],
                expected=None,
            )
            if result.returncode == 0:
                ready = True
                break
            time.sleep(1)
        if not ready:
            raise AssertionError("disposable PostgreSQL did not become ready")
        version = self.psql("SHOW server_version;").stdout.strip()
        if not version.startswith("18.6"):
            raise AssertionError(f"expected PostgreSQL 18.6, got {version!r}")

    def verify_privilege_boundary(self):
        self.psql("CREATE ROLE privilege_probe LOGIN REPLICATION;")
        default_database = self.psql(
            "SELECT current_database();",
            user="privilege_probe",
            database=None,
            expected=None,
        )
        if default_database.returncode == 0 or 'database "privilege_probe" does not exist' not in default_database.stderr:
            raise AssertionError("libpq did not demonstrate the PGUSER default-database failure")
        before = self.psql(
            "SHOW data_directory;", user="privilege_probe", expected=None
        )
        if before.returncode == 0 or "permission denied" not in before.stderr:
            raise AssertionError("replication-only role unexpectedly read data_directory")
        self.psql("GRANT pg_read_all_settings TO privilege_probe;")
        after = self.psql(
            "SELECT current_setting('data_directory') <> '', "
            "pg_has_role('privilege_probe', 'pg_read_all_settings', 'MEMBER');",
            user="privilege_probe",
        )
        if after.stdout.strip() != "t|t":
            raise AssertionError("pg_read_all_settings did not enable SHOW data_directory")

    def verify_post_init(self):
        self.psql("CREATE EXTENSION IF NOT EXISTS pg_stat_statements;")
        initial_env = self.app_env("initial", self.markers["normal initialization"])

        self.post_init(initial_env)
        fresh_role = self.psql(
            "SELECT rolreplication, rolsuper, "
            "pg_has_role('standby', 'pg_read_all_settings', 'MEMBER') "
            "FROM pg_roles WHERE rolname = 'standby';"
        ).stdout.strip()
        if fresh_role != "t|f|t":
            raise AssertionError("fresh replicator lacks the exact required attributes/grant")
        self.psql("SHOW data_directory;", user="standby")

        # The second ordinary run is deliberately consecutive and must be
        # idempotent without any intervening catalog mutation.
        self.post_init(initial_env)
        existing_role = self.psql(
            "SELECT pg_has_role('standby', 'pg_read_all_settings', 'MEMBER');"
        ).stdout.strip()
        if existing_role != "t":
            raise AssertionError("second post_init did not preserve the replicator grant")

        state = self.psql(
            "SELECT (SELECT count(*) FROM pg_roles WHERE rolname = 'task8_app'), "
            "(SELECT count(*) FROM pg_database WHERE datname IN "
            "('customer orders', 'customer \"orders\"')), "
            "(SELECT count(*) FROM pg_database WHERE datname IN "
            "('customer orders', 'customer \"orders\"') "
            "AND pg_get_userbyid(datdba) = 'task8_app');"
        ).stdout.strip()
        if state != "1|2|2":
            raise AssertionError("application role/database ownership checks failed")
        scram = self.psql(
            "SELECT rolpassword LIKE 'SCRAM-SHA-256%' FROM pg_authid "
            "WHERE rolname = 'task8_app';"
        ).stdout.strip()
        if scram != "t":
            raise AssertionError("application password was not stored as SCRAM")
        self.assert_application_login(
            self.markers["normal initialization"], "initial-login"
        )

        # The third run models an existing restored replicator and a successful
        # unique-marker password update. Revocation proves the before/after boundary.
        self.psql("REVOKE pg_read_all_settings FROM standby;")
        revoked = self.psql(
            "SHOW data_directory;", user="standby", expected=None
        )
        if revoked.returncode == 0 or "permission denied" not in revoked.stderr:
            raise AssertionError("existing replicator privilege revocation was not effective")
        success_env = self.app_env(
            "success", self.markers["successful password update"]
        )
        self.post_init(success_env)
        if self.psql(
            "SELECT pg_has_role('standby', 'pg_read_all_settings', 'MEMBER');"
        ).stdout.strip() != "t":
            raise AssertionError("existing replicator grant was not restored")
        self.assert_application_login(
            self.markers["successful password update"], "success-login"
        )

        # Keep superuser-only logging controls available, but force the actual
        # password ALTER to fail in a read-only transaction.
        failure_env = self.env_file(
            "failure-read-only",
            {
                "DRYCC_DATABASE_USER": "task8_app",
                "DRYCC_DATABASE_PASSWORD": self.markers[
                    "intentionally failed password update"
                ],
                "DRYCC_DATABASE_REPLICATOR": "standby",
                "DRYCC_DATABASE_INIT_NAMES": ",".join(DATABASES),
                "DRYCC_DATABASE_EXTENSIONS": "uuid-ossp",
                "PGOPTIONS": "-c default_transaction_read_only=on",
            },
        )
        failed = self.post_init(failure_env, expected=None)
        if failed.returncode == 0 or "read-only transaction" not in failed.stderr:
            raise AssertionError(
                "intentional failure did not reach the application password ALTER: "
                + self.sanitize(failed.stderr)
            )

        # A nonsecret canary proves that hostile server logging is captured even
        # when every password marker is absent. Its value is never displayed.
        self.psql(f"SELECT '{self.log_probe}';")
        settings = self.psql(
            "SELECT current_setting('log_statement'), "
            "current_setting('log_min_duration_statement'), "
            "current_setting('log_min_error_statement'), "
            "current_setting('pg_stat_statements.track_utility');"
        ).stdout.strip()
        if settings != "all|0|error|on":
            raise AssertionError(f"hostile logging settings are not active: {settings}")

    def verify_no_secret_collection(self):
        log_result = self.run(["podman", "logs", self.name])
        # Container startup messages are written to stderr; combine both streams.
        logs = log_result.stdout + log_result.stderr
        if self.log_probe not in logs:
            raise AssertionError("log-capture positive control was not observed")
        leaks = [label for label, marker in self.log_markers.items() if marker in logs]

        statistics = self.psql("SELECT query FROM pg_stat_statements;").stdout
        statistics_leaks = [
            label for label, marker in self.log_markers.items() if marker in statistics
        ]
        if leaks or statistics_leaks:
            raise AssertionError(
                "password markers collected: "
                f"server-log cases={leaks}, utility-statistics cases={statistics_leaks}"
            )

    def cleanup(self):
        if self.created:
            self.run(["podman", "rm", "-f", "-v", self.name], expected=None)
            self.created = False
        self.temporary_directory.cleanup()

    def execute(self):
        try:
            self.start()
            self.verify_privilege_boundary()
            self.verify_post_init()
            self.verify_no_secret_collection()
        finally:
            self.cleanup()


if __name__ == "__main__":
    integration = PostgresIntegration()
    try:
        integration.execute()
    except Exception as error:
        print(f"REAL POSTGRES INTEGRATION FAIL: {integration.sanitize(str(error))}")
        sys.exit(1)
    print("REAL POSTGRES 18.6 PRIVILEGE PASS: default database and before/after SHOW checks")
    print("REAL POSTGRES 18.6 POST_INIT PASS: fresh/existing replicator grant and two idempotent runs")
    print("REAL POSTGRES 18.6 APPLICATION PASS: required password, quoted identifiers, SCRAM and uuid-ossp")
    print("REAL POSTGRES 18.6 LOG PASS: successful/failed updates; zero markers; positive control captured")
