"""Executable checks for WAL-G wrappers and Patroni archiving configuration."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from tests.script_helpers import FakeBin, run_script


PROJECT_ROOT = Path(__file__).resolve().parents[1]
WALG_SCRIPTS = PROJECT_ROOT / "rootfs/usr/share/scripts/wal-g"
ARCHIVE = WALG_SCRIPTS / "archive.sh"
FETCH = WALG_SCRIPTS / "fetch.sh"
FETCH_SOURCE = WALG_SCRIPTS / "fetch-source.sh"
REPLICA = WALG_SCRIPTS / "replica.sh"
BOOTSTRAP = WALG_SCRIPTS / "bootstrap.sh"
ENTRYPOINT = PROJECT_ROOT / "rootfs/entrypoint.sh"
BACKUP = PROJECT_ROOT / "rootfs/usr/share/scripts/backup.sh"
RESTORE_BACKUP_NAME = "base_000000010000000000000002"

FAKE_TIMEOUT = r"""#!/usr/bin/env python3
import json
import os
import sys

with open(os.environ["WALG_CALL_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"tool": "timeout", "argv": sys.argv[1:]}) + "\n")
if os.environ.get("FAKE_TIMEOUT_EXIT") is not None:
    sys.exit(int(os.environ["FAKE_TIMEOUT_EXIT"]))
os.execvp(sys.argv[2], sys.argv[2:])
"""

FAKE_WALG = r"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

names = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_ENDPOINT",
    "AWS_S3_FORCE_PATH_STYLE",
    "AWS_REGION",
    "WALG_S3_PREFIX",
    "WALG_PREVENT_WAL_OVERWRITE",
)
with open(os.environ["WALG_CALL_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({
        "tool": "wal-g",
        "argv": sys.argv[1:],
        "env": {name: os.environ.get(name) for name in names},
    }) + "\n")
status = int(os.environ.get("FAKE_WALG_EXIT", "0"))
if sys.argv[1:2] == ["backup-list"]:
    status = int(os.environ.get("FAKE_WALG_BACKUP_LIST_EXIT", status))
    if status == 0:
        sys.stdout.write(os.environ.get("FAKE_WALG_BACKUP_LIST_JSON", "[]"))
        sys.stdout.write("\n")
pg_version = os.environ.get("FAKE_WALG_PG_VERSION")
if sys.argv[1:2] == ["backup-fetch"]:
    status = int(os.environ.get("FAKE_WALG_BACKUP_FETCH_EXIT", status))
if status == 0 and pg_version is not None and sys.argv[1:2] == ["backup-fetch"]:
    datadir = Path(sys.argv[2])
    datadir.mkdir(parents=True, exist_ok=True)
    (datadir / "PG_VERSION").write_text(pg_version, encoding="utf-8")
sys.exit(status)
"""

FAKE_FORBIDDEN_REPLICA_TOOL = r"""#!/usr/bin/env python3
import json
import os
import sys

with open(os.environ["WALG_CALL_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({
        "tool": os.path.basename(sys.argv[0]),
        "argv": sys.argv[1:],
    }) + "\n")
sys.exit(99)
"""

FAKE_SCHEDULED_WALG = r"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

argv = sys.argv[1:]
subcommand = argv[0] if argv else ""
log_path = Path(os.environ["WALG_CALL_LOG"])
previous = []
if log_path.exists():
    previous = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
occurrence = 1 + sum(
    call.get("tool") == "wal-g"
    and call.get("argv", [])[:1] == [subcommand]
    for call in previous
)
environment_names = (
    "PGHOST",
    "PGPORT",
    "PGUSER",
    "PGPASSWORD",
    "PGDATABASE",
    "RETAIN_FULL_BACKUPS",
    "WALG_S3_PREFIX",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_ENDPOINT",
)
with log_path.open("a", encoding="utf-8") as log:
    log.write(json.dumps({
        "tool": "wal-g",
        "argv": argv,
        "occurrence": occurrence,
        "env": {name: os.environ.get(name) for name in environment_names},
    }) + "\n")

failure = os.environ.get("FAKE_WALG_FAILURE", "")
if failure in (subcommand, f"{subcommand}:{occurrence}"):
    print(f"injected wal-g {subcommand}:{occurrence} failure", file=sys.stderr)
    sys.exit(int(os.environ.get("FAKE_WALG_FAILURE_STATUS", "23")))

if subcommand == "backup-list":
    variable = "FAKE_WALG_BEFORE_JSON" if occurrence == 1 else "FAKE_WALG_AFTER_JSON"
    sys.stdout.write(os.environ[variable])
    sys.stdout.write("\n")
if subcommand == "wal-verify":
    default_result = {
        "integrity": {"status": "OK", "details": []},
        "timeline": {
            "status": "OK",
            "details": {"current_timeline_id": 1, "highest_storage_timeline_id": 1},
        },
    }
    sys.stdout.write(os.environ.get("FAKE_WALG_VERIFY_JSON", json.dumps(default_result)))
    sys.stdout.write("\n")
"""

FAKE_FORBIDDEN_BACKUP_TOOL = r"""#!/usr/bin/env python3
import json
import os
import sys

with open(os.environ["WALG_CALL_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps({
        "tool": os.path.basename(sys.argv[0]),
        "argv": sys.argv[1:],
    }) + "\n")
sys.exit(99)
"""


def backup_record(name, finish_time="2026-12-04T03:05:00Z", pg_version=180006):
    return {
        "backup_name": name,
        "start_time": "2026-12-04T03:00:00Z",
        "finish_time": finish_time,
        "hostname": "drycc-database-0",
        "data_dir": "/data/postgresql",
        "pg_version": pg_version,
        "start_lsn": "0/2000028",
        "finish_lsn": "0/2000138",
        "is_permanent": False,
        "system_identifier": "7520000000000000000",
        "wal_file_name": "000000010000000000000002",
    }


class BackupScriptTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory(prefix="walg-backup-test-")
        self.root = Path(self.temporary_directory.name)
        self.call_log = self.root / "calls.jsonl"
        self.fake_bin_context = FakeBin()
        self.fake_bin = self.fake_bin_context.__enter__()
        self.fake_bin.add("wal-g", FAKE_SCHEDULED_WALG)
        for tool in ("rclone", "pg_dump", "pg_dumpall", "psql", "pigz"):
            self.fake_bin.add(tool, FAKE_FORBIDDEN_BACKUP_TOOL)
        self.old_backup = backup_record("base_000000010000000000000002")
        self.new_backup = backup_record(
            "base_000000010000000000000004", "2026-12-05T03:05:00Z"
        )
        self.environment = {
            "DRYCC_STORAGE_BUCKET": "database-backups",
            "DRYCC_STORAGE_ACCESSKEY": "storage-access",
            "DRYCC_STORAGE_SECRETKEY": "storage-secret",
            "DRYCC_STORAGE_ENDPOINT": "https://s3.example.test",
            "DRYCC_STORAGE_PATH_STYLE": "false",
            "DRYCC_DATABASE_REPLICATOR": "standby",
            "DRYCC_DATABASE_REPLICATOR_PASSWORD": "replicator-password",
            "WALG_S3_PREFIX": "s3://database-backups/target/cluster-a/pg18",
            "PG_MAJOR": "18",
            "RETAIN_FULL_BACKUPS": "7",
            "WALG_CALL_LOG": str(self.call_log),
            "FAKE_WALG_BEFORE_JSON": json.dumps([self.old_backup]),
            "FAKE_WALG_AFTER_JSON": json.dumps([self.old_backup, self.new_backup]),
        }

    def tearDown(self):
        self.fake_bin_context.__exit__(None, None, None)
        self.temporary_directory.cleanup()

    def calls(self):
        if not self.call_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.call_log.read_text(encoding="utf-8").splitlines()
        ]

    def walg_argv(self):
        return [call["argv"] for call in self.calls() if call["tool"] == "wal-g"]

    def run_backup(self, overrides=None):
        environment = os.environ.copy()
        for name in list(environment):
            if name.startswith("FAKE_WALG_"):
                environment.pop(name)
        environment.update(self.environment)
        for name, value in (overrides or {}).items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
        self.call_log.unlink(missing_ok=True)
        return run_script(BACKUP, env=environment, fake_bin=self.fake_bin)

    def assert_no_retention(self):
        self.assertFalse(
            any(argv[:2] == ["delete", "retain"] for argv in self.walg_argv())
        )

    def test_backup_success_runs_push_list_verify_retain_in_order(self):
        result = self.run_backup()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.walg_argv(),
            [
                ["backup-list", "--detail", "--json"],
                ["backup-push", "--wait-for-archive"],
                ["backup-list", "--detail", "--json"],
                ["wal-verify", "integrity", "timeline", "--json"],
                [
                    "delete",
                    "retain",
                    "FULL",
                    "7",
                    "--use-sentinel-time",
                    "--confirm",
                ],
                ["backup-list", "--detail", "--json"],
            ],
        )
        for call in self.calls():
            if call["tool"] != "wal-g":
                continue
            self.assertEqual(
                {
                    name: call["env"][name]
                    for name in ("PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE")
                },
                {
                    "PGHOST": "drycc-database",
                    "PGPORT": "5432",
                    "PGUSER": "standby",
                    "PGPASSWORD": "replicator-password",
                    "PGDATABASE": "postgres",
                },
            )
        self.assertEqual(
            [call["tool"] for call in self.calls() if call["tool"] != "wal-g"], []
        )
        self.assertIn(self.new_backup["backup_name"], result.stdout)

    def test_backup_accepts_postgresql_18_server_version_num_range(self):
        for pg_version in (180000, 180006, 189999):
            with self.subTest(pg_version=pg_version):
                result = self.run_backup(
                    {
                        "FAKE_WALG_AFTER_JSON": json.dumps(
                            [
                                self.old_backup,
                                {**self.new_backup, "pg_version": pg_version},
                            ]
                        )
                    }
                )

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(
                    ["wal-verify", "integrity", "timeline", "--json"],
                    self.walg_argv(),
                )
                self.assertTrue(
                    any(
                        argv[:2] == ["delete", "retain"]
                        for argv in self.walg_argv()
                    )
                )

    def test_backup_uses_the_declared_postgresql_major_version_range(self):
        result = self.run_backup(
            {
                "PG_MAJOR": "19",
                "FAKE_WALG_AFTER_JSON": json.dumps(
                    [
                        self.old_backup,
                        {**self.new_backup, "pg_version": 190006},
                    ]
                ),
            }
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "Completed new WAL-G backup",
            result.stdout,
        )

    def test_backup_rejects_invalid_postgresql_server_version_num(self):
        missing_pg_version = {
            key: value
            for key, value in self.new_backup.items()
            if key != "pg_version"
        }
        invalid_backups = (
            ("raw PostgreSQL major", {**self.new_backup, "pg_version": 18}),
            ("PostgreSQL 17 numeric version", {**self.new_backup, "pg_version": 170006}),
            ("below PostgreSQL 18 range", {**self.new_backup, "pg_version": 179999}),
            ("PostgreSQL 19 numeric version", {**self.new_backup, "pg_version": 190000}),
            ("string", {**self.new_backup, "pg_version": "180006"}),
            ("float", {**self.new_backup, "pg_version": 180006.0}),
            ("boolean", {**self.new_backup, "pg_version": True}),
            ("null", {**self.new_backup, "pg_version": None}),
            ("missing", missing_pg_version),
        )
        for label, invalid_backup in invalid_backups:
            with self.subTest(label=label):
                result = self.run_backup(
                    {
                        "FAKE_WALG_AFTER_JSON": json.dumps(
                            [self.old_backup, invalid_backup]
                        )
                    }
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(
                    ["wal-verify", "integrity", "timeline", "--json"],
                    self.walg_argv(),
                )
                self.assert_no_retention()

    def test_backup_list_proves_new_completed_backup_name(self):
        invalid_after_lists = (
            ("only an existing backup", json.dumps([self.old_backup])),
            (
                "empty finish time",
                json.dumps([self.old_backup, {**self.new_backup, "finish_time": ""}]),
            ),
            (
                "invalid finish time",
                json.dumps(
                    [self.old_backup, {**self.new_backup, "finish_time": "not-a-time"}]
                ),
            ),
            (
                "wrong PostgreSQL major",
                json.dumps([self.old_backup, {**self.new_backup, "pg_version": 170006}]),
            ),
            ("malformed JSON", "not-json"),
        )
        for label, after_list in invalid_after_lists:
            with self.subTest(label=label):
                result = self.run_backup({"FAKE_WALG_AFTER_JSON": after_list})
                self.assertNotEqual(result.returncode, 0)
                self.assert_no_retention()
                self.assertNotIn(["wal-verify", "integrity", "timeline", "--json"], self.walg_argv())

        # Name identity, not host clocks, proves freshness: a new backup may
        # legitimately carry a timestamp older than an existing backup.
        future_old = backup_record(
            "base_000000010000000000000006", "2099-01-01T00:00:00Z"
        )
        past_new = backup_record(
            "base_000000010000000000000008", "2001-01-01T00:00:00Z"
        )
        result = self.run_backup(
            {
                "FAKE_WALG_BEFORE_JSON": json.dumps([future_old]),
                "FAKE_WALG_AFTER_JSON": json.dumps([future_old, past_new]),
            }
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_backup_push_failure_prevents_retention(self):
        result = self.run_backup({"FAKE_WALG_FAILURE": "backup-push"})

        self.assertEqual(result.returncode, 23)
        self.assertEqual(
            self.walg_argv(),
            [
                ["backup-list", "--detail", "--json"],
                ["backup-push", "--wait-for-archive"],
            ],
        )
        self.assert_no_retention()

    def test_backup_list_failure_prevents_retention(self):
        for occurrence in (1, 2):
            with self.subTest(occurrence=occurrence):
                result = self.run_backup(
                    {"FAKE_WALG_FAILURE": f"backup-list:{occurrence}"}
                )
                self.assertEqual(result.returncode, 23)
                self.assert_no_retention()
                if occurrence == 1:
                    self.assertNotIn(
                        ["backup-push", "--wait-for-archive"], self.walg_argv()
                    )
                else:
                    self.assertIn(
                        ["backup-push", "--wait-for-archive"], self.walg_argv()
                    )
                self.assertNotIn(["wal-verify", "integrity", "timeline", "--json"], self.walg_argv())

    def test_wal_verify_failure_prevents_retention(self):
        result = self.run_backup({"FAKE_WALG_FAILURE": "wal-verify"})

        self.assertEqual(result.returncode, 23)
        self.assertEqual(self.walg_argv()[-1], ["wal-verify", "integrity", "timeline", "--json"])
        self.assert_no_retention()

    def test_wal_verify_semantic_result_gates_retention(self):
        ok_integrity = {"status": "OK", "details": []}
        ok_timeline = {
            "status": "OK",
            "details": {"current_timeline_id": 1, "highest_storage_timeline_id": 1},
        }
        cases = (
            ("integrity failure", {"integrity": {"status": "FAILURE", "details": []}, "timeline": ok_timeline}),
            ("timeline failure", {"integrity": ok_integrity, "timeline": {"status": "FAILURE", "details": {}}}),
            ("integrity warning", {"integrity": {"status": "WARNING", "details": []}, "timeline": ok_timeline}),
            ("timeline warning", {"integrity": ok_integrity, "timeline": {"status": "WARNING", "details": {}}}),
            ("missing integrity", {"timeline": ok_timeline}),
            ("missing timeline", {"integrity": ok_integrity}),
            ("wrong integrity type", {"integrity": "OK", "timeline": ok_timeline}),
            ("missing status", {"integrity": {"details": []}, "timeline": ok_timeline}),
            ("wrong status type", {"integrity": {"status": True}, "timeline": ok_timeline}),
        )
        for label, document in cases:
            with self.subTest(label=label):
                result = self.run_backup({"FAKE_WALG_VERIFY_JSON": json.dumps(document)})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(
                    self.walg_argv()[-1],
                    ["wal-verify", "integrity", "timeline", "--json"],
                )
                self.assert_no_retention()

        for label, output in (
            ("malformed JSON", "not-json"),
            ("wrong top level", "[]"),
            ("empty output", ""),
        ):
            with self.subTest(label=label):
                result = self.run_backup({"FAKE_WALG_VERIFY_JSON": output})
                self.assertNotEqual(result.returncode, 0)
                self.assert_no_retention()

    def test_retention_failure_returns_nonzero(self):
        result = self.run_backup({"FAKE_WALG_FAILURE": "delete"})

        self.assertEqual(result.returncode, 23)
        self.assertEqual(
            self.walg_argv()[-1],
            [
                "delete",
                "retain",
                "FULL",
                "7",
                "--use-sentinel-time",
                "--confirm",
            ],
        )
        self.assertEqual(
            self.walg_argv().count(["backup-list", "--detail", "--json"]), 2
        )
        self.assertIn(self.new_backup["backup_name"], result.stdout)


FAKE_PATRONI = r"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

capture = {
    "argv": sys.argv[1:],
    "config": Path("/data/patroni.yaml").read_text(encoding="utf-8"),
}
Path(os.environ["PATRONI_CAPTURE"]).write_text(json.dumps(capture), encoding="utf-8")

if os.environ.get("FAKE_PATRONI_RUN_BOOTSTRAP") == "true":
    import subprocess
    import yaml

    bootstrap = yaml.safe_load(capture["config"])["bootstrap"]
    method = bootstrap.get("method")
    if method is None:
        subprocess.run(["initdb", os.environ["PGDATA"]], check=False)
        sys.exit(1)
    command = bootstrap[method]["command"]
    command = os.environ.get("FAKE_BOOTSTRAP_SCRIPT", command)
    result = subprocess.run(
        [
            command,
            f"--scope={os.environ['PATRONI_SCOPE']}",
            f"--datadir={os.environ['PGDATA']}",
        ],
        check=False,
    )
    sys.exit(result.returncode)
"""


class WalgScriptTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory(prefix="walg-scripts-test-")
        self.root = Path(self.temporary_directory.name)
        self.call_log = self.root / "calls.jsonl"
        self.patroni_capture = self.root / "patroni.json"
        self.fake_bin_context = FakeBin()
        self.fake_bin = self.fake_bin_context.__enter__()
        self.fake_bin.add("timeout", FAKE_TIMEOUT)
        self.fake_bin.add("wal-g", FAKE_WALG)
        self.fake_bin.add("patroni", FAKE_PATRONI)
        for tool in ("rm", "pg_ctl", "psql", "patronictl", "initdb", "kubectl"):
            self.fake_bin.add(tool, FAKE_FORBIDDEN_REPLICA_TOOL)
        self.environment = {
            "DRYCC_STORAGE_BUCKET": "database-backups",
            "DRYCC_STORAGE_ACCESSKEY": "storage-access",
            "DRYCC_STORAGE_SECRETKEY": "storage-secret",
            "DRYCC_STORAGE_ENDPOINT": "https://s3.example.test",
            "DRYCC_STORAGE_PATH_STYLE": "false",
            "PATRONI_KUBERNETES_NAMESPACE": "database-namespace",
            "PATRONI_SCOPE": "cluster-a",
            "PG_MAJOR": "18",
            "WALG_S3_PREFIX": "s3://database-backups/target/cluster-a/pg18",
            "WALG_RESTORE_S3_PREFIX": "s3://database-backups/source/cluster-a/pg18",
            "WALG_PREVENT_WAL_OVERWRITE": "true",
            "WALG_WAL_PUSH_TIMEOUT": "17s",
            "WALG_WAL_FETCH_TIMEOUT": "23s",
            "AWS_REGION": "explicit-region",
            "WALG_CALL_LOG": str(self.call_log),
            "FAKE_WALG_BACKUP_LIST_JSON": json.dumps(
                [backup_record(RESTORE_BACKUP_NAME)]
            ),
        }

    def tearDown(self):
        self.fake_bin_context.__exit__(None, None, None)
        self.temporary_directory.cleanup()

    def calls(self):
        if not self.call_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.call_log.read_text(encoding="utf-8").splitlines()
        ]

    def walg_argv(self):
        return [call["argv"] for call in self.calls() if call["tool"] == "wal-g"]

    def run_walg(self, script, *args, overrides=None):
        if not script.exists():
            self.fail(f"WAL-G wrapper is missing: {script}")
        environment = os.environ.copy()
        for name in (
            "FAKE_TIMEOUT_EXIT",
            "FAKE_WALG_EXIT",
            "FAKE_WALG_PG_VERSION",
            "FAKE_WALG_BACKUP_LIST_EXIT",
            "FAKE_WALG_BACKUP_FETCH_EXIT",
            "FAKE_WALG_BACKUP_LIST_JSON",
        ):
            environment.pop(name, None)
        environment.update(self.environment)
        for name, value in (overrides or {}).items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
        self.call_log.unlink(missing_ok=True)
        return run_script(script, *args, env=environment, fake_bin=self.fake_bin)

    def replica_args(self, datadir, include_datadir=True, include_connstring=True):
        args = ["--scope=cluster-a"]
        if include_datadir:
            args.append(f"--datadir={datadir}")
        args.append("--role=replica")
        if include_connstring:
            args.append("--connstring=host=10.244.1.9 user=standby")
        return args

    def run_replica(self, args, pgdata, overrides=None):
        replica_overrides = {"PGDATA": str(pgdata) if pgdata is not None else None}
        replica_overrides.update(overrides or {})
        return self.run_walg(REPLICA, *args, overrides=replica_overrides)

    def bootstrap_args(self, datadir, include_datadir=True):
        args = ["--scope=cluster-a"]
        if include_datadir:
            args.append(f"--datadir={datadir}")
        return args

    def run_bootstrap(self, args, pgdata, overrides=None):
        bootstrap_overrides = {"PGDATA": str(pgdata) if pgdata is not None else None}
        bootstrap_overrides.update(overrides or {})
        return self.run_walg(BOOTSTRAP, *args, overrides=bootstrap_overrides)

    def run_entrypoint(self, overrides=None):
        environment = os.environ.copy()
        environment.update(
            {
                "PGDATA": str(self.root / "pgdata"),
                "PG_MAJOR": "18",
                "LANG": "C.UTF-8",
                "PATRONI_KUBERNETES_POD_IP": "10.244.1.8",
                "DRYCC_DATABASE_SUPERUSER": "postgres",
                "DRYCC_DATABASE_SUPERUSER_PASSWORD": "superuser-password",
                "DRYCC_DATABASE_REPLICATOR": "standby",
                "DRYCC_DATABASE_REPLICATOR_PASSWORD": "replicator-password",
                "WALG_ENABLED": "true",
                "WALG_REPLICATION_CIDR": "",
                "PATRONI_CAPTURE": str(self.patroni_capture),
            }
        )
        for name, value in (overrides or {}).items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
        self.fake_bin.prepend_to_path(environment)
        self.patroni_capture.unlink(missing_ok=True)
        self.call_log.unlink(missing_ok=True)
        (self.root / "pgdata").mkdir(exist_ok=True)

        command = ["bwrap"]
        for directory in ("/usr", "/bin", "/lib", "/lib64", "/etc", "/nix", "/home"):
            if Path(directory).exists():
                command.extend(["--ro-bind", directory, directory])
        command.extend(["--bind", "/tmp", "/tmp", "--dir", "/data", "--", str(ENTRYPOINT)])
        return subprocess.run(
            command,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )

    def patroni_result(self):
        capture = json.loads(self.patroni_capture.read_text(encoding="utf-8"))
        return capture["argv"], yaml.safe_load(capture["config"])

    def test_archive_uses_timeout_and_wal_push(self):
        wal_path = "/pg data/000000010000000000000001"
        result = self.run_walg(ARCHIVE, wal_path)

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual([call["tool"] for call in calls], ["timeout", "wal-g"])
        self.assertEqual(
            calls[0]["argv"], ["17s", "wal-g", "wal-push", wal_path]
        )
        self.assertEqual(calls[1]["argv"], ["wal-push", wal_path])
        self.assertEqual(
            calls[1]["env"],
            {
                "AWS_ACCESS_KEY_ID": "storage-access",
                "AWS_SECRET_ACCESS_KEY": "storage-secret",
                "AWS_ENDPOINT": "https://s3.example.test",
                "AWS_S3_FORCE_PATH_STYLE": "false",
                "AWS_REGION": "explicit-region",
                "WALG_S3_PREFIX": "s3://database-backups/target/cluster-a/pg18",
                "WALG_PREVENT_WAL_OVERWRITE": "true",
            },
        )

    def test_archive_propagates_timeout_and_failure(self):
        cases = (
            ("wal-g failure", {"FAKE_WALG_EXIT": "1"}, 1),
            ("wal-g status 74 is not success", {"FAKE_WALG_EXIT": "74"}, 74),
            ("wal-g arbitrary failure", {"FAKE_WALG_EXIT": "42"}, 42),
            ("GNU timeout", {"FAKE_TIMEOUT_EXIT": "124"}, 124),
        )
        for label, overrides, expected_status in cases:
            with self.subTest(label=label):
                result = self.run_walg(
                    ARCHIVE, "/pg_wal/000000010000000000000001", overrides=overrides
                )
                self.assertEqual(result.returncode, expected_status)
                self.assertNotEqual(result.returncode, 0)

    def test_fetch_preserves_74_and_maps_other_errors_to_126(self):
        cases = (
            ("success", {"FAKE_WALG_EXIT": "0"}, 0),
            ("WAL absent", {"FAKE_WALG_EXIT": "74"}, 74),
            ("storage failure", {"FAKE_WALG_EXIT": "1"}, 126),
            ("arbitrary failure", {"FAKE_WALG_EXIT": "42"}, 126),
            ("existing 126 failure", {"FAKE_WALG_EXIT": "126"}, 126),
            ("timeout", {"FAKE_TIMEOUT_EXIT": "124"}, 126),
            ("timeout kill", {"FAKE_TIMEOUT_EXIT": "137"}, 126),
        )
        for label, overrides, expected_status in cases:
            with self.subTest(label=label):
                result = self.run_walg(
                    FETCH,
                    "000000010000000000000001",
                    "/pg_wal/RECOVERYXLOG",
                    overrides=overrides,
                )
                self.assertEqual(result.returncode, expected_status, result.stderr)

    def test_fetch_uses_timeout_and_exact_arguments(self):
        wal_name = "00000001000000000000000A"
        destination = "/pg data/RECOVERYXLOG"
        result = self.run_walg(FETCH, wal_name, destination)

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual([call["tool"] for call in calls], ["timeout", "wal-g"])
        self.assertEqual(
            calls[0]["argv"], ["23s", "wal-g", "wal-fetch", wal_name, destination]
        )
        self.assertEqual(calls[1]["argv"], ["wal-fetch", wal_name, destination])
        self.assertEqual(
            calls[1]["env"]["WALG_S3_PREFIX"],
            "s3://database-backups/target/cluster-a/pg18",
        )

    def test_source_restore_uses_source_prefix_without_changing_target(self):
        wal_name = "00000001000000000000000B"
        destination = "/pg_wal/RECOVERYXLOG"
        source_result = self.run_walg(FETCH_SOURCE, wal_name, destination)

        self.assertEqual(source_result.returncode, 0, source_result.stderr)
        source_calls = self.calls()
        self.assertEqual([call["tool"] for call in source_calls], ["timeout", "wal-g"])
        self.assertEqual(
            source_calls[0]["argv"], ["23s", "wal-g", "wal-fetch", wal_name, destination]
        )
        self.assertEqual(
            source_calls[1]["env"]["WALG_S3_PREFIX"],
            "s3://database-backups/source/cluster-a/pg18",
        )

        target_result = self.run_walg(FETCH, wal_name, destination)
        self.assertEqual(target_result.returncode, 0, target_result.stderr)
        self.assertEqual(
            self.calls()[1]["env"]["WALG_S3_PREFIX"],
            "s3://database-backups/target/cluster-a/pg18",
        )

        failed_source = self.run_walg(
            FETCH_SOURCE,
            wal_name,
            destination,
            overrides={"FAKE_WALG_EXIT": "1"},
        )
        self.assertEqual(failed_source.returncode, 126)

    def test_bootstrap_latest_restores_into_pgdata_without_start_or_promote(self):
        pgdata = self.root / "bootstrap pg data"
        result = self.run_bootstrap(
            self.bootstrap_args(pgdata),
            pgdata,
            overrides={"FAKE_WALG_PG_VERSION": "18\n"},
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.walg_argv(), [["backup-fetch", str(pgdata), "LATEST"]])
        self.assertEqual(
            self.calls()[0]["env"]["WALG_S3_PREFIX"],
            "s3://database-backups/source/cluster-a/pg18",
        )
        self.assertEqual((pgdata / "PG_VERSION").read_text(encoding="utf-8"), "18\n")
        self.assertEqual([call["tool"] for call in self.calls()], ["wal-g"])

        target_result = self.run_walg(
            FETCH, "000000010000000000000001", "/pg_wal/RECOVERYXLOG"
        )
        self.assertEqual(target_result.returncode, 0, target_result.stderr)
        self.assertEqual(
            self.calls()[1]["env"]["WALG_S3_PREFIX"],
            "s3://database-backups/target/cluster-a/pg18",
        )

    def test_bootstrap_named_backup_skips_backup_list(self):
        pgdata = self.root / "named-backup-pgdata"
        result = self.run_bootstrap(
            self.bootstrap_args(pgdata),
            pgdata,
            overrides={
                "WALG_RESTORE_BACKUP_NAME": RESTORE_BACKUP_NAME,
                "WALG_RESTORE_TARGET_TIME": "",
                "FAKE_WALG_PG_VERSION": "18\n",
            },
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.walg_argv(),
            [["backup-fetch", str(pgdata), RESTORE_BACKUP_NAME]],
        )

    def test_bootstrap_valid_pitr_checks_exact_backup_before_fetch(self):
        pgdata = self.root / "pitr-pgdata"
        result = self.run_bootstrap(
            self.bootstrap_args(pgdata),
            pgdata,
            overrides={
                "WALG_RESTORE_BACKUP_NAME": RESTORE_BACKUP_NAME,
                "WALG_RESTORE_TARGET_TIME": "2026-12-04T12:00:00+08:00",
                "FAKE_WALG_PG_VERSION": "18\n",
            },
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.walg_argv(),
            [
                ["backup-list", "--detail", "--json"],
                ["backup-fetch", str(pgdata), RESTORE_BACKUP_NAME],
            ],
        )
        for call in self.calls():
            self.assertEqual(
                call["env"]["WALG_S3_PREFIX"],
                "s3://database-backups/source/cluster-a/pg18",
            )

    def test_bootstrap_requires_source_and_distinct_target_prefix(self):
        pgdata = self.root / "source-validation-pgdata"
        cases = (
            ("missing", None),
            ("empty", ""),
            ("same as target", "s3://database-backups/target/cluster-a/pg18"),
        )
        for label, source in cases:
            with self.subTest(label=label):
                result = self.run_bootstrap(
                    self.bootstrap_args(pgdata),
                    pgdata,
                    overrides={"WALG_RESTORE_S3_PREFIX": source},
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls(), [])

    def test_bootstrap_rejects_noncanonical_prefixes_before_walg(self):
        pgdata = self.root / "noncanonical-prefix-pgdata"
        cases = (
            (
                "source trailing slash",
                {"WALG_RESTORE_S3_PREFIX": "s3://database-backups/target/cluster-a/pg18/"},
            ),
            (
                "target trailing slash",
                {
                    "WALG_S3_PREFIX": "s3://database-backups/target/cluster-a/pg18/",
                    "WALG_RESTORE_S3_PREFIX": "s3://database-backups/target/cluster-a/pg18",
                },
            ),
            (
                "source surrounding whitespace",
                {"WALG_RESTORE_S3_PREFIX": " s3://database-backups/source/cluster-a/pg18 "},
            ),
            (
                "target surrounding whitespace",
                {"WALG_S3_PREFIX": " s3://database-backups/target/cluster-a/pg18 "},
            ),
        )
        for label, overrides in cases:
            with self.subTest(label=label):
                result = self.run_bootstrap(
                    self.bootstrap_args(pgdata), pgdata, overrides=overrides
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("canonical", result.stderr)
                self.assertEqual(self.calls(), [])

    def test_bootstrap_rejects_missing_empty_or_unsafe_datadir_before_walg(self):
        pgdata = self.root / "safe-bootstrap-pgdata"
        cases = (
            ("missing", self.bootstrap_args(pgdata, include_datadir=False)),
            ("empty", self.bootstrap_args("")),
            ("root", self.bootstrap_args("/")),
            ("all data", self.bootstrap_args("/data")),
            ("canonical all data", self.bootstrap_args("//data")),
            ("another path", self.bootstrap_args(self.root / "another-pgdata")),
            ("canonical root", self.bootstrap_args("/tmp/..")),
            (
                "unexpected option",
                [*self.bootstrap_args(pgdata), "--unexpected=value"],
            ),
        )
        for label, args in cases:
            with self.subTest(label=label):
                result = self.run_bootstrap(args, pgdata)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls(), [])

    def test_bootstrap_rejects_mismatched_or_missing_pgdata_before_walg(self):
        datadir = self.root / "expected-bootstrap-pgdata"
        for label, pgdata in (
            ("mismatched", self.root / "different-pgdata"),
            ("empty", ""),
            ("missing", None),
        ):
            with self.subTest(label=label):
                result = self.run_bootstrap(self.bootstrap_args(datadir), pgdata)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls(), [])

    def test_bootstrap_pitr_requires_specific_backup_and_aware_target(self):
        pgdata = self.root / "pitr-input-pgdata"
        cases = (
            ("latest", "LATEST", "2026-12-04T04:00:00Z"),
            ("empty backup", "", "2026-12-04T04:00:00Z"),
            ("naive target", RESTORE_BACKUP_NAME, "2026-12-04T12:00:00"),
            ("invalid target", RESTORE_BACKUP_NAME, "not-a-time"),
            ("invalid date", RESTORE_BACKUP_NAME, "2026-02-30T12:00:00Z"),
        )
        for label, backup_name, target_time in cases:
            with self.subTest(label=label):
                result = self.run_bootstrap(
                    self.bootstrap_args(pgdata),
                    pgdata,
                    overrides={
                        "WALG_RESTORE_BACKUP_NAME": backup_name,
                        "WALG_RESTORE_TARGET_TIME": target_time,
                    },
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls(), [])

    def test_pitr_requires_target_after_backup_finish_time(self):
        pgdata = self.root / "pitr-finish-time-pgdata"
        for target_time in (
            "2026-12-04T03:04:59Z",
            "2026-12-04T03:05:00Z",
            "2026-12-04T04:05:00+01:00",
        ):
            with self.subTest(target_time=target_time):
                result = self.run_bootstrap(
                    self.bootstrap_args(pgdata),
                    pgdata,
                    overrides={
                        "WALG_RESTORE_BACKUP_NAME": RESTORE_BACKUP_NAME,
                        "WALG_RESTORE_TARGET_TIME": target_time,
                    },
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(
                    self.walg_argv(), [["backup-list", "--detail", "--json"]]
                )

    def test_bootstrap_pitr_rejects_missing_backup_or_invalid_metadata(self):
        pgdata = self.root / "pitr-metadata-pgdata"
        complete_record = backup_record(RESTORE_BACKUP_NAME)
        documents = (
            ("missing backup", json.dumps([backup_record("base_another")])),
            (
                "missing backup name",
                json.dumps([{**complete_record, "backup_name": None}]),
            ),
            (
                "missing finish time",
                json.dumps(
                    [
                        {
                            key: value
                            for key, value in complete_record.items()
                            if key != "finish_time"
                        }
                    ]
                ),
            ),
            ("empty finish time", json.dumps([{**complete_record, "finish_time": ""}])),
            (
                "invalid finish time",
                json.dumps([{**complete_record, "finish_time": "not-a-time"}]),
            ),
            (
                "non-RFC3339 finish time",
                json.dumps(
                    [{**complete_record, "finish_time": "2026-12-04 03:05:00+00:00"}]
                ),
            ),
            ("wrong top level", json.dumps(complete_record)),
            ("malformed JSON", "not-json"),
        )
        for label, document in documents:
            with self.subTest(label=label):
                result = self.run_bootstrap(
                    self.bootstrap_args(pgdata),
                    pgdata,
                    overrides={
                        "WALG_RESTORE_BACKUP_NAME": RESTORE_BACKUP_NAME,
                        "WALG_RESTORE_TARGET_TIME": "2026-12-04T04:00:00Z",
                        "FAKE_WALG_BACKUP_LIST_JSON": document,
                    },
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(
                    self.walg_argv(), [["backup-list", "--detail", "--json"]]
                )

    def test_bootstrap_backup_list_failure_prevents_fetch(self):
        pgdata = self.root / "backup-list-failure-pgdata"
        result = self.run_bootstrap(
            self.bootstrap_args(pgdata),
            pgdata,
            overrides={
                "WALG_RESTORE_BACKUP_NAME": RESTORE_BACKUP_NAME,
                "WALG_RESTORE_TARGET_TIME": "2026-12-04T04:00:00Z",
                "FAKE_WALG_BACKUP_LIST_EXIT": "23",
            },
        )

        self.assertEqual(result.returncode, 23)
        self.assertEqual(self.walg_argv(), [["backup-list", "--detail", "--json"]])

    def test_bootstrap_fetch_failure_is_nonzero_despite_existing_pg_version(self):
        pgdata = self.root / "failed-bootstrap-pgdata"
        pgdata.mkdir()
        (pgdata / "PG_VERSION").write_text("18\n", encoding="utf-8")
        result = self.run_bootstrap(
            self.bootstrap_args(pgdata),
            pgdata,
            overrides={
                "WALG_RESTORE_BACKUP_NAME": RESTORE_BACKUP_NAME,
                "WALG_RESTORE_TARGET_TIME": "2026-12-04T04:00:00Z",
                "FAKE_WALG_BACKUP_FETCH_EXIT": "23",
            },
        )

        self.assertEqual(result.returncode, 23)
        self.assertEqual(
            self.walg_argv(),
            [
                ["backup-list", "--detail", "--json"],
                ["backup-fetch", str(pgdata), RESTORE_BACKUP_NAME],
            ],
        )

    def test_bootstrap_missing_or_empty_pg_version_is_nonzero(self):
        for label, pg_version in (("missing", None), ("empty", "")):
            with self.subTest(label=label):
                pgdata = self.root / f"{label}-bootstrap-pg-version-pgdata"
                result = self.run_bootstrap(
                    self.bootstrap_args(pgdata),
                    pgdata,
                    overrides={"FAKE_WALG_PG_VERSION": pg_version},
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(
                    self.walg_argv(), [["backup-fetch", str(pgdata), "LATEST"]]
                )

    def test_replica_success_fetches_without_delete_or_promote(self):
        pgdata = self.root / "pg data"
        result = self.run_replica(
            self.replica_args(pgdata),
            pgdata,
            overrides={"FAKE_WALG_PG_VERSION": "18\n"},
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertEqual([call["tool"] for call in calls], ["wal-g"])
        self.assertEqual(calls[0]["argv"], ["backup-fetch", str(pgdata), "LATEST"])
        self.assertEqual(
            calls[0]["env"]["WALG_S3_PREFIX"],
            "s3://database-backups/target/cluster-a/pg18",
        )
        self.assertEqual((pgdata / "PG_VERSION").read_text(encoding="utf-8"), "18\n")

        # Execution above also fails if a fake rm/promotion tool is invoked.
        # These guards cover dangerous commands even when no successful run reaches them.
        source = REPLICA.read_text(encoding="utf-8")
        for fragment in (
            "rm -r",
            "rm -R",
            "rm --recursive",
            "pg_ctl",
            "pg_promote",
            "patronictl",
        ):
            self.assertNotIn(fragment, source)

    def test_replica_accepts_canonical_alias_of_pgdata(self):
        pgdata = self.root / "canonical-pgdata"
        datadir = f"{pgdata}/."
        result = self.run_replica(
            self.replica_args(datadir, include_connstring=False),
            pgdata,
            overrides={"FAKE_WALG_PG_VERSION": "18\n"},
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.calls()[0]["argv"], ["backup-fetch", datadir, "LATEST"]
        )

    def test_replica_rejects_missing_empty_or_unsafe_datadir_before_fetch(self):
        pgdata = self.root / "safe-pgdata"
        cases = (
            ("missing", self.replica_args(pgdata, include_datadir=False)),
            ("empty", self.replica_args("")),
            ("root", self.replica_args("/")),
            ("all data", self.replica_args("/data")),
            ("another path", self.replica_args(self.root / "another-pgdata")),
            ("canonical root", self.replica_args("/tmp/..")),
            (
                "unexpected option",
                [*self.replica_args(pgdata), "--unexpected=value"],
            ),
        )
        for label, args in cases:
            with self.subTest(label=label):
                result = self.run_replica(args, pgdata)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls(), [])

    def test_replica_rejects_mismatched_or_missing_pgdata_before_fetch(self):
        datadir = self.root / "expected-pgdata"
        for label, pgdata in (
            ("mismatched", self.root / "different-pgdata"),
            ("empty", ""),
            ("missing", None),
        ):
            with self.subTest(label=label):
                result = self.run_replica(self.replica_args(datadir), pgdata)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.calls(), [])

    def test_replica_fetch_failure_is_nonzero_despite_existing_pg_version(self):
        pgdata = self.root / "failed-pgdata"
        pgdata.mkdir()
        (pgdata / "PG_VERSION").write_text("18\n", encoding="utf-8")
        result = self.run_replica(
            self.replica_args(pgdata),
            pgdata,
            overrides={"FAKE_WALG_EXIT": "23"},
        )

        self.assertEqual(result.returncode, 23)
        self.assertEqual(
            self.calls()[0]["argv"], ["backup-fetch", str(pgdata), "LATEST"]
        )

    def test_replica_missing_or_empty_pg_version_is_nonzero(self):
        for label, pg_version in (("missing", None), ("empty", "")):
            with self.subTest(label=label):
                pgdata = self.root / f"{label}-pg-version-pgdata"
                result = self.run_replica(
                    self.replica_args(pgdata),
                    pgdata,
                    overrides={"FAKE_WALG_PG_VERSION": pg_version},
                )

                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(
                    self.calls()[0]["argv"],
                    ["backup-fetch", str(pgdata), "LATEST"],
                )

    def test_missing_storage_configuration_fails_before_walg(self):
        for name in (
            "DRYCC_STORAGE_ACCESSKEY",
            "DRYCC_STORAGE_SECRETKEY",
            "DRYCC_STORAGE_ENDPOINT",
            "DRYCC_STORAGE_BUCKET",
        ):
            for script, args in (
                (ARCHIVE, ("/pg_wal/000000010000000000000001",)),
                (FETCH, ("000000010000000000000001", "/pg_wal/RECOVERYXLOG")),
                (
                    FETCH_SOURCE,
                    ("000000010000000000000001", "/pg_wal/RECOVERYXLOG"),
                ),
            ):
                with self.subTest(name=name, script=script.name):
                    result = self.run_walg(script, *args, overrides={name: ""})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(name, result.stderr)
                    self.assertEqual(self.calls(), [])

    def test_environment_derives_only_missing_prefix_and_region(self):
        result = self.run_walg(
            ARCHIVE,
            "/pg_wal/000000010000000000000001",
            overrides={"WALG_S3_PREFIX": "", "AWS_REGION": ""},
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        environment = self.calls()[1]["env"]
        self.assertEqual(
            environment["WALG_S3_PREFIX"],
            "s3://database-backups/database-namespace/cluster-a/pg18",
        )
        self.assertEqual(environment["AWS_REGION"], "us-east-1")

    def test_entrypoint_enables_safe_archive_and_replica_recovery(self):
        result = self.run_entrypoint({"WALG_REPLICATION_CIDR": "10.10.0.0/16"})

        self.assertEqual(result.returncode, 0, result.stderr)
        argv, config = self.patroni_result()
        self.assertEqual(argv, ["/data/patroni.yaml"])
        parameters = config["postgresql"]["parameters"]
        self.assertEqual(parameters["archive_mode"], "on")
        self.assertEqual(parameters["archive_timeout"], "300s")
        self.assertEqual(
            parameters["archive_command"],
            "/usr/share/scripts/wal-g/archive.sh %p",
        )
        self.assertEqual(
            config["postgresql"]["recovery_conf"],
            {
                "restore_command": "/usr/share/scripts/wal-g/fetch.sh %f %p",
                "recovery_target_timeline": "latest",
            },
        )
        self.assertEqual(
            config["postgresql"].get("create_replica_methods"), ["wal_g", "basebackup"]
        )
        wal_g = config["postgresql"].get("wal_g")
        self.assertEqual(
            wal_g, {"command": "/usr/share/scripts/wal-g/replica.sh"}
        )
        self.assertNotIn("keep_data", wal_g)
        self.assertNotIn("no_leader", wal_g)
        hba = config["bootstrap"]["pg_hba"]
        self.assertIn(
            "host replication standby 10.244.1.8/16 scram-sha-256", hba
        )
        self.assertEqual(
            hba.count("host replication standby 10.10.0.0/16 scram-sha-256"), 1
        )
        self.assertEqual(len([rule for rule in hba if "replication" in rule]), 2)

    def test_entrypoint_refuses_a_new_major_when_only_old_data_exists(self):
        old_data = self.root / "18"
        old_data.mkdir()
        (old_data / "PG_VERSION").write_text("18", encoding="utf-8")

        result = self.run_entrypoint(
            {
                "PGDATA": str(self.root / "19"),
                "PG_MAJOR": "19",
            }
        )

        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("major upgrade required", result.stderr)

    def test_entrypoint_refuses_when_declared_and_image_majors_disagree(self):
        result = self.run_entrypoint(
            {
                "PGDATA": str(self.root / "19"),
                "PG_MAJOR": "19",
                "EXPECTED_PG_MAJOR": "18",
            }
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match", result.stderr)

    def test_entrypoint_reconciles_complete_live_pg_hba(self):
        base_rules = [
            "host all all 0.0.0.0/0 scram-sha-256",
            "host replication standby 10.244.1.8/16 scram-sha-256",
        ]
        for cidr in ("", "10.10.0.0/16", "2001:db8::/32"):
            with self.subTest(cidr=cidr or "disabled"):
                result = self.run_entrypoint({"WALG_REPLICATION_CIDR": cidr})
                self.assertEqual(result.returncode, 0, result.stderr)
                _, config = self.patroni_result()
                expected = list(base_rules)
                if cidr:
                    expected.append(
                        f"host replication standby {cidr} scram-sha-256"
                    )
                self.assertEqual(config["bootstrap"]["pg_hba"], expected)
                self.assertEqual(config["postgresql"].get("pg_hba"), expected)

    def test_entrypoint_restore_uses_custom_bootstrap_without_initdb(self):
        result = self.run_entrypoint(
            {
                "WALG_RESTORE_S3_PREFIX": (
                    "s3://database-backups/source/cluster-a/pg18"
                ),
                "WALG_RESTORE_BACKUP_NAME": "LATEST",
                "WALG_RESTORE_TARGET_TIME": "",
            }
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        _, config = self.patroni_result()
        bootstrap = config["bootstrap"]
        self.assertEqual(bootstrap.get("method"), "wal-g")
        self.assertEqual(
            bootstrap.get("wal-g"),
            {
                "command": "/usr/share/scripts/wal-g/bootstrap.sh",
                "recovery_conf": {
                    "restore_command": (
                        "/usr/share/scripts/wal-g/fetch-source.sh %f %p"
                    ),
                    "recovery_target_timeline": "latest",
                    "recovery_target_action": "promote",
                },
            },
        )
        self.assertNotIn("initdb", bootstrap)
        self.assertEqual(
            bootstrap.get("post_bootstrap"),
            "/usr/share/scripts/patroni/post_init.sh",
        )
        self.assertEqual(
            config["postgresql"]["recovery_conf"]["restore_command"],
            "/usr/share/scripts/wal-g/fetch.sh %f %p",
        )

    def test_entrypoint_pitr_adds_only_the_configured_target_time(self):
        target_time = "2026-12-04T12:00:00+08:00"
        result = self.run_entrypoint(
            {
                "WALG_RESTORE_S3_PREFIX": (
                    "s3://database-backups/source/cluster-a/pg18"
                ),
                "WALG_RESTORE_BACKUP_NAME": RESTORE_BACKUP_NAME,
                "WALG_RESTORE_TARGET_TIME": target_time,
            }
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        _, config = self.patroni_result()
        recovery = config["bootstrap"]["wal-g"]["recovery_conf"]
        self.assertEqual(recovery.get("recovery_target_time"), target_time)
        self.assertEqual(recovery.get("recovery_target_action"), "promote")
        self.assertEqual(recovery.get("recovery_target_timeline"), "latest")

    def test_entrypoint_without_restore_keeps_normal_initdb_bootstrap(self):
        result = self.run_entrypoint(
            {
                "WALG_RESTORE_S3_PREFIX": None,
                "WALG_RESTORE_BACKUP_NAME": None,
                "WALG_RESTORE_TARGET_TIME": None,
            }
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        _, config = self.patroni_result()
        bootstrap = config["bootstrap"]
        self.assertNotIn("method", bootstrap)
        self.assertNotIn("wal-g", bootstrap)
        self.assertEqual(
            bootstrap.get("initdb"),
            [
                {"auth-host": "scram-sha-256"},
                {"auth-local": "trust"},
                {"encoding": "UTF8"},
                {"locale": "C.UTF-8"},
                "data-checksums",
            ],
        )

    def test_custom_bootstrap_failure_does_not_fall_back_to_initdb(self):
        result = self.run_entrypoint(
            {
                **self.environment,
                "FAKE_PATRONI_RUN_BOOTSTRAP": "true",
                "FAKE_BOOTSTRAP_SCRIPT": str(BOOTSTRAP),
                "FAKE_WALG_EXIT": "23",
            }
        )

        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertEqual(
            self.walg_argv(),
            [["backup-fetch", str(self.root / "pgdata"), "LATEST"]],
        )
        self.assertNotIn(
            "initdb", [call["tool"] for call in self.calls()], result.stderr
        )
        _, config = self.patroni_result()
        self.assertNotIn("initdb", config["bootstrap"])

    def test_entrypoint_disabled_omits_archive_and_walg_recovery(self):
        for enabled in ("false", None):
            with self.subTest(enabled=enabled):
                result = self.run_entrypoint(
                    {
                        "WALG_ENABLED": enabled,
                        "WALG_REPLICATION_CIDR": "10.10.0.0/16",
                    }
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                _, config = self.patroni_result()
                parameters = config["postgresql"]["parameters"]
                for name in ("archive_mode", "archive_timeout", "archive_command"):
                    self.assertNotIn(name, parameters)
                self.assertNotIn("recovery_conf", config["postgresql"])
                self.assertNotIn("create_replica_methods", config["postgresql"])
                self.assertNotIn("wal_g", config["postgresql"])
                expected_hba = [
                    "host all all 0.0.0.0/0 scram-sha-256",
                    "host replication standby 10.244.1.8/16 scram-sha-256",
                ]
                self.assertEqual(config["bootstrap"]["pg_hba"], expected_hba)
                self.assertEqual(config["postgresql"].get("pg_hba"), expected_hba)

    def test_entrypoint_rejects_invalid_replication_cidr_before_patroni(self):
        result = self.run_entrypoint({"WALG_REPLICATION_CIDR": "not-a-network"})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("WALG_REPLICATION_CIDR", result.stderr)
        self.assertFalse(self.patroni_capture.exists())


if __name__ == "__main__":
    unittest.main()
