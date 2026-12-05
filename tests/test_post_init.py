import json
from pathlib import Path
import unittest

from tests.script_helpers import FakeBin, run_script


SCRIPT = Path(__file__).resolve().parents[1] / "rootfs/usr/share/scripts/patroni/post_init.sh"
CONNECTION_STRING = "postgresql://patroni@database/postgres"
PASSWORD = "o'reilly"
QUOTED_DATABASE_NAME = 'customer "orders"'

FAKE_PSQL = r"""#!/usr/bin/env python3
import json
import os
import sys

expected_password = os.environ.get("EXPECTED_APPLICATION_PASSWORD")
if (
    expected_password is not None
    and os.environ.get("DRYCC_DATABASE_PASSWORD") != expected_password
):
    print("application password was not passed through the environment", file=sys.stderr)
    sys.exit(90)

stdin = sys.stdin.read()
environment = {
    name: os.environ.get(name)
    for name in (
        "DRYCC_DATABASE_USER",
        "DRYCC_DATABASE_NAME",
        "DRYCC_DATABASE_EXTENSION",
        "DRYCC_DATABASE_REPLICATOR",
    )
}
environment["DRYCC_DATABASE_PASSWORD"] = (
    "<redacted>" if os.environ.get("DRYCC_DATABASE_PASSWORD") else None
)
with open(os.environ["PSQL_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "stdin": stdin, "env": environment}) + "\n")
sys.exit(int(os.environ.get("FAKE_PSQL_EXIT", "0")))
"""


class PostInitTests(unittest.TestCase):
    def setUp(self):
        self.fake_bin_context = FakeBin()
        self.fake_bin = self.fake_bin_context.__enter__()
        self.fake_bin.add("psql", FAKE_PSQL)
        self.psql_log = self.fake_bin.path / "psql.jsonl"

    def tearDown(self):
        self.fake_bin_context.__exit__(None, None, None)

    def run_post_init(self, overrides=None):
        environment = {
            "DRYCC_DATABASE_USER": "application_role",
            "DRYCC_DATABASE_PASSWORD": "test-password",
            "DRYCC_DATABASE_REPLICATOR": "standby",
            "DRYCC_DATABASE_INIT_NAMES": "application",
            "DRYCC_DATABASE_EXTENSIONS": "",
            "PSQL_LOG": str(self.psql_log),
        }
        for name, value in (overrides or {}).items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value

        result = run_script(
            SCRIPT,
            CONNECTION_STRING,
            env=environment,
            fake_bin=self.fake_bin,
        )
        return result, self.psql_calls()

    def psql_calls(self):
        if not self.psql_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.psql_log.read_text(encoding="utf-8").splitlines()
        ]

    def assert_psql_options(self, call):
        argv = call["argv"]
        self.assertTrue(
            argv[:4] == ["-X", "-w", "-v", "ON_ERROR_STOP=1"],
            "psql invocation lacked safe options",
        )
        self.assertTrue(
            argv[-1] == CONNECTION_STRING,
            "psql invocation did not preserve the Patroni connection string",
        )

    def test_sql_values_use_psql_safe_interpolation(self):
        result, calls = self.run_post_init(
            {
                "DRYCC_DATABASE_PASSWORD": PASSWORD,
                "DRYCC_DATABASE_INIT_NAMES": (
                    '  customer orders  ,  customer "orders"  '
                ),
                "DRYCC_DATABASE_EXTENSIONS": "  uuid-ossp  ",
                "EXPECTED_APPLICATION_PASSWORD": PASSWORD,
            }
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        for call in calls:
            self.assert_psql_options(call)
            self.assertFalse(
                any(PASSWORD in argument for argument in call["argv"]),
                "application password appeared in psql argv",
            )
            self.assertFalse(
                PASSWORD in call["stdin"],
                "application password was interpolated into psql stdin",
            )
            self.assertNotIn("customer orders", call["stdin"])
            self.assertNotIn(QUOTED_DATABASE_NAME, call["stdin"])
            self.assertNotIn("uuid-ossp", call["stdin"])

        all_sql = "\n".join(call["stdin"] for call in calls)
        self.assertIn("\\getenv app_user DRYCC_DATABASE_USER", all_sql)
        self.assertIn("\\getenv app_password DRYCC_DATABASE_PASSWORD", all_sql)
        self.assertIn(":'app_password'", all_sql)
        self.assertIn('ALTER ROLE :"app_user"', all_sql)
        self.assertIn("\\getenv app_database DRYCC_DATABASE_NAME", all_sql)
        self.assertIn('ALTER DATABASE :"app_database" OWNER TO :"app_user"', all_sql)
        self.assertIn("\\getenv app_extension DRYCC_DATABASE_EXTENSION", all_sql)
        self.assertIn('CREATE EXTENSION IF NOT EXISTS :"app_extension"', all_sql)
        self.assertTrue(
            any(call["env"]["DRYCC_DATABASE_NAME"] == "customer orders" for call in calls)
        )
        self.assertTrue(
            any(
                call["env"]["DRYCC_DATABASE_NAME"] == QUOTED_DATABASE_NAME
                for call in calls
            ),
            "double-quote identifier was not transported through the environment",
        )
        self.assertTrue(
            any(call["env"]["DRYCC_DATABASE_EXTENSION"] == "uuid-ossp" for call in calls)
        )
        self.assertTrue(
            all(call["env"]["DRYCC_DATABASE_PASSWORD"] == "<redacted>" for call in calls)
        )
        raw_log = self.psql_log.read_text(encoding="utf-8")
        self.assertFalse(
            PASSWORD in raw_log,
            "application password appeared in the fake psql log",
        )

    def test_password_update_suppresses_and_restores_hostile_session_logging(self):
        result, calls = self.run_post_init()

        self.assertEqual(result.returncode, 0, result.stderr)
        sql = calls[0]["stdin"]
        alter = 'ALTER ROLE :"app_user" WITH LOGIN ENCRYPTED PASSWORD'
        alter_position = sql.index(alter)
        for setting in (
            "SET log_statement TO none;",
            "SET log_min_duration_statement TO -1;",
            "SET log_min_error_statement TO panic;",
            "SET pg_stat_statements.track_utility TO off;",
        ):
            with self.subTest(setting=setting):
                self.assertIn(setting, sql)
                self.assertLess(sql.index(setting), alter_position)
        for setting in (
            "RESET log_statement;",
            "RESET log_min_duration_statement;",
            "RESET log_min_error_statement;",
            "RESET pg_stat_statements.track_utility;",
        ):
            with self.subTest(setting=setting):
                self.assertIn(setting, sql)
                self.assertGreater(sql.index(setting), alter_position)

    def test_initialization_is_idempotent(self):
        overrides = {
            "DRYCC_DATABASE_INIT_NAMES": "application",
            "DRYCC_DATABASE_EXTENSIONS": "uuid-ossp",
        }
        first_result, first_calls = self.run_post_init(overrides)
        self.assertEqual(first_result.returncode, 0, first_result.stderr)
        self.psql_log.unlink()
        second_result, second_calls = self.run_post_init(overrides)
        self.assertEqual(second_result.returncode, 0, second_result.stderr)

        self.assertEqual(
            [call["stdin"] for call in first_calls],
            [call["stdin"] for call in second_calls],
        )
        all_sql = "\n".join(call["stdin"] for call in second_calls)
        self.assertIn("pg_roles", all_sql)
        self.assertIn("CREATE ROLE %I", all_sql)
        self.assertIn("CREATE DATABASE %I OWNER %I", all_sql)
        self.assertIn("pg_database", all_sql)
        self.assertIn("WHERE NOT EXISTS", all_sql)
        self.assertIn("\\gexec", all_sql)
        self.assertIn('ALTER ROLE :"app_user"', all_sql)
        self.assertIn("PASSWORD :'app_password'", all_sql)
        self.assertIn('GRANT pg_monitor TO :"app_user"', all_sql)
        self.assertIn('ALTER DATABASE :"app_database" OWNER TO :"app_user"', all_sql)
        self.assertIn('CREATE EXTENSION IF NOT EXISTS :"app_extension"', all_sql)

    def test_missing_user_or_password_skips_only_application_initialization(self):
        cases = (
            {"DRYCC_DATABASE_USER": ""},
            {"DRYCC_DATABASE_PASSWORD": ""},
            {"DRYCC_DATABASE_USER": None, "DRYCC_DATABASE_PASSWORD": None},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.psql_log.unlink(missing_ok=True)
                result, calls = self.run_post_init(overrides)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls), 1)
                self.assertIn("GRANT pg_read_all_settings", calls[0]["stdin"])
                self.assertIn("Skipping user creation", result.stdout)
                self.assertIn("Skipping database creation", result.stdout)

    def test_replicator_receives_only_required_settings_privilege(self):
        result, calls = self.run_post_init(
            {"DRYCC_DATABASE_USER": None, "DRYCC_DATABASE_PASSWORD": None}
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1)
        self.assert_psql_options(calls[0])
        sql = calls[0]["stdin"]
        self.assertIn("\\getenv replicator_user DRYCC_DATABASE_REPLICATOR", sql)
        self.assertIn("CREATE ROLE %I WITH LOGIN REPLICATION", sql)
        self.assertIn("WHERE NOT EXISTS", sql)
        self.assertIn('GRANT pg_read_all_settings TO :"replicator_user"', sql)
        self.assertNotIn("pg_monitor", sql)
        self.assertNotIn("pg_read_all_data", sql)
        self.assertNotIn("SUPERUSER", sql)
        self.assertEqual(calls[0]["env"]["DRYCC_DATABASE_REPLICATOR"], "standby")

    def test_empty_extension_list_does_nothing(self):
        result, calls = self.run_post_init({"DRYCC_DATABASE_EXTENSIONS": ""})

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(calls)
        self.assertFalse(
            any("CREATE EXTENSION" in call["stdin"] for call in calls)
        )

    def test_empty_items_in_nonempty_csv_fail(self):
        cases = (
            {"DRYCC_DATABASE_INIT_NAMES": "application,,customer"},
            {"DRYCC_DATABASE_INIT_NAMES": "application,"},
            {"DRYCC_DATABASE_INIT_NAMES": ",application"},
            {"DRYCC_DATABASE_INIT_NAMES": "application, ,customer"},
            {"DRYCC_DATABASE_EXTENSIONS": "uuid-ossp,,pg_stat_statements"},
            {"DRYCC_DATABASE_EXTENSIONS": "uuid-ossp,"},
            {"DRYCC_DATABASE_EXTENSIONS": ",uuid-ossp"},
            {"DRYCC_DATABASE_EXTENSIONS": "uuid-ossp, ,pg_stat_statements"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.psql_log.unlink(missing_ok=True)
                result, calls = self.run_post_init(overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("empty", result.stderr.lower())
                self.assertEqual(calls, [])

    def test_psql_failure_returns_its_nonzero_status(self):
        result, calls = self.run_post_init({"FAKE_PSQL_EXIT": "42"})

        self.assertEqual(result.returncode, 42)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
