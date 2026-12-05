"""Unit contracts for the kind WAL-G E2E lifecycle and its CI gate.

External effects use temporary fake executables or scripted CommandRunner
boundaries. These tests never create a kind cluster, build an image, use the
network, or modify host-installed tools.
"""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

from tests import kind_e2e


ROOT = Path(__file__).resolve().parents[1]
FAKE_TOOL = r'''#!/usr/bin/python3
import json
import os
from pathlib import Path
import sys

tool = Path(sys.argv[0]).name
args = sys.argv[1:]
log = os.environ.get("FAKE_LOG")
if log:
    record = {"tool": tool, "args": args}
    if os.environ.get("FAKE_LOG_EXECUTABLE"):
        record["executable"] = sys.argv[0]
    with open(log, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")
if os.environ.get("FAKE_FAIL_TOOL") == tool:
    print("password=" + os.environ.get("CODENAME", "missing"))
    print("token=" + os.environ.get("DEV_REGISTRY", "missing"), file=sys.stderr)
    failure_size = int(os.environ.get("FAKE_FAILURE_SIZE", "0"))
    print("P" * failure_size)
    print("S" * failure_size, file=sys.stderr)
    sys.exit(23)
if tool == "kind" and args[:1] == ["delete"] and os.environ.get(
    "FAKE_CLEANUP_FAILURE"
):
    cleanup_size = int(os.environ.get("FAKE_CLEANUP_FAILURE_SIZE", "0"))
    print("C" * cleanup_size)
    print("D" * cleanup_size, file=sys.stderr)
    sys.exit(24)
if tool == "kubectl" and os.environ.get("FAKE_DIAGNOSTIC_FAIL") and (
    "describe" in args or "patronictl" in args
):
    print("diagnostic probe failed")
    print("password=" + os.environ.get("CODENAME", "missing"), file=sys.stderr)
    sys.exit(25)
if tool == "kind" and args[:2] == ["get", "clusters"]:
    print(os.environ.get("FAKE_KIND_CLUSTERS", ""))
elif tool == "kind" and args[:1] == ["version"]:
    print(os.environ.get("FAKE_KIND_VERSION", "kind v0.31.0"))
elif tool == "podman" and args[:1] == ["info"]:
    if "CgroupsVersion" in args[-1]:
        print("v2")
    elif "CgroupVersion" in args[-1]:
        if os.environ.get("FAKE_PODMAN_PLURAL_CGROUP"):
            sys.exit(1)
        print("v2")
    else:
        print("true")
elif tool == "kubectl" and "logs" in args:
    print("password=" + os.environ.get("CODENAME", "missing"))
    print("token=" + os.environ.get("DEV_REGISTRY", "missing"))
    print("x" * 50000)
elif tool == "kubectl" and "describe" in args:
    print("password=" + os.environ.get("CODENAME", "missing"))
    print("d" * 50000)
elif tool == "kubectl" and "exec" in args and "patronictl" in args:
    print(json.dumps([{"Member": "drycc-database-0", "Role": "Leader"}]))
    print("token=" + os.environ.get("DEV_REGISTRY", "missing"), file=sys.stderr)
elif tool == "kubectl" and "jsonpath" in " ".join(args):
    print("drycc-database-0")
else:
    print(tool + " fake-version")
'''


class WoodpeckerContractTests(unittest.TestCase):
    def test_e2e_workflow_is_an_amd64_exec_gate_with_only_required_secrets(self):
        workflow = yaml.safe_load(
            (ROOT / ".woodpecker" / "e2e-linux.yml").read_text(encoding="utf-8")
        )

        self.assertEqual(
            workflow["labels"], {"type": "exec", "platform": "linux/amd64"}
        )
        self.assertEqual(workflow["depends_on"], ["test-linux"])
        self.assertEqual(len(workflow["steps"]), 1)
        step = workflow["steps"][0]
        self.assertEqual(step["name"], "e2e-linux")
        self.assertEqual(step["commands"], ["make test-e2e"])
        self.assertEqual(set(step["when"]["event"]), {"push", "tag", "cron"})
        self.assertEqual(
            step["environment"],
            {
                "CODENAME": {"from_secret": "codename"},
                "DEV_REGISTRY": {"from_secret": "dev_registry"},
            },
        )

    def test_publication_waits_for_unit_and_e2e_workflows(self):
        workflow = yaml.safe_load(
            (ROOT / ".woodpecker" / "build-linux.yml").read_text(encoding="utf-8")
        )

        self.assertEqual(set(workflow["depends_on"]), {"test-linux", "e2e-linux"})

    def test_make_e2e_entry_point_is_separate_from_the_existing_test_target(self):
        e2e = subprocess.run(
            ["make", "-n", "test-e2e"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        regular = subprocess.run(
            ["make", "-n", "test"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )

        self.assertIn("tests/kind_e2e.py", e2e.stdout)
        self.assertNotIn("podman build", e2e.stdout)
        self.assertNotIn("kind_e2e.py", regular.stdout)

    def test_make_major_upgrade_e2e_target_is_separate(self):
        upgrade = subprocess.run(
            ["make", "-n", "test-e2e-upgrade"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        regular = subprocess.run(
            ["make", "-n", "test-e2e"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        harness = (ROOT / "tests" / "kind_pg_upgrade_e2e.py").read_text(
            encoding="utf-8"
        )
        makefile = (ROOT / "Makefile").read_text(encoding="utf-8")

        self.assertIn("tests/kind_pg_upgrade_e2e.py", upgrade.stdout)
        self.assertIn("E2E_UPGRADE_TIMEOUT ?= 60m", makefile)
        self.assertNotIn("kind_pg_upgrade_e2e.py", regular.stdout)
        self.assertIn('"PG_MAJOR=19"', harness)
        self.assertIn('"PG_MINOR=0"', harness)
        self.assertIn('"PRELOAD_STACK_VERSION=18.6"', harness)

    def test_major_upgrade_e2e_entrypoint_imports_the_shared_harness(self):
        environment = dict(os.environ)
        environment.pop("CODENAME", None)
        environment.pop("DEV_REGISTRY", None)
        result = subprocess.run(
            [sys.executable, "tests/kind_pg_upgrade_e2e.py"],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        combined = result.stdout + result.stderr

        self.assertNotIn("ModuleNotFoundError", combined)
        self.assertIn("Missing required environment variables", combined)

    def _run_fake_timeout_make(self, overrides=(), timeout_version=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        binary = root / "bin"
        binary.mkdir()
        timeout_log = root / "timeout-args"
        python_marker = root / "python-executed"
        (binary / "timeout").write_text(
            "#!/bin/sh\n"
            "if [ \"${1:-}\" = \"--version\" ]; then\n"
            "  printf '%s\\n' \"$FAKE_TIMEOUT_VERSION\"\n"
            "  exit 0\n"
            "fi\n"
            "printf '%s\\n' \"$@\" > \"$TIMEOUT_LOG\"\n",
            encoding="utf-8",
        )
        (binary / "python3").write_text(
            "#!/bin/sh\n"
            "printf 'unexpected direct harness execution\\n' > \"$PYTHON_MARKER\"\n"
            "exit 97\n",
            encoding="utf-8",
        )
        for tool in ("timeout", "python3"):
            (binary / tool).chmod(0o700)
        environ = dict(os.environ)
        environ.update(
            PATH=str(binary) + os.pathsep + environ.get("PATH", ""),
            CODENAME="fake-codename",
            DEV_REGISTRY="registry.example",
            FAKE_TIMEOUT_VERSION=timeout_version or "timeout (GNU coreutils) 9.5",
            TIMEOUT_LOG=str(timeout_log),
            PYTHON_MARKER=str(python_marker),
        )
        result = subprocess.run(
            ["make", "test-e2e", *overrides],
            cwd=ROOT,
            env=environ,
            capture_output=True,
            text=True,
        )
        return result, timeout_log, python_marker

    def test_make_e2e_uses_gnu_sigint_timeout_with_configurable_grace(self):
        cases = (
            ((), ["--signal=INT", "--kill-after=5m", "45m"]),
            (
                ["E2E_TIMEOUT=12m", "E2E_KILL_AFTER=90s"],
                ["--signal=INT", "--kill-after=90s", "12m"],
            ),
        )
        for overrides, prefix in cases:
            with self.subTest(overrides=overrides):
                result, timeout_log, python_marker = self._run_fake_timeout_make(
                    overrides
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    timeout_log.read_text(encoding="utf-8").splitlines(),
                    [*prefix, "python3", "tests/kind_e2e.py"],
                )
                self.assertFalse(python_marker.exists())

    def test_make_e2e_preflights_gnu_timeout_before_harness_execution(self):
        result, timeout_log, python_marker = self._run_fake_timeout_make(
            timeout_version="timeout (BusyBox) 1.36.1"
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GNU timeout", result.stderr)
        self.assertFalse(timeout_log.exists())
        self.assertFalse(python_marker.exists())


class CommandRunnerTests(unittest.TestCase):
    def test_run_captures_text_with_the_explicit_environment(self):
        result = kind_e2e.CommandRunner().run(
            [
                sys.executable,
                "-c",
                "import os; print(os.environ['ONLY_TEST_VALUE'])",
            ],
            env={"ONLY_TEST_VALUE": "captured"},
            timeout=5,
        )

        self.assertEqual(result.stdout.strip(), "captured")
        self.assertIsInstance(result.stdout, str)

    def test_run_streams_the_exact_stdin_file_bytes(self):
        payload = b"\x00docker-archive\xff\nbytes"
        with tempfile.TemporaryDirectory() as temporary:
            archive = Path(temporary) / "image.tar"
            archive.write_bytes(payload)
            try:
                result = kind_e2e.CommandRunner().run(
                    [
                        sys.executable,
                        "-c",
                        "import sys; print(sys.stdin.buffer.read().hex())",
                    ],
                    env={},
                    timeout=5,
                    stdin_path=archive,
                )
            except TypeError as error:
                self.fail(f"CommandRunner does not accept a stdin file: {error}")

        self.assertEqual(result.stdout.strip(), payload.hex())
        self.assertIsInstance(result.stdout, str)

    def test_run_propagates_nonzero_exit_and_timeout(self):
        runner = kind_e2e.CommandRunner()
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            runner.run(
                [sys.executable, "-c", "import sys; print('bad'); sys.exit(9)"],
                env={},
                timeout=5,
            )
        self.assertEqual(failure.exception.returncode, 9)
        self.assertEqual(failure.exception.stdout.strip(), "bad")

        with self.assertRaises(subprocess.TimeoutExpired):
            runner.run(
                [sys.executable, "-c", "import time; time.sleep(2)"],
                env={},
                timeout=1,
            )


class RunConfigTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.environ = {
            "CODENAME": "bookworm",
            "DEV_REGISTRY": "registry.example",
            "CI_COMMIT_SHA": "a" * 40,
            "TMPDIR": str(self.root),
        }

    def test_required_inputs_are_validated_before_work_directory_creation(self):
        for name in ("CODENAME", "DEV_REGISTRY"):
            with self.subTest(name=name):
                environ = self.environ.copy()
                environ[name] = ""
                with self.assertRaisesRegex(ValueError, name):
                    kind_e2e.RunConfig.from_env(environ, ROOT, 101)
                self.assertEqual(list(self.root.iterdir()), [])

    def test_commit_and_pid_produce_unique_owned_names_and_image_coordinates(self):
        first = kind_e2e.RunConfig.from_env(self.environ, ROOT, 101)
        other_environ = self.environ.copy()
        other_environ["CI_COMMIT_SHA"] = "b" * 40
        second = kind_e2e.RunConfig.from_env(other_environ, ROOT, 202)

        self.assertEqual(first.run_id, "walg-e2e-aaaaaaaaaaaa-101")
        self.assertEqual(first.cluster_name, "walg-e2e-aaaaaaaaaaaa-101")
        self.assertEqual(first.image_tag, "e2e-aaaaaaaaaaaa-101")
        self.assertEqual(
            first.image, "registry.example/drycc/database:e2e-aaaaaaaaaaaa-101"
        )
        for attribute in (
            "run_id",
            "cluster_name",
            "image_tag",
            "image",
            "source_namespace",
            "latest_namespace",
            "pitr_namespace",
            "storage_namespace",
            "archive_path",
            "work_directory",
        ):
            self.assertNotEqual(getattr(first, attribute), getattr(second, attribute))
        self.assertFalse(first.work_directory.exists())
        with self.assertRaises(FrozenInstanceError):
            first.cluster_name = "adopt-some-other-cluster"


class HarnessTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.fake_bin = self.root / "host-bin"
        self.fake_bin.mkdir()
        self.work_root = self.root / "work"
        self.work_root.mkdir()
        self.log = self.root / "calls.jsonl"
        for tool in ("kubectl", "helm", "podman", "kind", "make"):
            self._install_fake(tool)
        self.environ = {
            "PATH": str(self.fake_bin),
            "HOME": str(self.root),
            "TMPDIR": str(self.work_root),
            "CODENAME": "codename-DO-NOT-PRINT",
            "DEV_REGISTRY": "registry-DO-NOT-PRINT.example",
            "CI_COMMIT_SHA": "c" * 40,
            "FAKE_LOG": str(self.log),
        }

    def _install_fake(self, tool):
        path = self.fake_bin / tool
        path.write_text(FAKE_TOOL, encoding="utf-8")
        path.chmod(0o700)

    def _config(self, pid=4242):
        return kind_e2e.RunConfig.from_env(self.environ, ROOT, pid)

    def _calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def _assert_no_cluster_or_build_mutation(self):
        for call in self._calls():
            args = call["args"]
            self.assertFalse(
                call["tool"] == "kind" and args[:2] == ["create", "cluster"],
                call,
            )
            self.assertFalse(
                call["tool"] == "podman" and args[:1] == ["build"], call
            )
            self.assertFalse(
                call["tool"] == "make" and "podman-build" in args, call
            )

    def _run_main(self, **updates):
        environ = self.environ.copy()
        environ.update(updates)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.dict(kind_e2e.os.environ, environ, clear=True):
            with redirect_stdout(stdout), redirect_stderr(stderr):
                result = kind_e2e.main()
        return result, stdout.getvalue(), stderr.getvalue()

    def test_missing_required_inputs_and_tools_fail_before_mutation(self):
        cases = ("CODENAME", "DEV_REGISTRY", "kubectl", "helm", "podman")
        for case in cases:
            with self.subTest(case=case):
                if case in ("CODENAME", "DEV_REGISTRY"):
                    result, _, error = self._run_main(**{case: ""})
                else:
                    path = self.fake_bin / case
                    path.unlink()
                    try:
                        result, _, error = self._run_main()
                    finally:
                        self._install_fake(case)
                self.assertNotEqual(result, 0)
                self.assertIn(case, error)
                self._assert_no_cluster_or_build_mutation()
                self.assertEqual(list(self.work_root.iterdir()), [])

    def test_absent_kind_downloads_latest_and_uses_the_run_local_binary(self):
        (self.fake_bin / "kind").unlink()
        downloads = []
        environ = dict(self.environ)
        environ["FAKE_KIND_VERSION"] = "kind v0.31.0"
        environ["FAKE_LOG_EXECUTABLE"] = "1"

        def download(url, destination):
            downloads.append((url, destination))
            destination.write_text(FAKE_TOOL, encoding="utf-8")

        config = self._config()
        harness = kind_e2e.E2EHarness(
            config, environ=environ, downloader=download
        )
        try:
            with mock.patch.object(kind_e2e.platform, "system", return_value="Linux"):
                with mock.patch.object(
                    kind_e2e.platform, "machine", return_value="x86_64"
                ):
                    harness.preflight()
            installed = config.bin_directory / "kind"
            self.assertTrue(installed.is_file())
            self.assertTrue(os.access(installed, os.X_OK))
            self.assertEqual(
                downloads,
                [
                    (
                        "https://github.com/kubernetes-sigs/kind/releases/"
                        "latest/download/kind-linux-amd64",
                        installed,
                    )
                ],
            )
            self.assertEqual(harness.resolved_versions["kind"], "v0.31.0")
            version_calls = [
                call
                for call in self._calls()
                if call["tool"] == "kind" and call["args"][:1] == ["version"]
            ]
            self.assertEqual(len(version_calls), 1)
            self.assertEqual(version_calls[0]["executable"], str(installed))
            self.assertFalse((self.fake_bin / "kind").exists())
            self._assert_no_cluster_or_build_mutation()
        finally:
            harness.cleanup()
        self.assertFalse(config.work_directory.exists())

    def test_kind_bootstrap_download_failure_is_fatal(self):
        (self.fake_bin / "kind").unlink()
        config = self._config()

        def fail_download(_url, _destination):
            raise OSError("network unavailable")

        harness = kind_e2e.E2EHarness(
            config, environ=self.environ, downloader=fail_download
        )
        try:
            with mock.patch.object(kind_e2e.platform, "system", return_value="Linux"):
                with mock.patch.object(
                    kind_e2e.platform, "machine", return_value="x86_64"
                ):
                    with self.assertRaisesRegex(
                        kind_e2e.PreflightError, "download kind"
                    ):
                        harness.preflight()
        finally:
            harness.cleanup()

        self.assertEqual(self._calls(), [])
        self.assertFalse((self.fake_bin / "kind").exists())
        self.assertFalse(config.work_directory.exists())
        self._assert_no_cluster_or_build_mutation()

    def test_host_kind_different_version_is_authoritative_without_download(self):
        downloads = []
        environ = dict(self.environ)
        environ["FAKE_KIND_VERSION"] = "kind v0.29.0"
        environ["FAKE_LOG_EXECUTABLE"] = "1"
        config = self._config()
        harness = kind_e2e.E2EHarness(
            config,
            environ=environ,
            downloader=lambda url, destination: downloads.append(
                (url, destination)
            ),
        )
        try:
            harness.preflight()
        finally:
            harness.cleanup()

        self.assertEqual(downloads, [])
        self.assertEqual(harness.resolved_versions["kind"], "v0.29.0")
        version_calls = [
            call
            for call in self._calls()
            if call["tool"] == "kind" and call["args"][:1] == ["version"]
        ]
        self.assertEqual(len(version_calls), 1)
        self.assertEqual(
            version_calls[0]["executable"], str(self.fake_bin / "kind")
        )
        self.assertTrue((self.fake_bin / "kind").exists())
        self.assertFalse(config.work_directory.exists())
        self._assert_no_cluster_or_build_mutation()

    def test_malformed_host_kind_version_fails_clearly(self):
        config = self._config()
        harness = kind_e2e.E2EHarness(
            config,
            environ=dict(self.environ, FAKE_KIND_VERSION="kind not-a-version"),
        )
        try:
            with self.assertRaisesRegex(kind_e2e.PreflightError, "malformed"):
                harness.preflight()
        finally:
            harness.cleanup()

        self.assertFalse(config.work_directory.exists())
        self._assert_no_cluster_or_build_mutation()

    def test_preexisting_owned_cluster_name_is_refused_and_never_deleted(self):
        own_name = f"walg-e2e-{'c' * 12}-{os.getpid()}"
        result, _, error = self._run_main(
            FAKE_KIND_CLUSTERS=f"somebody-elses-cluster\n{own_name}"
        )

        self.assertNotEqual(result, 0)
        self.assertIn("already exists", error)
        self.assertFalse(
            any(call["args"][:1] == ["delete"] for call in self._calls())
        )
        self._assert_no_cluster_or_build_mutation()
        self.assertEqual(list(self.work_root.iterdir()), [])

    def test_main_succeeds_only_after_the_complete_run_returns(self):
        with mock.patch.object(kind_e2e.E2EHarness, "run") as run:
            result, _, error = self._run_main()

        self.assertEqual(result, 0)
        self.assertEqual(error, "")
        run.assert_called_once_with()
        self._assert_no_cluster_or_build_mutation()
        self.assertEqual(list(self.work_root.iterdir()), [])

    def test_cleanup_failure_after_a_successful_run_is_nonzero(self):
        config = self._config()
        with mock.patch.object(kind_e2e.E2EHarness, "run", autospec=True) as run:
            def own_cluster(harness):
                harness._tools = {"kind": "kind"}
                harness._cluster_created = True
            run.side_effect = own_cluster
            result, output, error = self._run_main(FAKE_CLEANUP_FAILURE="1")

        self.assertEqual(result, 1)
        self.assertIn("cleanup failed", (output + error).lower())
        delete_calls = [
            call for call in self._calls()
            if call["tool"] == "kind" and call["args"][:1] == ["delete"]
        ]
        own_name = f"walg-e2e-{'c' * 12}-{os.getpid()}"
        self.assertEqual(
            delete_calls,
            [{
                "tool": "kind",
                "args": ["delete", "cluster", "--name", own_name],
            }],
        )

    def test_keyboard_interrupt_is_sanitized_nonzero_and_cleans_owned_resources(self):
        real_preflight = kind_e2e.E2EHarness.preflight

        def interrupt_with_owned_cluster(harness):
            real_preflight(harness)
            harness._cluster_created = True
            raise KeyboardInterrupt()

        with mock.patch.object(
            kind_e2e.E2EHarness, "run", new=interrupt_with_owned_cluster
        ):
            try:
                result, output, error = self._run_main()
            except KeyboardInterrupt:
                self.fail("KeyboardInterrupt escaped main's sanitized failure path")

        combined = output + error
        self.assertNotEqual(result, 0)
        self.assertIn("KeyboardInterrupt", combined)
        self.assertNotIn(self.environ["CODENAME"], combined)
        self.assertNotIn(self.environ["DEV_REGISTRY"], combined)
        self.assertNotRegex(combined.lower(), r"password|token|secret")
        self.assertLessEqual(len(combined), 24000)
        own_name = f"walg-e2e-{'c' * 12}-{os.getpid()}"
        deletes = [
            call
            for call in self._calls()
            if call["tool"] == "kind" and call["args"][:1] == ["delete"]
        ]
        self.assertEqual(
            deletes,
            [{
                "tool": "kind",
                "args": ["delete", "cluster", "--name", own_name],
            }],
        )
        self.assertEqual(list(self.work_root.iterdir()), [])

    def test_every_scenario_stage_failure_is_nonzero_and_cleans_only_owned_resources(self):
        stages = [
            "preflight",
            "build_and_load_image",
            "create_cluster_and_storage",
            "install_source_cluster",
            "seed_and_verify_source",
            "run_source_backup",
            "prepare_restore_timeline",
            "restore_latest",
            "restore_pitr",
            "rebuild_replica_pvc",
        ]
        backup = kind_e2e.BackupEvidence(
            name="base_000000010000000000000004",
            finish_time=datetime(2026, 12, 4, 3, 5, tzinfo=timezone.utc),
            wal_json={},
        )
        target = datetime(2026, 12, 4, 3, 6, 30, tzinfo=timezone.utc)
        real_preflight = kind_e2e.E2EHarness.preflight

        for failed in stages:
            with self.subTest(stage=failed):
                self.log.write_text("", encoding="utf-8")
                events = []

                def stage_effect(harness, *args, _name=None, **kwargs):
                    name = _name
                    events.append(name)
                    if name == "build_and_load_image":
                        # A failed build may have partially created its owned cluster.
                        harness._cluster_created = True
                    if name == failed:
                        raise RuntimeError(
                            f"injected {name} failure\npassword="
                            + self.environ["CODENAME"]
                        )
                    if name == "preflight":
                        real_preflight(harness)
                        return None
                    if name == "build_and_load_image":
                        harness.image_versions.update(
                            postgres="18.6", patroni="4.1.5", **{"wal-g": "3.0.11"}
                        )
                        return harness.config.image
                    if name == "run_source_backup":
                        return backup
                    if name == "prepare_restore_timeline":
                        return target
                    return None

                with ExitStack() as stack:
                    for name in stages:
                        stack.enter_context(
                            mock.patch.object(
                                kind_e2e.E2EHarness,
                                name,
                                autospec=True,
                                side_effect=lambda *args, _name=name, **kwargs: (
                                    stage_effect(*args, _name=_name, **kwargs)
                                ),
                            )
                        )
                    result, output, error = self._run_main()

                self.assertEqual(result, 1)
                self.assertEqual(events, stages[: stages.index(failed) + 1])
                combined = output + error
                self.assertIn(f"injected {failed} failure", combined)
                self.assertNotIn(self.environ["CODENAME"], combined)
                self.assertNotIn(self.environ["DEV_REGISTRY"], combined)
                deletes = [
                    call for call in self._calls()
                    if call["tool"] == "kind" and call["args"][:1] == ["delete"]
                ]
                if stages.index(failed) >= stages.index("build_and_load_image"):
                    own_name = f"walg-e2e-{'c' * 12}-{os.getpid()}"
                    self.assertEqual(
                        deletes,
                        [{
                            "tool": "kind",
                            "args": ["delete", "cluster", "--name", own_name],
                        }],
                    )
                else:
                    self.assertEqual(deletes, [])
                self.assertEqual(list(self.work_root.iterdir()), [])

    def test_host_kind_v0_29_0_succeeds_and_records_the_actual_version(self):
        config = self._config()
        harness = kind_e2e.E2EHarness(
            config,
            environ=dict(self.environ, FAKE_KIND_VERSION="kind v0.29.0"),
        )
        try:
            harness.preflight()
        finally:
            harness.cleanup()

        self.assertEqual(harness.resolved_versions["kind"], "v0.29.0")
        self._assert_no_cluster_or_build_mutation()
        self.assertEqual(list(self.work_root.iterdir()), [])

    def test_podman_cgroup_probe_uses_the_current_plural_info_field(self):
        environ = self.environ.copy()
        environ["FAKE_PODMAN_PLURAL_CGROUP"] = "1"
        config = kind_e2e.RunConfig.from_env(environ, ROOT, 4343)
        harness = kind_e2e.E2EHarness(config, environ=environ)
        try:
            harness.preflight()
        finally:
            harness.cleanup()

        cgroup_calls = [
            call for call in self._calls()
            if call["tool"] == "podman"
            and call["args"][:2] == ["info", "--format"]
            and "Cgroup" in call["args"][-1]
        ]
        self.assertEqual(
            [call["args"][-1] for call in cgroup_calls],
            ["{{.Host.CgroupsVersion}}"],
        )

    def test_command_failure_is_nonzero_and_sanitized(self):
        result, output, error = self._run_main(FAKE_FAIL_TOOL="podman")

        self.assertNotEqual(result, 0)
        combined = output + error
        self.assertNotIn(self.environ["CODENAME"], combined)
        self.assertNotIn(self.environ["DEV_REGISTRY"], combined)
        self.assertNotRegex(combined.lower(), r"password|token|secret")
        self._assert_no_cluster_or_build_mutation()
        self.assertEqual(list(self.work_root.iterdir()), [])

    def test_main_bounds_primary_and_cleanup_failure_output(self):
        real_preflight = kind_e2e.E2EHarness.preflight

        def preflight_with_owned_cluster(harness):
            # The disconnected scenarios cannot create a cluster yet. Mark the
            # fake cluster owned so main exercises its real cleanup subprocess.
            harness._cluster_created = True
            real_preflight(harness)

        with mock.patch.object(
            kind_e2e.E2EHarness, "preflight", new=preflight_with_owned_cluster
        ):
            result, output, error = self._run_main(
                FAKE_FAIL_TOOL="kubectl",
                FAKE_FAILURE_SIZE="25000",
                FAKE_CLEANUP_FAILURE="1",
                FAKE_CLEANUP_FAILURE_SIZE="25000",
            )

        combined = output + error
        self.assertEqual(result, 1)
        self.assertTrue(
            0 < len(combined) <= 24000,
            f"failure output was {len(combined)} characters, above the 24000 limit",
        )
        self.assertLessEqual(max(map(len, combined.splitlines())), 4000)
        self.assertIn("truncated", combined.lower())
        self.assertIn("CalledProcessError", combined)
        self.assertIn("Owned kind cluster cleanup failed", combined)
        self.assertNotIn(self.environ["CODENAME"], combined)
        self.assertNotIn(self.environ["DEV_REGISTRY"], combined)
        self.assertTrue(
            any(
                call["tool"] == "kind" and call["args"][:1] == ["delete"]
                for call in self._calls()
            )
        )
        self._assert_no_cluster_or_build_mutation()

    def test_main_redacts_unlabeled_byte_secrets_for_lowercase_environment(self):
        secret = "raw-π-雪-DO-NOT-PRINT"
        escaped_secret = repr(secret.encode("utf-8"))[2:-1]
        unicode_escaped_secret = secret.encode("unicode_escape").decode("ascii")
        for name in (
            "password",
            "token",
            "secret",
            "credential",
            "access-key",
            "access_key",
        ):
            for error_kind in ("timeout", "called-process"):
                with self.subTest(name=name, error_kind=error_kind):
                    stdout = b"unlabeled-stdout-" + secret.encode("utf-8")
                    stderr = b"unlabeled-stderr-" + secret.encode("utf-8")
                    if error_kind == "timeout":
                        failure = subprocess.TimeoutExpired(
                            ["fake-tool"], 1, output=stdout, stderr=stderr
                        )
                    else:
                        failure = subprocess.CalledProcessError(
                            9, ["fake-tool"], output=stdout, stderr=stderr
                        )
                    with mock.patch.object(
                        kind_e2e.E2EHarness, "preflight", side_effect=failure
                    ):
                        result, output, error = self._run_main(**{name: secret})

                    combined = output + error
                    self.assertNotEqual(result, 0)
                    self.assertNotIn(secret, combined)
                    self.assertNotIn(escaped_secret, combined)
                    self.assertNotIn(unicode_escaped_secret, combined)

    def test_cleanup_deletes_only_the_owned_cluster_and_owned_work_tree(self):
        unrelated = self.root / "unrelated-work"
        unrelated.mkdir()
        config = self._config()
        harness = kind_e2e.E2EHarness(config, environ=self.environ)
        harness.preflight()
        harness._cluster_created = True
        (config.work_directory / "values.yaml").write_text("test", encoding="utf-8")

        harness.cleanup()
        delete_calls = [
            call
            for call in self._calls()
            if call["tool"] == "kind" and call["args"][:1] == ["delete"]
        ]
        self.assertEqual(
            delete_calls,
            [
                {
                    "tool": "kind",
                    "args": ["delete", "cluster", "--name", config.cluster_name],
                }
            ],
        )
        self.assertFalse(config.work_directory.exists())
        self.assertTrue(unrelated.is_dir())
        self.assertFalse(
            any(call["tool"] == "podman" and "rm" in call["args"] for call in self._calls())
        )

        call_count = len(self._calls())
        harness.cleanup()
        self.assertEqual(len(self._calls()), call_count)

    def test_diagnostics_are_bounded_sanitized_and_limited_to_owned_namespaces(self):
        config = self._config()
        harness = kind_e2e.E2EHarness(config, environ=self.environ)
        generated_password = kind_e2e.secrets.token_hex(24)
        harness._database_credentials = {"superuserPassword": generated_password}
        harness._register_sensitive(generated_password)
        try:
            harness.preflight()
            harness._cluster_created = True
            diagnostics = harness.diagnostics()
        finally:
            harness.cleanup()

        self.assertLessEqual(len(diagnostics), 24000)
        self.assertNotIn(self.environ["CODENAME"], diagnostics)
        self.assertNotIn(self.environ["DEV_REGISTRY"], diagnostics)
        self.assertNotRegex(diagnostics.lower(), r"password|token|secret")
        self.assertFalse(generated_password in diagnostics)
        self.assertFalse(generated_password in repr(self._calls()))
        owned = {
            config.source_namespace,
            config.latest_namespace,
            config.pitr_namespace,
            config.storage_namespace,
        }
        describe = []
        patroni = []
        for call in self._calls():
            if call["tool"] != "kubectl":
                continue
            args = call["args"]
            if "logs" in args or "describe" in args or "patronictl" in args:
                namespace = args[args.index("--namespace") + 1]
                self.assertIn(namespace, owned)
            if args[:2] == ["describe", "pod"]:
                describe.append(call)
            if "patronictl" in args:
                patroni.append(call)
                self.assertEqual(
                    args[args.index("--") + 1 :],
                    [
                        "init-stack",
                        "patronictl",
                        "list",
                        "drycc-database",
                        "--format",
                        "json",
                    ],
                )
            self.assertNotIn("env", args)
            self.assertNotIn("--values", args)
            self.assertNotIn(args[:2], (["get", "secret"], ["get", "secrets"]))
        self.assertTrue(describe)
        self.assertTrue(patroni)
        for call in describe:
            self.assertEqual(call["args"][2], "drycc-database-0")

    def test_diagnostic_probe_failures_do_not_hide_the_primary_failure(self):
        real_preflight = kind_e2e.E2EHarness.preflight

        def fail_with_owned_cluster(harness):
            real_preflight(harness)
            harness._cluster_created = True
            raise RuntimeError("injected primary scenario failure")

        with mock.patch.object(
            kind_e2e.E2EHarness, "run", new=fail_with_owned_cluster
        ):
            result, output, error = self._run_main(FAKE_DIAGNOSTIC_FAIL="1")

        combined = output + error
        self.assertNotEqual(result, 0)
        self.assertIn("injected primary scenario failure", combined)
        self.assertIn("diagnostic probe failed", combined)
        self.assertNotIn(self.environ["CODENAME"], combined)
        self.assertNotIn(self.environ["DEV_REGISTRY"], combined)
        self.assertNotRegex(combined.lower(), r"password|token|secret")
        self.assertLessEqual(len(combined), 24000)
        self.assertEqual(list(self.work_root.iterdir()), [])


def _validate_fake_sql_boundary(args):
    """Model the Pod's SCRAM-only boundary for superuser psql commands."""

    if Path(args[0]).name != "kubectl" or "--" not in args:
        return
    command = args[args.index("--") + 1 :]
    if command[:2] == ["init-stack", "psql"]:
        raise AssertionError(
            "direct init-stack psql assumes a trusted local socket instead of SCRAM"
        )
    if command[:3] != ["init-stack", "bash", "-c"] or command[4:5] != ["psql"]:
        return
    if len(command) != 7:
        raise AssertionError("superuser psql must receive database and SQL positionally")
    script = command[3]
    required = (
        "set -euo pipefail",
        'export PGPASSWORD="$DRYCC_DATABASE_SUPERUSER_PASSWORD"',
        "exec psql -X -w -A -t -q -v ON_ERROR_STOP=1",
        "--host=127.0.0.1",
        '--username="$DRYCC_DATABASE_SUPERUSER"',
        '--dbname="$1"',
        '--command="$2"',
    )
    missing = [fragment for fragment in required if fragment not in script]
    if missing:
        raise AssertionError(f"invalid authenticated psql script; missing {missing}")


class FakeProcessBoundary:
    """Scripted CommandRunner boundary; no host tool or network is executed."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def run(self, args, *, env, timeout, stdin_path=None):
        call = {
            "args": list(args),
            "env": dict(env),
            "timeout": timeout,
            "stdin": (
                Path(stdin_path).read_bytes() if stdin_path is not None else None
            ),
        }
        self.calls.append(call)
        _validate_fake_sql_boundary(list(args))
        result = self.handler(list(args))
        if isinstance(result, BaseException):
            raise result
        return subprocess.CompletedProcess(args, 0, result or "", "")


class SourceScenario:
    """Complete fake responses for the real source orchestration code."""

    def __init__(self, root, pid=7000):
        self.environ = {
            "CODENAME": "bookworm",
            "DEV_REGISTRY": "registry.example",
            "CI_COMMIT_SHA": "d" * 40,
            "TMPDIR": str(root),
            "PATH": "/not-used-by-the-fake-runner",
        }
        self.config = kind_e2e.RunConfig.from_env(self.environ, ROOT, pid)
        self.config.work_directory.mkdir()
        self.config.bin_directory.mkdir()
        self.image_outputs = {
            "postgres": "postgres (PostgreSQL) 18.6 (Debian 18.6-1)\n",
            "patroni": "patroni 4.1.5\n",
            "wal-g": "wal-g version v3.0.11\tfake-build\n",
        }
        self.pod_cidr = "10.244.0.0/16"
        self.failed_s3_jobs = set()
        self.readiness_pending_polls = 0
        self.empty_bucket_output = "0\n"
        self.backup_created = False
        self.backup_list_calls = 0
        self.backup_status = {
            "succeeded": 1,
            "conditions": [{"type": "Complete", "status": "True"}],
        }
        self.overlapping_backup = False
        self.old_backup = self.backup_record("base_000000010000000000000002")
        self.new_backup = self.backup_record("base_000000010000000000000004")
        self.backup_after = [self.old_backup, self.new_backup]
        self.wal_show = [
            {
                "id": 1,
                "start_segment": "000000010000000000000002",
                "end_segment": "000000010000000000000004",
                "segments_count": 3,
                "status": "OK",
                "backups": [self.new_backup],
            }
        ]
        self.wal_verify = {
            "integrity": {"status": "OK", "details": []},
            "timeline": {
                "status": "OK",
                "details": {
                    "current_timeline_id": 1,
                    "highest_storage_timeline_id": 1,
                },
            },
        }
        self.wal_switched = False
        self.archiver_progress = True
        self.restore_point_lsn = "0/3F00000\n"
        self.restore_point_error = None
        self.restore_point_markers = []
        self.archive_timeout = "5min"
        self.omit_archive_timeout_seconds = False
        self.primary_health = {
            "in_recovery": False,
            "archive_mode": "on",
            "archive_command": "/usr/share/scripts/wal-g/archive.sh %p",
            "streaming_replicas": 1,
            "active_physical_slots": 1,
        }
        self.replica_health = {
            "in_recovery": True,
            "receiver_status": "streaming",
            "receive_lsn": "0/3000000",
            "replay_lsn": "0/3000000",
        }
        self.scram_output = "t\n"
        self.replicator_output = json.dumps(
            {
                "username": "standby",
                "read_all_settings": True,
                "archive_mode": "on",
            }
        ) + "\n"
        self.application_output = json.dumps(
            {
                "app": "e2e_app",
                "in_recovery": False,
                "original_count": 1,
            }
        ) + "\n"
        self.patroni_leader_state = "running"
        self.patroni_replica_state = "streaming"
        self.image_override = None
        self.kind_load_error = None
        self.fallback_import_error = None
        self.chart_dependency_build_error = None
        self.chart_dependency_builds = []
        self.crictl_output = None
        self.node_image_output = "kindest/node:v1.33.1\n"
        self.node_image_error = None
        self.dependency_failures = {}
        self.dependency_host_image_ids = {
            kind_e2e.S3_SERVER_IMAGE: "1" * 64,
            kind_e2e.S3_CLIENT_IMAGE: "2" * 64,
        }
        self.dependency_crictl_image_ids = {}
        self.dependency_crictl_documents = {}
        self.archive_images = {}
        self.loading_image = None
        self.runner = FakeProcessBoundary(self.response)
        self.harness = kind_e2e.E2EHarness(
            self.config,
            runner=self.runner,
            environ=self.environ,
        )
        self.harness._preflight_complete = True
        self.harness._tools = {
            name: name for name in ("kubectl", "helm", "podman", "kind", "make")
        }
        self.harness.resolved_versions["kind"] = "v0.29.0"

    @staticmethod
    def backup_record(name):
        return {
            "backup_name": name,
            "start_time": "2026-12-04T03:00:00Z",
            "finish_time": "2026-12-04T03:05:00Z",
            "hostname": "drycc-database-0",
            "data_dir": "/data/postgresql",
            "pg_version": 180006,
            "start_lsn": "0/2000028",
            "finish_lsn": "0/2000138",
            "is_permanent": False,
            "system_identifier": "7520000000000000000",
            "wal_file_name": "000000010000000000000002",
        }

    @property
    def backup_job_name(self):
        return f"{self.config.run_id}-source-backup"

    def prepare_installed_source(self):
        self.harness._source_image = self.config.image
        self.harness._source_prefix = (
            f"s3://{self.config.run_id}/{self.config.source_namespace}/"
            "drycc-database/pg18"
        )
        self.harness._source_installed = True

    def prepare_seeded_source(self):
        self.prepare_installed_source()
        self.harness._primary_pod = "drycc-database-0"
        self.harness._replica_pod = "drycc-database-1"
        self.harness._source_seeded = True

    def image(self):
        return self.image_override or self.config.image

    @staticmethod
    def dependency_image_document(image, config_id):
        tagged = image.split("@", 1)[0]
        repository = tagged.rsplit(":", 1)[0]
        return {
            "status": {
                "id": "sha256:" + config_id,
                "repoTags": [tagged],
                # Docker archive import generates a local digest; it does not
                # preserve the original upstream manifest digest.
                "repoDigests": [f"{repository}@sha256:{'f' * 64}"],
            }
        }

    def job(self, name, namespace):
        storage_phase = next(
            (
                phase
                for phase in ("readiness", "create-bucket", "head-bucket", "verify-empty")
                if name.endswith("-s3-" + phase)
            ),
            None,
        )
        if storage_phase is not None:
            if storage_phase == "readiness" and self.readiness_pending_polls > 0:
                self.readiness_pending_polls -= 1
                status = {"active": 1}
            else:
                status = (
                    {
                        "failed": 1,
                        "conditions": [{"type": "Failed", "status": "True"}],
                    }
                    if storage_phase in self.failed_s3_jobs
                    else {
                        "succeeded": 1,
                        "conditions": [{"type": "Complete", "status": "True"}],
                    }
                )
            image = kind_e2e.S3_CLIENT_IMAGE.split("@", 1)[0]
            container_name = "s3-client"
        else:
            status = self.backup_status
            image = self.image()
            container_name = "drycc-database-cronjob-backup"
        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": name, "namespace": namespace, "uid": name + "-uid"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": container_name,
                                "image": image,
                                "imagePullPolicy": "IfNotPresent",
                            }
                        ]
                    }
                }
            },
            "status": status,
        }

    def response(self, args):
        tool = Path(args[0]).name
        action = args[1:]
        if tool == "helm" and action[:2] == ["dependency", "build"]:
            chart = Path(action[2])
            self.chart_dependency_builds.append(
                (str(chart), (chart / "Chart.yaml").is_file())
            )
            if self.chart_dependency_build_error is not None:
                return self.chart_dependency_build_error
        if tool == "podman" and action[:1] == ["run"]:
            entrypoint = action[action.index("--entrypoint") + 1]
            executable = action[-2] if entrypoint == "init-stack" else entrypoint
            return self.image_outputs[executable]
        if tool == "podman" and action[:1] == ["inspect"]:
            if self.node_image_error is not None:
                return self.node_image_error
            return self.node_image_output
        if tool == "podman" and action[:1] == ["pull"]:
            image = action[-1]
            return self.dependency_failures.get(("pull", image), "")
        if tool == "podman" and action[:2] == ["image", "inspect"]:
            image = action[-1]
            failure = self.dependency_failures.get(("inspect", image))
            if failure is not None:
                return failure
            image_id = self.dependency_host_image_ids.get(image, "")
            return image_id + "\n" if image_id else ""
        if tool == "podman" and action[:1] == ["tag"]:
            image = action[1]
            failure = self.dependency_failures.get(("tag", image))
            if failure is not None:
                return failure
            return ""
        if tool == "podman" and action[:1] == ["save"]:
            image = action[-1]
            failure = self.dependency_failures.get(("save", image))
            if failure is not None:
                return failure
            archive = Path(action[action.index("--output") + 1])
            self.archive_images[str(archive)] = image
            archive.write_text("fake docker archive", encoding="utf-8")
            return ""
        if tool == "kind" and action[:2] == ["load", "image-archive"]:
            archive = action[2]
            self.loading_image = self.archive_images.get(archive)
            failure = self.dependency_failures.get(("load", self.loading_image))
            if failure is not None:
                return failure
            if self.kind_load_error is not None:
                return self.kind_load_error
        if tool == "podman" and action[:1] == ["exec"]:
            if "ctr" in action:
                failure = self.dependency_failures.get(("import", self.loading_image))
                if failure is not None:
                    return failure
                if self.fallback_import_error is not None:
                    return self.fallback_import_error
            if "crictl" in action and "inspecti" in action:
                image = action[-1]
                failure = self.dependency_failures.get(("verify", image))
                if failure is not None:
                    return failure
                pinned = next(
                    (
                        candidate
                        for candidate in self.dependency_host_image_ids
                        if candidate.split("@", 1)[0] == image
                    ),
                    image,
                )
                host_id = self.dependency_host_image_ids.get(pinned, "")
                config_id = self.dependency_crictl_image_ids.get(image, host_id)
                document = self.dependency_crictl_documents.get(image)
                if document is None:
                    document = self.dependency_image_document(image, config_id)
                return json.dumps(document)
            if "crictl" in action:
                if self.crictl_output is not None:
                    return self.crictl_output
                return (
                    "IMAGE TAG IMAGE ID SIZE\n"
                    f"{self.config.image_repository} {self.config.image_tag} "
                    "sha256:fake 1MB\n"
                )
            return ""
        if tool == "kubectl" and action[:2] == ["get", "nodes"]:
            return json.dumps({"items": [{"spec": {"podCIDR": self.pod_cidr}}]})
        if tool == "kubectl" and action[:2] == ["get", "job"]:
            return json.dumps(self.job(action[2], self.config.source_namespace))
        if tool == "kubectl" and action[:2] == ["get", "jobs"]:
            items = []
            if self.overlapping_backup and not self.backup_created:
                items.append(
                    {
                        "metadata": {"name": "scheduled-backup"},
                        "spec": {
                            "template": {
                                "spec": {
                                    "containers": [
                                        {"name": "drycc-database-cronjob-backup"}
                                    ]
                                }
                            }
                        },
                        "status": {"active": 1},
                    }
                )
            if self.backup_created:
                items.append(self.job(self.backup_job_name, self.config.source_namespace))
            return json.dumps({"items": items})
        if tool == "kubectl" and action[:2] == ["create", "job"]:
            self.backup_created = True
            return ""
        if tool == "kubectl" and action[:2] == ["get", "pods"]:
            selector = action[action.index("--selector") + 1]
            if selector.startswith("job-name="):
                names = [self.backup_job_name + "-pod"]
                container_name = "drycc-database-cronjob-backup"
            else:
                names = ["drycc-database-0", "drycc-database-1"]
                container_name = "drycc-database"
            return json.dumps(
                {
                    "items": [
                        {
                            "metadata": {"name": name},
                            "spec": {
                                "containers": [
                                    {
                                        "name": container_name,
                                        "image": self.image(),
                                        "imagePullPolicy": "IfNotPresent",
                                    }
                                ]
                            },
                            "status": {
                                "phase": "Running",
                                "containerStatuses": [{"ready": True}],
                            },
                        }
                        for name in names
                    ]
                }
            )
        if tool == "kubectl" and action[:2] in (["get", "statefulset"], ["get", "cronjob"]):
            return json.dumps(self.workload(action[1]))
        if tool == "kubectl" and action[:1] == ["logs"]:
            name = action[1]
            if name.startswith("job/"):
                name = name[4:]
            if name.endswith("-s3-verify-empty"):
                return self.empty_bucket_output
            return ""
        if tool == "kubectl" and action[:1] == ["exec"]:
            return self.exec_response(action[action.index("--") + 1 :])
        return ""

    def workload(self, kind):
        pod_spec = {
            "containers": [
                {
                    "name": "drycc-database",
                    "image": self.image(),
                    "imagePullPolicy": "IfNotPresent",
                },
                {
                    "name": "drycc-database-metrics",
                    "image": self.image(),
                    "imagePullPolicy": "IfNotPresent",
                },
            ]
        }
        if kind == "cronjob":
            pod_spec["containers"] = [
                {
                    "name": "drycc-database-cronjob-backup",
                    "image": self.image(),
                    "imagePullPolicy": "IfNotPresent",
                }
            ]
            return {"spec": {"jobTemplate": {"spec": {"template": {"spec": pod_spec}}}}}
        return {"spec": {"template": {"spec": pod_spec}}}

    def primary_health_response(self, health, joined):
        response = dict(health)
        if (
            "'archive_timeout_seconds', EXTRACT(EPOCH FROM "
            "current_setting('archive_timeout')::interval)"
            in joined
        ):
            response.pop("archive_timeout", None)
            if self.omit_archive_timeout_seconds:
                response.pop("archive_timeout_seconds", None)
            elif "archive_timeout_seconds" not in response:
                # Model PostgreSQL's interval-to-epoch conversion for the real
                # setting shape instead of blessing a pre-rendered JSON value.
                response["archive_timeout_seconds"] = int(
                    self.archive_timeout.removesuffix("min")
                ) * 60
        elif "'archive_timeout', current_setting('archive_timeout')" in joined:
            response.pop("archive_timeout_seconds", None)
            response["archive_timeout"] = self.archive_timeout
        return json.dumps(response)

    def restore_point_response(self, command):
        sql = command[-1]
        prefix = "SELECT pg_create_restore_point('"
        if not sql.startswith(prefix) or not sql.endswith("')"):
            raise AssertionError("restore point query has an invalid SQL shape")
        marker = sql[len(prefix) : -2]
        if not marker or "'" in marker:
            raise AssertionError("restore point marker must be nonempty and SQL-safe")
        self.restore_point_markers.append(marker)
        if self.restore_point_error is not None:
            return self.restore_point_error
        return self.restore_point_lsn

    def exec_response(self, command):
        joined = " ".join(command)
        if "patronictl" in command:
            return json.dumps(
                [
                    {
                        "Cluster": "drycc-database",
                        "Member": "drycc-database-0",
                        "Host": "10.244.0.10",
                        "Role": "Leader",
                        "State": self.patroni_leader_state,
                        "TL": 1,
                        "Lag in MB": "",
                    },
                    {
                        "Cluster": "drycc-database",
                        "Member": "drycc-database-1",
                        "Host": "10.244.0.11",
                        "Role": "Replica",
                        "State": self.patroni_replica_state,
                        "TL": 1,
                        "Lag in MB": 0,
                    },
                ]
            )
        if "wal-g" in command:
            if "backup-list" in command:
                self.backup_list_calls += 1
                backups = (
                    [self.old_backup]
                    if self.backup_list_calls == 1
                    else self.backup_after
                )
                return json.dumps(backups)
            if "wal-show" in command:
                return json.dumps(self.wal_show)
            if "wal-verify" in command:
                return json.dumps(self.wal_verify)
        if "bash" in command:
            if "DRYCC_DATABASE_REPLICATOR_PASSWORD" in joined:
                if "has_pg_role_privilege" in joined:
                    raise AssertionError(
                        "replicator membership must use pg_has_role, "
                        "not has_pg_role_privilege"
                    )
                required = (
                    "set -euo pipefail",
                    "psql -X -w -A -t -q -v ON_ERROR_STOP=1",
                    'export PGPASSWORD="$DRYCC_DATABASE_REPLICATOR_PASSWORD"',
                    "--host=drycc-database",
                    '--username="$DRYCC_DATABASE_REPLICATOR"',
                    "--dbname=postgres",
                    '--command="SELECT json_build_object('
                    "'username', current_user, "
                    "'read_all_settings', pg_has_role(current_user, "
                    "'pg_read_all_settings', 'MEMBER'), "
                    "'archive_mode', current_setting('archive_mode'));\"",
                )
                missing = [fragment for fragment in required if fragment not in joined]
                if missing:
                    raise AssertionError(
                        f"invalid replicator remote-login query; missing {missing}"
                    )
                return self.replicator_output
            if "CREATE TABLE walg_e2e_business" in joined:
                return self.application_output
        if "pg_create_restore_point" in joined:
            return self.restore_point_response(command)
        if "pg_stat_archiver" in joined:
            archived = 4 if self.wal_switched and self.archiver_progress else 3
            segment = "000000010000000000000003" if archived == 4 else "000000010000000000000002"
            return json.dumps(
                {
                    "archived_count": archived,
                    "failed_count": 0,
                    "last_archived_wal": segment,
                }
            )
        if "pg_switch_wal" in joined:
            self.wal_switched = True
            return "0/4000000\n"
        if "pg_current_wal_lsn" in joined:
            return "0/3000000\n"
        if "pg_authid" in joined:
            return self.scram_output
        if "pg_last_wal_receive_lsn" in joined:
            return json.dumps(self.replica_health)
        if "streaming_replicas" in joined:
            return self.primary_health_response(self.primary_health, joined)
        return ""


class SourceBackupOrchestrationTests(unittest.TestCase):
    """Fake-process orchestration tests; these are not real E2E evidence."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.next_pid = 7100

    def scenario(self):
        self.next_pid += 1
        scenario = SourceScenario(self.root, self.next_pid)
        self.addCleanup(scenario.harness.cleanup)
        return scenario

    def assert_no_restore_or_later_backup_step(self, scenario):
        for call in scenario.runner.calls:
            rendered = " ".join(call["args"])
            self.assertNotIn(scenario.config.latest_namespace, rendered)
            self.assertNotIn(scenario.config.pitr_namespace, rendered)

    @staticmethod
    def kind_unpack_error():
        return subprocess.CalledProcessError(
            1,
            ["kind", "load", "image-archive"],
            stderr=(
                "ctr image unpack failed: no unpack platforms defined; "
                "snapshotter=fuse-overlayfs"
            ),
        )

    def test_exact_image_build_inspection_archive_load_and_owned_kind_cluster(self):
        scenario = self.scenario()
        image = scenario.harness.build_and_load_image()

        self.assertEqual(image, scenario.config.image)
        calls = scenario.runner.calls
        make = next(call for call in calls if call["args"][0] == "make")
        self.assertEqual(
            make["args"],
            [
                "make",
                "podman-build",
                f"VERSION={scenario.config.image_tag}",
                f"MUTABLE_VERSION={scenario.config.image_tag}",
                f"CODENAME={scenario.config.codename}",
                f"DEV_REGISTRY={scenario.config.dev_registry}",
                f"DRYCC_REGISTRY={scenario.config.dev_registry}",
                "IMAGE_PREFIX=drycc",
            ],
        )
        self.assertNotIn("canary", " ".join(make["args"]))
        version_calls = [
            call for call in calls if call["args"][:2] == ["podman", "run"]
        ]
        self.assertEqual(len(version_calls), 3)
        for call in version_calls:
            args = call["args"]
            self.assertEqual(args[args.index("--entrypoint") + 1], "init-stack")
        save = next(call for call in calls if call["args"][:2] == ["podman", "save"])
        self.assertEqual(
            save["args"],
            [
                "podman",
                "save",
                "--format",
                "docker-archive",
                "--output",
                str(scenario.config.archive_path),
                scenario.config.image,
            ],
        )
        create = next(call for call in calls if call["args"][:3] == ["kind", "create", "cluster"])
        self.assertEqual(
            create["args"],
            [
                "kind",
                "create",
                "cluster",
                "--name",
                scenario.config.cluster_name,
                "--wait",
                "5m",
            ],
        )
        self.assertNotIn("--image", create["args"])
        node_image = next(
            call for call in calls if call["args"][:2] == ["podman", "inspect"]
        )
        self.assertEqual(
            node_image["args"],
            [
                "podman",
                "inspect",
                "--format",
                "{{.Config.Image}}",
                f"{scenario.config.cluster_name}-control-plane",
            ],
        )
        self.assertLess(calls.index(create), calls.index(node_image))
        load = next(call for call in calls if call["args"][:3] == ["kind", "load", "image-archive"])
        self.assertEqual(
            load["args"],
            [
                "kind",
                "load",
                "image-archive",
                str(scenario.config.archive_path),
                "--name",
                scenario.config.cluster_name,
            ],
        )
        crictl_calls = [
            call
            for call in calls
            if call["args"][:2] == ["podman", "exec"]
            and "crictl" in call["args"]
        ]
        self.assertEqual(len(crictl_calls), 1)
        self.assertEqual(
            crictl_calls[0]["args"],
            [
                "podman",
                "exec",
                f"{scenario.config.cluster_name}-control-plane",
                "crictl",
                "images",
            ],
        )
        self.assertFalse(
            any(
                call["args"][:2] == ["podman", "exec"]
                and "ctr" in call["args"]
                for call in calls
            )
        )
        self.assertTrue(scenario.config.archive_path.stat().st_size > 0)
        self.assertTrue(scenario.harness._cluster_created)
        self.assertEqual(scenario.harness.resolved_versions["kind"], "v0.29.0")
        self.assertEqual(
            scenario.harness.resolved_versions["node_image"],
            scenario.node_image_output.strip(),
        )
        self.assertEqual(scenario.harness.image_versions["postgres"], "18.6")
        self.assertEqual(scenario.harness.image_versions["patroni"], "4.1.5")
        self.assertEqual(scenario.harness.image_versions["wal-g"], "3.0.11")
        self.assertTrue(all(call["env"]["KIND_EXPERIMENTAL_PROVIDER"] == "podman" for call in calls))

    def test_missing_node_image_evidence_from_the_owned_container_is_fatal(self):
        scenario = self.scenario()
        scenario.node_image_output = " \n"

        with self.assertRaisesRegex(RuntimeError, "node image"):
            scenario.harness.build_and_load_image()

        self.assertTrue(scenario.harness._cluster_created)
        self.assertNotIn("node_image", scenario.harness.resolved_versions)
        self.assertFalse(
            any(
                call["args"][:3] == ["kind", "load", "image-archive"]
                for call in scenario.runner.calls
            )
        )

    def test_kind_unpacker_failure_uses_local_ctr_fallback_with_archive_stdin(self):
        scenario = self.scenario()
        scenario.kind_load_error = self.kind_unpack_error()

        try:
            image = scenario.harness.build_and_load_image()
        except subprocess.CalledProcessError as error:
            self.fail(f"the specific kind unpacker failure was not recovered: {error}")

        self.assertEqual(image, scenario.config.image)
        calls = scenario.runner.calls
        load = next(
            call
            for call in calls
            if call["args"][:3] == ["kind", "load", "image-archive"]
        )
        imports = [
            call
            for call in calls
            if call["args"][:2] == ["podman", "exec"] and "ctr" in call["args"]
        ]
        self.assertEqual(len(imports), 1)
        imported = imports[0]
        node = f"{scenario.config.cluster_name}-control-plane"
        self.assertEqual(
            imported["args"],
            [
                "podman",
                "exec",
                "--interactive",
                node,
                "ctr",
                "--namespace=k8s.io",
                "images",
                "import",
                "--digests",
                "--local",
                "--snapshotter=fuse-overlayfs",
                "-",
            ],
        )
        self.assertEqual(imported["stdin"], b"fake docker archive")
        self.assertEqual(imported["timeout"], kind_e2e.IMAGE_SAVE_TIMEOUT)
        crictl_calls = [
            call
            for call in calls
            if call["args"][:2] == ["podman", "exec"]
            and "crictl" in call["args"]
        ]
        self.assertEqual(len(crictl_calls), 1)
        self.assertEqual(
            crictl_calls[0]["args"],
            ["podman", "exec", node, "crictl", "images"],
        )
        self.assertLess(calls.index(load), calls.index(imported))
        self.assertLess(calls.index(imported), calls.index(crictl_calls[0]))

    def test_unrelated_kind_load_failure_is_not_hidden_or_retried(self):
        scenario = self.scenario()
        unrelated = subprocess.CalledProcessError(
            9, ["kind", "load", "image-archive"], stderr="archive is unreadable"
        )
        scenario.kind_load_error = unrelated

        with self.assertRaises(subprocess.CalledProcessError) as failure:
            scenario.harness.build_and_load_image()

        self.assertIs(failure.exception, unrelated)
        self.assertFalse(
            any(call["args"][:2] == ["podman", "exec"] for call in scenario.runner.calls)
        )
        self.assertIsNone(scenario.harness._source_image)

    def test_ctr_fallback_failure_is_fatal_bounded_and_redacted(self):
        scenario = self.scenario()
        scenario.kind_load_error = self.kind_unpack_error()
        scenario.fallback_import_error = subprocess.CalledProcessError(
            8,
            ["podman", "exec", "ctr"],
            output="password=bookworm\n" + "P" * 5000,
            stderr="token=registry.example\n" + "S" * 5000,
        )

        with self.assertRaises(Exception) as failure:
            scenario.harness.build_and_load_image()

        error = failure.exception
        self.assertIsInstance(error, RuntimeError)
        message = str(error)
        self.assertIn("ctr image import fallback failed", message)
        self.assertLessEqual(
            len(message), kind_e2e.DIAGNOSTIC_COMMAND_LIMIT + 256
        )
        self.assertNotIn("bookworm", message)
        self.assertNotIn("registry.example", message)
        self.assertNotIn("password", message.lower())
        self.assertNotIn("token", message.lower())
        self.assertFalse(
            any("crictl" in call["args"] for call in scenario.runner.calls)
        )
        self.assertIsNone(scenario.harness._source_image)

    def test_ctr_fallback_timeout_is_fatal_bounded_and_redacts_byte_secrets(self):
        scenario = self.scenario()
        scenario.kind_load_error = self.kind_unpack_error()
        secret = "raw-π-雪-DO-NOT-PRINT"
        scenario.harness._register_sensitive(secret)
        raw_secret = secret.encode("utf-8")
        escaped_secret = repr(raw_secret)[2:-1].encode("ascii")
        unicode_escaped_secret = secret.encode("unicode_escape")
        stdout = (
            b"unlabeled stdout raw=" + raw_secret + b"\n"
            b"escaped=" + escaped_secret + b"\n"
            b"unicode=" + unicode_escaped_secret + b"\n" + b"O" * 12000
        )
        stderr = (
            b"unlabeled stderr raw=" + raw_secret + b"\n"
            b"escaped=" + escaped_secret + b"\n"
            b"unicode=" + unicode_escaped_secret + b"\n" + b"E" * 12000
        )
        scenario.fallback_import_error = subprocess.TimeoutExpired(
            ["podman", "exec", "ctr"],
            1,
            output=stdout,
            stderr=stderr,
        )

        with self.assertRaises(RuntimeError) as failure:
            scenario.harness.build_and_load_image()

        message = str(failure.exception)
        self.assertIn("ctr image import fallback failed", message)
        self.assertIn("TimeoutExpired", message)
        for leaked in (
            secret,
            escaped_secret.decode("ascii"),
            unicode_escaped_secret.decode("ascii"),
        ):
            self.assertNotIn(leaked, message)
        self.assertLessEqual(
            len(message), kind_e2e.DIAGNOSTIC_COMMAND_LIMIT + 256
        )
        self.assertLessEqual(len(message), kind_e2e.DIAGNOSTIC_TOTAL_LIMIT)
        self.assertLessEqual(
            max(map(len, message.splitlines())), kind_e2e.DIAGNOSTIC_COMMAND_LIMIT
        )
        self.assertFalse(
            any("crictl" in call["args"] for call in scenario.runner.calls)
        )
        self.assertIsNone(scenario.harness._source_image)

    def test_crictl_wrong_or_missing_exact_image_is_fatal(self):
        for evidence in ("wrong-repository", "wrong-tag", "missing"):
            with self.subTest(evidence=evidence):
                scenario = self.scenario()
                if evidence == "wrong-repository":
                    scenario.crictl_output = (
                        "IMAGE TAG IMAGE ID SIZE\n"
                        f"{scenario.config.image_repository}-other "
                        f"{scenario.config.image_tag} sha256:other 1MB\n"
                    )
                elif evidence == "wrong-tag":
                    scenario.crictl_output = (
                        "IMAGE TAG IMAGE ID SIZE\n"
                        f"{scenario.config.image_repository} "
                        f"{scenario.config.image_tag}-other sha256:other 1MB\n"
                    )
                else:
                    scenario.crictl_output = "IMAGE TAG IMAGE ID SIZE\n"

                with self.assertRaisesRegex(RuntimeError, "not visible"):
                    scenario.harness.build_and_load_image()
                self.assertIsNone(scenario.harness._source_image)

    def test_conflicting_registry_environment_cannot_change_image_identity(self):
        scenario = self.scenario()
        conflicting = "conflicting-registry.invalid"
        scenario.harness._command_env["DRYCC_REGISTRY"] = conflicting

        image = scenario.harness.build_and_load_image()

        self.assertEqual(image, scenario.config.image)
        make = next(
            call for call in scenario.runner.calls if call["args"][0] == "make"
        )
        self.assertIn(
            f"DRYCC_REGISTRY={scenario.config.dev_registry}", make["args"]
        )
        self.assertEqual(make["env"]["DRYCC_REGISTRY"], conflicting)

        # Run the harness-generated assignments through real GNU Make. Command-line
        # precedence, not the inherited environment, must select the built image.
        make_environ = dict(make["env"])
        make_environ["PATH"] = os.environ["PATH"]
        info = subprocess.run(
            [shutil.which("make") or "make", "info", *make["args"][2:]],
            cwd=ROOT,
            env=make_environ,
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertIn(f"Registry:        {scenario.config.dev_registry}\n", info.stdout)
        self.assertIn(f"Immutable tag:   {scenario.config.image}\n", info.stdout)
        self.assertIn(f"Mutable tag:     {scenario.config.image}\n", info.stdout)
        self.assertNotIn(conflicting, info.stdout)

        probes = [
            call
            for call in scenario.runner.calls
            if call["args"][:2] == ["podman", "run"]
        ]
        self.assertEqual(len(probes), 3)
        for probe in probes:
            args = probe["args"]
            self.assertEqual(args[args.index("--entrypoint") + 2], image)
        archive = next(
            call
            for call in scenario.runner.calls
            if call["args"][:2] == ["podman", "save"]
        )
        self.assertEqual(archive["args"][-1], image)

        scenario.harness.create_cluster_and_storage()
        scenario.harness.install_source_cluster()
        values = json.loads(
            (scenario.config.work_directory / "source-values.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(values["imageRegistry"], scenario.config.dev_registry)
        self.assertEqual(values["imageOrg"], "drycc")
        self.assertEqual(values["imageTag"], scenario.config.image_tag)
        helm = next(
            call for call in scenario.runner.calls if call["args"][0] == "helm"
        )
        self.assertEqual(helm["env"]["DRYCC_REGISTRY"], conflicting)
        self.assertNotIn(conflicting, json.dumps(values))

    def test_build_requires_preflight_and_rejects_stale_canary_before_mutation(self):
        unready = self.scenario()
        unready.harness._preflight_complete = False
        with self.assertRaisesRegex(RuntimeError, "preflight"):
            unready.harness.build_and_load_image()
        self.assertEqual(unready.runner.calls, [])

        stale = self.scenario()
        stale.harness.config = replace(
            stale.config,
            image_tag="canary",
            image="registry.example/drycc/database:canary",
        )
        with self.assertRaisesRegex(RuntimeError, "canary|immutable"):
            stale.harness.build_and_load_image()
        self.assertEqual(stale.runner.calls, [])

    def test_malformed_or_wrong_image_versions_stop_before_archive_or_cluster(self):
        cases = (
            ("postgres", "postgres (PostgreSQL) 18.5"),
            ("patroni", "patroni not-a-version"),
            ("wal-g", "wal-g version v3.0.9"),
        )
        for tool, output in cases:
            with self.subTest(tool=tool):
                scenario = self.scenario()
                scenario.image_outputs[tool] = output
                with self.assertRaisesRegex(RuntimeError, tool):
                    scenario.harness.build_and_load_image()
                self.assertFalse(
                    any(call["args"][:2] == ["podman", "save"] for call in scenario.runner.calls)
                )
                self.assertFalse(
                    any(call["args"][:2] == ["kind", "create"] for call in scenario.runner.calls)
                )
                self.assert_no_restore_or_later_backup_step(scenario)

    def test_s3_dependencies_are_preloaded_in_order_before_storage_with_if_not_present(self):
        scenario = self.scenario()
        scenario.harness.build_and_load_image()
        scenario.harness.create_cluster_and_storage()

        events = []
        for call in scenario.runner.calls:
            args = call["args"]
            if args[:2] == ["podman", "pull"]:
                events.append(("pull", args[-1]))
            elif args[:3] == ["podman", "image", "inspect"]:
                events.append(("inspect", args[-1]))
            elif args[:2] == ["podman", "tag"]:
                events.append(("tag", args[2]))
            elif args[:2] == ["podman", "save"]:
                events.append(("save", args[-1]))
            elif args[:3] == ["kind", "load", "image-archive"]:
                events.append(("load", scenario.archive_images[args[3]]))
            elif args[:2] == ["podman", "exec"] and "crictl" in args:
                image = args[-1] if "inspecti" in args else scenario.config.image
                events.append(("verify", image))
            elif args[:2] == ["kubectl", "apply"]:
                path = Path(args[args.index("--filename") + 1])
                if path == scenario.config.work_directory / "storage.json":
                    events.append(("deploy-storage", "storage"))

        dependencies = tuple(
            (image, image.split("@", 1)[0])
            for image in (kind_e2e.S3_SERVER_IMAGE, kind_e2e.S3_CLIENT_IMAGE)
        )
        expected = [("save", scenario.config.image), ("load", scenario.config.image),
                    ("verify", scenario.config.image)]
        for image, tagged in dependencies:
            expected.extend(
                [
                    ("pull", image),
                    ("inspect", image),
                    ("tag", image),
                    ("save", tagged),
                    ("load", tagged),
                    ("verify", tagged),
                ]
            )
        expected.append(("deploy-storage", "storage"))
        self.assertEqual(events, expected)

        archives = [
            call["args"][call["args"].index("--output") + 1]
            for call in scenario.runner.calls
            if call["args"][:2] == ["podman", "save"]
        ]
        self.assertEqual(len(archives), 3)
        self.assertEqual(len(set(archives)), 3)
        self.assertEqual(
            archives[1:],
            [
                str(scenario.config.work_directory / f"{scenario.config.run_id}-s3-server-image.tar"),
                str(scenario.config.work_directory / f"{scenario.config.run_id}-s3-client-image.tar"),
            ],
        )
        for archive in archives:
            self.assertTrue(Path(archive).is_file())
            self.assertGreater(Path(archive).stat().st_size, 0)

        host_inspections = [
            call for call in scenario.runner.calls
            if call["args"][:3] == ["podman", "image", "inspect"]
        ]
        tags = [
            call for call in scenario.runner.calls
            if call["args"][:2] == ["podman", "tag"]
        ]
        inspections = [
            call for call in scenario.runner.calls
            if call["args"][:2] == ["podman", "exec"] and "inspecti" in call["args"]
        ]
        self.assertEqual(len(host_inspections), 2)
        self.assertEqual(len(tags), 2)
        self.assertEqual(len(inspections), 2)
        for host, tag, cri, (image, tagged) in zip(
            host_inspections, tags, inspections, dependencies
        ):
            self.assertEqual(
                host["args"],
                ["podman", "image", "inspect", "--format", "{{.Id}}", image],
            )
            self.assertEqual(tag["args"], ["podman", "tag", image, tagged])
            self.assertEqual(
                cri["args"],
                [
                    "podman", "exec", f"{scenario.config.cluster_name}-control-plane",
                    "crictl", "inspecti", "--output", "json", tagged,
                ],
            )

        storage = json.loads(
            (scenario.config.work_directory / "storage.json").read_text(encoding="utf-8")
        )
        deployment = next(item for item in storage["items"] if item["kind"] == "Deployment")
        server = deployment["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(server["image"], dependencies[0][1])
        self.assertEqual(server["imagePullPolicy"], "IfNotPresent")
        jobs = []
        for call in scenario.runner.calls:
            args = call["args"]
            if args[:2] != ["kubectl", "apply"]:
                continue
            path = Path(args[args.index("--filename") + 1])
            document = json.loads(path.read_text(encoding="utf-8"))
            if document.get("kind") == "Job":
                jobs.append(document)
        self.assertEqual(len(jobs), 4)
        for job in jobs:
            client = job["spec"]["template"]["spec"]["containers"][0]
            self.assertEqual(client["image"], dependencies[1][1])
            self.assertEqual(client["imagePullPolicy"], "IfNotPresent")
            self.assertNotIn(":latest", client["image"])

    def test_s3_dependency_stage_failures_stop_before_storage_or_source(self):
        dependencies = (kind_e2e.S3_SERVER_IMAGE, kind_e2e.S3_CLIENT_IMAGE)
        for stage in ("pull", "inspect", "tag", "save", "load", "fallback", "verify"):
            for image in dependencies:
                with self.subTest(stage=stage, image=image):
                    scenario = self.scenario()
                    tagged = image.split("@", 1)[0]
                    stage_image = (
                        image if stage in ("pull", "inspect", "tag") else tagged
                    )
                    error = subprocess.CalledProcessError(
                        31, ["fake", stage], stderr=f"injected {stage} failure"
                    )
                    if stage == "fallback":
                        scenario.dependency_failures[("load", tagged)] = self.kind_unpack_error()
                        scenario.dependency_failures[("import", tagged)] = error
                    else:
                        scenario.dependency_failures[(stage, stage_image)] = error

                    with self.assertRaises(Exception) as caught:
                        scenario.harness.create_cluster_and_storage()

                    if stage == "fallback":
                        self.assertIsInstance(caught.exception, RuntimeError)
                        self.assertIs(caught.exception.__cause__, error)
                    else:
                        self.assertIs(caught.exception, error)
                    if stage == "load":
                        self.assertFalse(
                            any("ctr" in call["args"] for call in scenario.runner.calls)
                        )
                    self.assertFalse((scenario.config.work_directory / "storage.json").exists())
                    self.assertFalse(
                        any(
                            call["args"][:2] == ["kubectl", "apply"]
                            for call in scenario.runner.calls
                        )
                    )
                    self.assertFalse(
                        any(call["args"][0] == "helm" for call in scenario.runner.calls)
                    )
                    self.assert_no_restore_or_later_backup_step(scenario)

    def test_s3_dependency_verification_requires_exact_tag_and_matching_config_id(self):
        dependencies = (kind_e2e.S3_SERVER_IMAGE, kind_e2e.S3_CLIENT_IMAGE)
        cases = (
            "wrong-tag",
            "missing-tag",
            "missing-host-id",
            "malformed-host-id",
            "missing-cri-id",
            "wrong-cri-id",
        )
        for image in dependencies:
            for evidence in cases:
                with self.subTest(image=image, evidence=evidence):
                    scenario = self.scenario()
                    tagged = image.split("@", 1)[0]
                    for dependency in dependencies:
                        dependency_tag = dependency.split("@", 1)[0]
                        dependency_document = scenario.dependency_image_document(
                            dependency_tag,
                            scenario.dependency_host_image_ids[dependency],
                        )
                        dependency_document["status"]["repoDigests"] = [
                            dependency_tag.rsplit(":", 1)[0]
                            + "@"
                            + dependency.split("@", 1)[1]
                        ]
                        scenario.dependency_crictl_documents[dependency_tag] = (
                            dependency_document
                        )
                        scenario.dependency_crictl_documents[dependency] = (
                            dependency_document
                        )
                    document = scenario.dependency_crictl_documents[tagged]
                    if evidence == "wrong-tag":
                        document["status"]["repoTags"] = [tagged + "-other"]
                    elif evidence == "missing-tag":
                        document["status"]["repoTags"] = []
                    elif evidence == "missing-host-id":
                        scenario.dependency_host_image_ids[image] = ""
                    elif evidence == "malformed-host-id":
                        scenario.dependency_host_image_ids[image] = (
                            "sha512:" + "1" * 64
                        )
                    elif evidence == "missing-cri-id":
                        del document["status"]["id"]
                    elif evidence == "wrong-cri-id":
                        document["status"]["id"] = "sha256:" + "0" * 64
                    scenario.dependency_crictl_documents[tagged] = document
                    # Keep the legacy combined-reference lookup on its former
                    # happy path so only the new identity check causes RED.
                    scenario.dependency_crictl_documents[image] = document

                    with self.assertRaisesRegex(RuntimeError, "tag|config|image ID"):
                        scenario.harness.create_cluster_and_storage()

                    self.assertFalse((scenario.config.work_directory / "storage.json").exists())
                    self.assertFalse(
                        any(
                            call["args"][:2] == ["kubectl", "apply"]
                            for call in scenario.runner.calls
                        )
                    )
                    self.assert_no_restore_or_later_backup_step(scenario)

    def test_s3_dependency_config_id_normalizes_only_the_sha256_prefix(self):
        scenario = self.scenario()
        image = kind_e2e.S3_SERVER_IMAGE
        tagged = image.split("@", 1)[0]
        config_id = scenario.dependency_host_image_ids[image]
        scenario.dependency_host_image_ids[image] = "sha256:" + config_id
        document = scenario.dependency_image_document(tagged, config_id)
        document["status"]["id"] = config_id
        scenario.dependency_crictl_documents[tagged] = document

        scenario.harness.create_cluster_and_storage()

        original_repo_digest = (
            tagged.rsplit(":", 1)[0] + "@" + image.split("@", 1)[1]
        )
        self.assertNotIn(original_repo_digest, document["status"]["repoDigests"])
        self.assertTrue(scenario.harness._storage_ready)

    def test_storage_uses_pinned_images_generated_credentials_and_explicit_empty_bucket(self):
        scenario = self.scenario()
        scenario.harness.create_cluster_and_storage()

        self.assertEqual(scenario.harness.pod_cidr, scenario.pod_cidr)
        manifest = json.loads(
            (scenario.config.work_directory / "storage.json").read_text(encoding="utf-8")
        )
        items = manifest["items"]
        deployment = next(item for item in items if item["kind"] == "Deployment")
        secret = next(item for item in items if item["kind"] == "Secret")
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(
            container["image"], kind_e2e.S3_SERVER_IMAGE.split("@", 1)[0]
        )
        self.assertNotIn(":latest", container["image"])
        self.assertIn("@sha256:", kind_e2e.S3_SERVER_IMAGE)
        self.assertIn("@sha256:", kind_e2e.S3_CLIENT_IMAGE)
        self.assertNotEqual(secret["stringData"]["accesskey"], "rustfsadmin")
        self.assertGreaterEqual(len(secret["stringData"]["secretkey"]), 32)
        applied = [
            call
            for call in scenario.runner.calls
            if call["args"][1:2] == ["apply"]
        ]
        job_documents = []
        for call in applied:
            path = Path(call["args"][call["args"].index("--filename") + 1])
            document = json.loads(path.read_text(encoding="utf-8"))
            if document.get("kind") == "Job":
                job_documents.append((path.name, document))
        phases = [
            next(
                phase
                for phase in ("readiness", "create-bucket", "head-bucket", "verify-empty")
                if name.endswith("-s3-" + phase + ".json")
            )
            for name, _ in job_documents
        ]
        self.assertEqual(phases, ["readiness", "create-bucket", "head-bucket", "verify-empty"])
        endpoint = scenario.harness._storage_endpoint()
        jobs = {phase: document for (name, document), phase in zip(job_documents, phases)}
        readiness_job = jobs["readiness"]
        readiness_pod_spec = readiness_job["spec"]["template"]["spec"]
        readiness_container = readiness_pod_spec["containers"][0]
        readiness_command = " ".join(readiness_container["command"])
        self.assertEqual(
            readiness_container["image"], kind_e2e.S3_CLIENT_IMAGE.split("@", 1)[0]
        )
        self.assertEqual(readiness_container["imagePullPolicy"], "IfNotPresent")
        self.assertFalse(readiness_pod_spec["automountServiceAccountToken"])
        self.assertEqual(readiness_pod_spec["restartPolicy"], "Never")
        self.assertEqual(
            readiness_job["metadata"]["namespace"], scenario.config.storage_namespace
        )
        self.assertEqual(
            kind_e2e.S3_READINESS_TIMEOUT_SECONDS,
            120,
        )
        self.assertIn(
            'aws --endpoint-url "$S3_ENDPOINT" s3api list-buckets',
            readiness_command,
        )
        self.assertIn(
            f"-lt {kind_e2e.S3_READINESS_TIMEOUT_SECONDS // kind_e2e.S3_READINESS_RETRY_SECONDS}",
            readiness_command,
        )
        self.assertIn(f"sleep {kind_e2e.S3_READINESS_RETRY_SECONDS}", readiness_command)
        self.assertIn("exit 1", readiness_command)
        self.assertNotIn("--endpoint-url", readiness_container.get("args", []))
        readiness_env = {entry["name"]: entry for entry in readiness_container["env"]}
        self.assertEqual(
            readiness_env["S3_ENDPOINT"], {"name": "S3_ENDPOINT", "value": endpoint}
        )
        self.assertNotIn("valueFrom", readiness_env["S3_ENDPOINT"])
        for variable in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            self.assertEqual(
                readiness_env[variable]["valueFrom"]["secretKeyRef"]["name"],
                "walg-e2e-s3-credentials",
            )
        expected_one_shot = {
            "create-bucket": ["s3api", "create-bucket", "--bucket", scenario.config.run_id],
            "head-bucket": ["s3api", "head-bucket", "--bucket", scenario.config.run_id],
        }
        for phase in ("create-bucket", "head-bucket"):
            document = jobs[phase]
            container = document["spec"]["template"]["spec"]["containers"][0]
            self.assertEqual(
                container["args"],
                ["--endpoint-url", endpoint, *expected_one_shot[phase]],
            )
            self.assertNotIn("command", container)
            names = {entry["name"] for entry in container["env"]}
            self.assertNotIn("S3_ENDPOINT", names)
            self.assertEqual(document["spec"]["backoffLimit"], 0)
        verify_container = jobs["verify-empty"]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(
            verify_container["args"],
            [
                "--endpoint-url",
                endpoint,
                "s3api",
                "list-objects-v2",
                "--bucket",
                scenario.config.run_id,
                "--query",
                "length(Contents || `[]`)",
                "--output",
                "text",
            ],
        )
        self.assertNotIn("command", verify_container)
        self.assertEqual(jobs["verify-empty"]["spec"]["backoffLimit"], 0)
        self.assertEqual(jobs["readiness"]["spec"]["backoffLimit"], 0)
        self.assertNotIn("create_bucket", json.dumps(readiness_job))
        credentials = list(secret["stringData"].values())
        for credential in credentials:
            self.assertIn(credential, scenario.harness.sensitive_values)
            self.assertNotIn(credential, repr(scenario.runner.calls))
            self.assertNotIn(credential, json.dumps(jobs["readiness"]))
            self.assertNotIn(credential, json.dumps(jobs["create-bucket"]))

    def test_s3_readiness_retries_transient_listener_race_and_continues(self):
        scenario = self.scenario()
        scenario.readiness_pending_polls = 1
        original_poll = scenario.harness._poll
        scenario.harness._poll = lambda description, probe, *, timeout: original_poll(
            description, probe, timeout=timeout, interval=0
        )

        scenario.harness.create_cluster_and_storage()

        self.assertTrue(scenario.harness._storage_ready)
        applied = [
            Path(call["args"][call["args"].index("--filename") + 1]).name
            for call in scenario.runner.calls
            if call["args"][1:2] == ["apply"]
        ]
        for phase in ("readiness", "create-bucket", "head-bucket", "verify-empty"):
            self.assertTrue(
                any(name.endswith("-s3-" + phase + ".json") for name in applied),
                phase,
            )

    def test_s3_readiness_failure_stops_before_bucket_creation_or_source(self):
        scenario = self.scenario()
        scenario.failed_s3_jobs.add("readiness")
        with self.assertRaisesRegex(RuntimeError, "readiness|failed"):
            scenario.harness.create_cluster_and_storage()

        self.assertTrue(
            any("readiness" in path.name for path in scenario.config.work_directory.iterdir())
        )
        for phase in ("create-bucket", "head-bucket", "verify-empty"):
            self.assertFalse(
                any(
                    phase in path.name
                    for path in scenario.config.work_directory.iterdir()
                )
            )
        self.assertFalse(any(call["args"][0] == "helm" for call in scenario.runner.calls))
        self.assert_no_restore_or_later_backup_step(scenario)

    def test_missing_bucket_stops_before_empty_check_or_source(self):
        scenario = self.scenario()
        scenario.failed_s3_jobs.add("head-bucket")
        with self.assertRaisesRegex(RuntimeError, "head-bucket|failed"):
            scenario.harness.create_cluster_and_storage()

        self.assertFalse(
            any("verify-empty" in path.name for path in scenario.config.work_directory.iterdir())
        )
        self.assertFalse(any(call["args"][0] == "helm" for call in scenario.runner.calls))
        self.assert_no_restore_or_later_backup_step(scenario)

    def test_chart_values_use_exact_loaded_image_two_pvc_members_and_external_s3(self):
        scenario = self.scenario()
        scenario.harness.create_cluster_and_storage()
        scenario.harness._source_image = scenario.config.image
        scenario.harness.install_source_cluster()

        values_path = scenario.config.work_directory / "source-values.json"
        values = json.loads(values_path.read_text(encoding="utf-8"))
        self.assertEqual(values["imageRegistry"], scenario.config.dev_registry)
        self.assertEqual(values["imageOrg"], "drycc")
        self.assertEqual(values["imageTag"], scenario.config.image_tag)
        self.assertEqual(values["imagePullPolicy"], "IfNotPresent")
        self.assertEqual(values["replicas"], 2)
        self.assertTrue(values["persistence"]["enabled"])
        self.assertEqual(values["persistence"]["size"], "1Gi")
        self.assertFalse(values["storage"]["enabled"])
        self.assertEqual(values["storageBucket"], scenario.config.run_id)
        self.assertIn(scenario.config.storage_namespace, values["storageEndpoint"])
        self.assertEqual(values["storagePathStyle"], "true")
        self.assertTrue(values["walG"]["enabled"])
        self.assertEqual(values["walG"]["replicationCidr"], scenario.pod_cidr)
        self.assertFalse(values["walG"]["restore"]["enabled"])
        self.assertEqual(
            values["walG"]["prefix"],
            f"s3://{scenario.config.run_id}/{scenario.config.source_namespace}/drycc-database/pg18",
        )
        helm = next(
            call
            for call in scenario.runner.calls
            if call["args"][1:3] == ["upgrade", "--install"]
        )
        prepared_chart = scenario.config.work_directory / "database-chart"
        self.assertEqual(helm["args"][4], str(prepared_chart))
        self.assertIn(str(values_path), helm["args"])
        production = yaml.safe_load((ROOT / "charts/database/values.yaml").read_text())
        self.assertEqual(production["imageTag"], "canary")
        self.assertEqual(production["imagePullPolicy"], "Always")
        for key in (
            "superuserPassword",
            "replicatorPassword",
            "password",
            "storageAccesskey",
            "storageSecretkey",
        ):
            self.assertNotIn(values[key], repr(scenario.runner.calls))
            self.assertIn(values[key], scenario.harness.sensitive_values)

    def test_source_install_builds_dependencies_in_owned_chart_copy_before_upgrade(self):
        scenario = self.scenario()
        scenario.harness.create_cluster_and_storage()
        scenario.harness._source_image = scenario.config.image
        source_chart = ROOT / "charts" / "database"

        def chart_state(root):
            return {
                str(path.relative_to(root)): (
                    "directory" if path.is_dir() else path.read_bytes()
                )
                for path in root.rglob("*")
            }

        original_state = chart_state(source_chart)
        scenario.harness.install_source_cluster()

        prepared_chart = scenario.config.work_directory / "database-chart"
        self.assertEqual(
            scenario.chart_dependency_builds,
            [(str(prepared_chart), True)],
        )
        helm_calls = [
            call
            for call in scenario.runner.calls
            if call["args"][0] == "helm"
        ]
        self.assertEqual(
            [call["args"] for call in helm_calls],
            [
                ["helm", "dependency", "build", str(prepared_chart)],
                [
                    "helm",
                    "upgrade",
                    "--install",
                    "drycc-database",
                    str(prepared_chart),
                    "--namespace",
                    scenario.config.source_namespace,
                    "--create-namespace",
                    "--values",
                    str(scenario.config.work_directory / "source-values.json"),
                    "--wait",
                    "--timeout",
                    "10m",
                ],
            ],
        )
        self.assertNotEqual(prepared_chart, source_chart)
        self.assertEqual(prepared_chart.parent, scenario.config.work_directory)
        for relative, content in original_state.items():
            if content != "directory":
                self.assertEqual((prepared_chart / relative).read_bytes(), content)
        self.assertEqual(chart_state(source_chart), original_state)

    def test_chart_dependency_build_failure_blocks_install_and_later_scenarios(self):
        scenario = self.scenario()
        scenario.harness.create_cluster_and_storage()
        scenario.harness._source_image = scenario.config.image
        error = subprocess.CalledProcessError(
            29, ["helm", "dependency", "build"], stderr="dependency unavailable"
        )
        scenario.chart_dependency_build_error = error

        with self.assertRaises(subprocess.CalledProcessError) as caught:
            scenario.harness.install_source_cluster()

        self.assertIs(caught.exception, error)
        prepared_chart = scenario.config.work_directory / "database-chart"
        self.assertEqual(
            scenario.chart_dependency_builds,
            [(str(prepared_chart), True)],
        )
        self.assertFalse(
            any(
                call["args"][1:3] == ["upgrade", "--install"]
                for call in scenario.runner.calls
            )
        )
        self.assertFalse(scenario.harness._source_installed)
        self.assertIsNone(scenario.harness._prepared_chart_path)
        self.assert_no_restore_or_later_backup_step(scenario)

    def test_chart_copy_failure_blocks_dependency_build_install_and_later_scenarios(self):
        scenario = self.scenario()
        scenario.harness.create_cluster_and_storage()
        scenario.harness._source_image = scenario.config.image
        error = OSError("injected chart copy failure")

        with mock.patch.object(kind_e2e.shutil, "copytree", side_effect=error):
            with self.assertRaises(OSError) as caught:
                scenario.harness.install_source_cluster()

        self.assertIs(caught.exception, error)
        self.assertEqual(scenario.chart_dependency_builds, [])
        self.assertFalse(
            any(call["args"][0] == "helm" for call in scenario.runner.calls)
        )
        self.assertFalse(scenario.harness._source_installed)
        self.assertIsNone(scenario.harness._prepared_chart_path)
        self.assert_no_restore_or_later_backup_step(scenario)

    def test_run_chart_preparation_failures_stop_all_later_scenarios(self):
        expected_stages = [
            "preflight",
            "build_and_load_image",
            "create_cluster_and_storage",
            "install_source_cluster",
        ]
        for failure in ("copy", "dependency-build"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                harness = scenario.harness
                if failure == "copy":
                    error = OSError("injected chart copy failure")
                else:
                    error = subprocess.CalledProcessError(
                        29,
                        ["helm", "dependency", "build"],
                        stderr="dependency unavailable",
                    )
                    scenario.chart_dependency_build_error = error

                with ExitStack() as stack:
                    # The fake scenario has already established preflight state;
                    # run() and every subsequent stage remain the real methods.
                    stack.enter_context(
                        mock.patch.object(harness, "preflight", return_value=None)
                    )
                    if failure == "copy":
                        stack.enter_context(
                            mock.patch.object(
                                kind_e2e.shutil, "copytree", side_effect=error
                            )
                        )
                    with self.assertRaises(type(error)) as caught:
                        harness.run()

                self.assertIs(caught.exception, error)
                self.assertEqual(list(harness.scenario_durations), expected_stages)
                self.assertIsNone(harness._prepared_chart_path)
                self.assertFalse(harness._source_installed)
                self.assertFalse(harness._source_seeded)
                self.assertIsNone(harness._source_backup)
                self.assertFalse(harness._restore_completed)
                self.assertFalse(harness._replica_rebuild_complete)
                self.assertFalse(
                    any(
                        call["args"][1:3] == ["upgrade", "--install"]
                        for call in scenario.runner.calls
                    )
                )
                if failure == "copy":
                    self.assertEqual(scenario.chart_dependency_builds, [])
                else:
                    self.assertEqual(len(scenario.chart_dependency_builds), 1)
                self.assert_no_restore_or_later_backup_step(scenario)

    def test_chart_install_rejects_a_pod_template_with_the_wrong_image(self):
        scenario = self.scenario()
        scenario.harness.create_cluster_and_storage()
        scenario.harness._source_image = scenario.config.image
        scenario.image_override = "registry.example/drycc/database:canary"
        with self.assertRaisesRegex(RuntimeError, "image|canary"):
            scenario.harness.install_source_cluster()
        self.assert_no_restore_or_later_backup_step(scenario)

    def test_source_and_target_topology_accept_running_leader_and_streaming_replica(self):
        for topology in ("source", "target"):
            with self.subTest(topology=topology):
                scenario = self.scenario()
                scenario.harness._source_image = scenario.config.image
                if topology == "source":
                    selected = scenario.harness._patroni_topology_once()
                else:
                    selected = scenario.harness._target_topology_once(
                        scenario.config.latest_namespace
                    )
                self.assertEqual(
                    selected, ("drycc-database-0", "drycc-database-1")
                )

    def test_source_and_target_topology_reject_invalid_role_states(self):
        invalid_states = (
            ("leader", "streaming"),
            ("replica", "running"),
            ("replica", "stopped"),
        )
        for topology in ("source", "target"):
            for role, state in invalid_states:
                with self.subTest(topology=topology, role=role, state=state):
                    scenario = self.scenario()
                    scenario.harness._source_image = scenario.config.image
                    setattr(scenario, f"patroni_{role}_state", state)
                    probe = (
                        scenario.harness._patroni_topology_once
                        if topology == "source"
                        else lambda: scenario.harness._target_topology_once(
                            scenario.config.latest_namespace
                        )
                    )
                    with self.assertRaisesRegex(
                        kind_e2e._NotReady, "running|streaming"
                    ):
                        probe()

    def test_seed_proves_patroni_scram_replication_slots_lsn_and_original_row(self):
        scenario = self.scenario()
        scenario.prepare_installed_source()
        scenario.harness.seed_and_verify_source()

        self.assertEqual(scenario.harness._primary_pod, "drycc-database-0")
        self.assertEqual(scenario.harness._replica_pod, "drycc-database-1")
        self.assertTrue(scenario.harness._source_seeded)
        commands = [" ".join(call["args"]) for call in scenario.runner.calls]
        self.assertTrue(any("patronictl" in command for command in commands))
        self.assertTrue(any("pg_read_all_settings" in command for command in commands))
        self.assertTrue(any("SCRAM-SHA-256" in command for command in commands))
        self.assertTrue(any("CREATE TABLE walg_e2e_business" in command for command in commands))
        self.assertTrue(any("pg_replication_slots" in command for command in commands))
        self.assertTrue(any("pg_last_wal_receive_lsn" in command for command in commands))

    def test_seed_replicator_health_uses_json_over_remote_identity(self):
        scenario = self.scenario()
        scenario.prepare_installed_source()
        password = "replicator-password-DO-NOT-EXPOSE"
        scenario.harness._database_credentials["replicatorPassword"] = password
        scenario.harness._register_sensitive(password)

        scenario.harness.seed_and_verify_source()

        calls = [
            call
            for call in scenario.runner.calls
            if "pg_read_all_settings" in " ".join(call["args"])
        ]
        self.assertEqual(len(calls), 1)
        script = calls[0]["args"][-1]
        expected = (
            "SELECT json_build_object("
            "'username', current_user, "
            "'read_all_settings', pg_has_role(current_user, "
            "'pg_read_all_settings', 'MEMBER'), "
            "'archive_mode', current_setting('archive_mode'));"
        )
        self.assertIn(f'--command="{expected}"', script)
        self.assertNotIn("has_pg_role_privilege", script)
        self.assertIn("--host=drycc-database", script)
        self.assertIn('--username="$DRYCC_DATABASE_REPLICATOR"', script)
        self.assertIn(
            'export PGPASSWORD="$DRYCC_DATABASE_REPLICATOR_PASSWORD"', script
        )
        self.assertNotIn(password, repr(scenario.runner.calls))

    def test_seed_accepts_replicator_json_health(self):
        scenario = self.scenario()
        scenario.prepare_installed_source()
        scenario.replicator_output = (
            '{"username":"standby","read_all_settings":true,'
            '"archive_mode":"on"}\n'
        )

        try:
            scenario.harness.seed_and_verify_source()
        except RuntimeError as error:
            self.fail(f"Valid replicator JSON health was rejected: {error}")

        self.assertTrue(scenario.harness._source_seeded)

    def test_seed_rejects_legacy_replicator_health_string(self):
        scenario = self.scenario()
        scenario.prepare_installed_source()
        scenario.replicator_output = "standby|true|on\n"

        with self.assertRaisesRegex(RuntimeError, "Replicator remote"):
            scenario.harness.seed_and_verify_source()

        self.assertFalse(scenario.harness._source_seeded)

    def test_seed_rejects_malformed_replicator_json(self):
        for output in ("not-json\n", '{"username":\n', "[]\n"):
            with self.subTest(output=output):
                scenario = self.scenario()
                scenario.prepare_installed_source()
                scenario.replicator_output = output
                with self.assertRaisesRegex(RuntimeError, "Replicator remote"):
                    scenario.harness.seed_and_verify_source()
                self.assertFalse(scenario.harness._source_seeded)

    def test_seed_rejects_wrong_or_missing_replicator_json_fields(self):
        cases = {
            "wrong username": {
                "username": "postgres",
                "read_all_settings": True,
                "archive_mode": "on",
            },
            "privilege false": {
                "username": "standby",
                "read_all_settings": False,
                "archive_mode": "on",
            },
            "string privilege": {
                "username": "standby",
                "read_all_settings": "true",
                "archive_mode": "on",
            },
            "numeric privilege": {
                "username": "standby",
                "read_all_settings": 1,
                "archive_mode": "on",
            },
            "archive mode off": {
                "username": "standby",
                "read_all_settings": True,
                "archive_mode": "off",
            },
            "missing username": {
                "read_all_settings": True,
                "archive_mode": "on",
            },
            "missing privilege": {
                "username": "standby",
                "archive_mode": "on",
            },
            "missing archive mode": {
                "username": "standby",
                "read_all_settings": True,
            },
        }
        for name, health in cases.items():
            with self.subTest(case=name):
                scenario = self.scenario()
                scenario.prepare_installed_source()
                scenario.replicator_output = json.dumps(health) + "\n"
                with self.assertRaisesRegex(RuntimeError, "Replicator remote"):
                    scenario.harness.seed_and_verify_source()
                self.assertFalse(scenario.harness._source_seeded)

    def test_seed_application_health_uses_one_json_query_over_local_scram(self):
        scenario = self.scenario()
        scenario.prepare_installed_source()
        password = "application-password-DO-NOT-EXPOSE"
        scenario.harness._database_credentials["password"] = password
        scenario.harness._register_sensitive(password)
        scenario.application_output = (
            '{"app":"e2e_app","in_recovery":false,"original_count":1}\n'
        )

        scenario.harness.seed_and_verify_source()

        calls = [
            call
            for call in scenario.runner.calls
            if "CREATE TABLE walg_e2e_business" in " ".join(call["args"])
        ]
        self.assertEqual(len(calls), 1)
        script = calls[0]["args"][-1]
        expected = (
            "SELECT json_build_object("
            "'app', current_user, "
            "'in_recovery', pg_is_in_recovery(), "
            "'original_count', (SELECT count(*) FROM walg_e2e_business "
            "WHERE id = 'original'));"
        )
        self.assertIn(expected, script)
        self.assertNotIn("SELECT 'app='", script)
        self.assertNotIn("SELECT 'row='", script)
        self.assertIn(
            "INSERT INTO walg_e2e_business (id) VALUES ('original');", script
        )
        self.assertIn("set -euo pipefail", script)
        self.assertIn("psql -X -w -A -t -q -v ON_ERROR_STOP=1", script)
        self.assertIn("--host=127.0.0.1", script)
        self.assertIn('--username="$DRYCC_DATABASE_USER"', script)
        self.assertIn("--dbname=e2e", script)
        self.assertIn('export PGPASSWORD="$DRYCC_DATABASE_PASSWORD"', script)
        self.assertNotIn(password, repr(scenario.runner.calls))

    def test_seed_accepts_application_json_health(self):
        scenario = self.scenario()
        scenario.prepare_installed_source()
        scenario.application_output = (
            '{"app":"e2e_app","in_recovery":false,"original_count":1}\n'
        )

        try:
            scenario.harness.seed_and_verify_source()
        except RuntimeError as error:
            self.fail(f"Valid application JSON health was rejected: {error}")

        self.assertTrue(scenario.harness._source_seeded)

    def test_seed_rejects_legacy_application_health_text(self):
        scenario = self.scenario()
        scenario.prepare_installed_source()
        scenario.application_output = "app=e2e_app|false\nrow=original\n"

        with self.assertRaisesRegex(RuntimeError, "Application SCRAM"):
            scenario.harness.seed_and_verify_source()

        self.assertFalse(scenario.harness._source_seeded)

    def test_seed_rejects_malformed_or_non_object_application_json(self):
        for output in (
            "not-json\n",
            '{"app":\n',
            "[]\n",
            "null\n",
            '"app=e2e_app|false"\n',
            "0\n",
            "true\n",
        ):
            with self.subTest(output=output):
                scenario = self.scenario()
                scenario.prepare_installed_source()
                scenario.application_output = output
                with self.assertRaisesRegex(RuntimeError, "Application SCRAM"):
                    scenario.harness.seed_and_verify_source()
                self.assertFalse(scenario.harness._source_seeded)

    def test_seed_rejects_wrong_or_missing_application_json_fields(self):
        cases = {
            "wrong app": {
                "app": "postgres",
                "in_recovery": False,
                "original_count": 1,
            },
            "recovering": {
                "app": "e2e_app",
                "in_recovery": True,
                "original_count": 1,
            },
            "string recovery state": {
                "app": "e2e_app",
                "in_recovery": "false",
                "original_count": 1,
            },
            "numeric recovery state": {
                "app": "e2e_app",
                "in_recovery": 0,
                "original_count": 1,
            },
            "wrong original count": {
                "app": "e2e_app",
                "in_recovery": False,
                "original_count": 0,
            },
            "string original count": {
                "app": "e2e_app",
                "in_recovery": False,
                "original_count": "1",
            },
            "float original count": {
                "app": "e2e_app",
                "in_recovery": False,
                "original_count": 1.0,
            },
            "boolean original count": {
                "app": "e2e_app",
                "in_recovery": False,
                "original_count": True,
            },
            "missing app": {
                "in_recovery": False,
                "original_count": 1,
            },
            "missing recovery state": {
                "app": "e2e_app",
                "original_count": 1,
            },
            "missing original count": {
                "app": "e2e_app",
                "in_recovery": False,
            },
        }
        for name, health in cases.items():
            with self.subTest(case=name):
                scenario = self.scenario()
                scenario.prepare_installed_source()
                scenario.application_output = json.dumps(health) + "\n"
                with self.assertRaisesRegex(RuntimeError, "Application SCRAM"):
                    scenario.harness.seed_and_verify_source()
                self.assertFalse(scenario.harness._source_seeded)

    def test_seed_rejects_missing_streaming_or_scram_evidence(self):
        for failure in ("streaming", "scram"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                scenario.prepare_installed_source()
                if failure == "streaming":
                    scenario.primary_health["streaming_replicas"] = 0
                else:
                    scenario.scram_output = "md5\n"
                with mock.patch.object(kind_e2e, "SOURCE_TIMEOUT", 0, create=True):
                    with self.assertRaises(RuntimeError):
                        scenario.harness.seed_and_verify_source()
                self.assertFalse(scenario.harness._source_seeded)
                self.assert_no_restore_or_later_backup_step(scenario)

    def test_backup_job_creates_one_new_numeric_18_backup_and_returns_evidence(self):
        scenario = self.scenario()
        scenario.prepare_seeded_source()
        evidence = scenario.harness.run_source_backup()

        self.assertIsInstance(evidence, kind_e2e.BackupEvidence)
        self.assertEqual(evidence.name, scenario.new_backup["backup_name"])
        self.assertEqual(
            evidence.finish_time,
            datetime(2026, 12, 4, 3, 5, tzinfo=timezone.utc),
        )
        self.assertEqual(evidence.wal_json["wal_show"], scenario.wal_show)
        self.assertEqual(evidence.wal_json["wal_verify"], scenario.wal_verify)
        create = [
            call
            for call in scenario.runner.calls
            if call["args"][1:3] == ["create", "job"]
        ]
        self.assertEqual(len(create), 1)
        self.assertIn("--from=cronjob/drycc-database-cronjob-backup", create[0]["args"])
        self.assertTrue(scenario.wal_switched)
        commands = [" ".join(call["args"]) for call in scenario.runner.calls]
        self.assertTrue(any("wal-show --detailed-json" in command for command in commands))
        self.assertTrue(any("wal-verify integrity timeline --json" in command for command in commands))
        walg_commands = [command for command in commands if " wal-g " in command]
        self.assertTrue(walg_commands)
        for command in walg_commands:
            self.assertIn("PGHOST=drycc-database", command)
            self.assertIn('PGUSER="$DRYCC_DATABASE_REPLICATOR"', command)
            self.assertIn('PGPASSWORD="$DRYCC_DATABASE_REPLICATOR_PASSWORD"', command)
        self.assertTrue(any("pg_switch_wal" in command for command in commands))
        self.assert_no_restore_or_later_backup_step(scenario)

    def test_backup_marker_precedes_archiver_baseline_switch_and_poll(self):
        scenario = self.scenario()
        scenario.prepare_seeded_source()

        scenario.harness.run_source_backup()

        self.assertEqual(
            scenario.restore_point_markers,
            [f"{scenario.config.run_id}-archive-1"],
        )
        commands = [" ".join(call["args"]) for call in scenario.runner.calls]
        wal_verify_index = max(
            index for index, command in enumerate(commands) if "wal-verify" in command
        )
        post_verify = commands[wal_verify_index + 1 :]
        fragments = (
            "pg_create_restore_point",
            "pg_stat_archiver",
            "pg_switch_wal",
            "pg_stat_archiver",
        )
        self.assertEqual(len(post_verify), len(fragments))
        for fragment, command in zip(fragments, post_verify):
            self.assertIn(fragment, command)

    def test_backup_marker_failure_blocks_baseline_switch_and_poll(self):
        for failure in ("command", "invalid-lsn"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                scenario.prepare_seeded_source()
                if failure == "command":
                    scenario.restore_point_error = subprocess.CalledProcessError(
                        58, ["psql"], stderr="restore point failure"
                    )
                else:
                    scenario.restore_point_lsn = "not-an-lsn\n"

                with self.assertRaises(
                    (subprocess.CalledProcessError, RuntimeError)
                ):
                    scenario.harness.run_source_backup()

                commands = [
                    " ".join(call["args"]) for call in scenario.runner.calls
                ]
                marker_indexes = [
                    index
                    for index, command in enumerate(commands)
                    if "pg_create_restore_point" in command
                ]
                self.assertEqual(len(marker_indexes), 1)
                after_marker = commands[marker_indexes[0] + 1 :]
                self.assertFalse(
                    any("pg_switch_wal" in command for command in after_marker)
                )
                self.assertFalse(
                    any("pg_stat_archiver" in command for command in after_marker)
                )

    def test_overlapping_or_failed_backup_job_is_rejected(self):
        for failure in ("overlap", "failed"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                scenario.prepare_seeded_source()
                if failure == "overlap":
                    scenario.overlapping_backup = True
                else:
                    scenario.backup_status = {
                        "failed": 1,
                        "conditions": [{"type": "Failed", "status": "True"}],
                    }
                with self.assertRaises(RuntimeError):
                    scenario.harness.run_source_backup()
                commands = [" ".join(call["args"]) for call in scenario.runner.calls]
                self.assertFalse(any("wal-verify" in command for command in commands))
                self.assertFalse(any("pg_switch_wal" in command for command in commands))
                if failure == "overlap":
                    self.assertFalse(scenario.backup_created)
                self.assert_no_restore_or_later_backup_step(scenario)

    def test_wrong_pg_major_or_missing_new_backup_stops_before_wal_verify(self):
        for failure in ("wrong-major", "missing-new"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                scenario.prepare_seeded_source()
                if failure == "wrong-major":
                    scenario.backup_after = [
                        scenario.old_backup,
                        {**scenario.new_backup, "pg_version": 170006},
                    ]
                else:
                    scenario.backup_after = [scenario.old_backup]
                with self.assertRaises(RuntimeError):
                    scenario.harness.run_source_backup()
                commands = [" ".join(call["args"]) for call in scenario.runner.calls]
                self.assertFalse(any("wal-verify" in command for command in commands))
                self.assertFalse(any("pg_switch_wal" in command for command in commands))
                self.assert_no_restore_or_later_backup_step(scenario)

    def test_non_ok_integrity_or_timeline_stops_before_wal_switch(self):
        for check in ("integrity", "timeline"):
            with self.subTest(check=check):
                scenario = self.scenario()
                scenario.prepare_seeded_source()
                scenario.wal_verify[check]["status"] = "FAILED"
                with self.assertRaisesRegex(RuntimeError, check):
                    scenario.harness.run_source_backup()
                commands = [" ".join(call["args"]) for call in scenario.runner.calls]
                self.assertFalse(any("pg_switch_wal" in command for command in commands))
                self.assert_no_restore_or_later_backup_step(scenario)

    def test_archiver_nonprogress_after_forced_switch_fails(self):
        scenario = self.scenario()
        scenario.prepare_seeded_source()
        scenario.archiver_progress = False
        with mock.patch.object(kind_e2e, "ARCHIVER_TIMEOUT", 0, create=True):
            with self.assertRaisesRegex(RuntimeError, "archiver|progress"):
                scenario.harness.run_source_backup()

        self.assertTrue(scenario.wal_switched)
        self.assert_no_restore_or_later_backup_step(scenario)


class RestoreScenario(SourceScenario):
    """Namespace-aware fake boundary for restore orchestration tests."""

    def __init__(self, root, pid=8000):
        super().__init__(root, pid)
        self.harness.pod_cidr = self.pod_cidr
        self.harness._storage_ready = True
        self.harness._storage_credentials = {
            "accesskey": "fake-restore-accesskey",
            "secretkey": "fake-restore-secretkey-not-a-real-credential",
        }
        self.database_target = datetime(
            2026, 12, 4, 3, 6, 30, 123456, tzinfo=timezone.utc
        )
        self.source_archived = 3
        self.source_last_archived = "000000010000000000000003"
        self.source_switches = 0
        self.source_switch_targets = []
        self.source_transaction_switches = []
        self.source_archive_sequences = []
        self.source_archive_sequence = None
        self.source_archive_sequence_index = 0
        self.source_cronjob_suspend = False
        self.source_cronjob_observations = []
        self.source_suspend_patch_attempts = []
        self.source_ignore_suspend_patch = False
        self.source_fail_restore_suspend = False
        self.source_preexisting_backup_status = None
        self.source_backup_at_helm = None
        self.source_helm_observations = []
        self.source_stateful_uid = "source-statefulset-uid"
        self.source_pvc_uids = ["source-pvc-0-uid", "source-pvc-1-uid"]
        self.source_dcs_uids = ["source-leader-uid", "source-config-uid"]
        self.source_rows = ["original"]
        self.target_rows = {
            self.config.latest_namespace: ["latest-only", "original"],
            self.config.pitr_namespace: ["original", "pitr-kept"],
        }
        self.target_primary_health = {
            **self.primary_health,
            "replay_lsn": "0/5000000",
        }
        self.target_replica_health = {
            **self.replica_health,
            "receive_lsn": "0/5000000",
            "replay_lsn": "0/5000000",
        }
        bootstrap_config = """bootstrap:
  method: wal-g
  wal-g:
    command: /usr/share/scripts/wal-g/bootstrap.sh
    recovery_conf:
      restore_command: /usr/share/scripts/wal-g/fetch-source.sh %f %p
      recovery_target_action: promote
  dcs:
    ttl: 30
"""
        self.bootstrap_config = {
            self.config.latest_namespace: bootstrap_config,
            self.config.pitr_namespace: bootstrap_config.replace(
                "      recovery_target_action: promote\n",
                "      recovery_target_action: promote\n"
                f"      recovery_target_time: '{self.database_target.isoformat()}'\n",
            ),
        }
        self.target_namespace_probe = "missing"
        self.installed_targets = set()
        self.post_restore_targets = set()
        self.cronjob_observations = {
            self.config.latest_namespace: [],
            self.config.pitr_namespace: [],
        }
        self.post_cronjob_suspend = False
        self.target_cronjob_suspension = {}
        self.target_suspend_patch_attempts = {
            self.config.latest_namespace: [],
            self.config.pitr_namespace: [],
        }
        self.target_ignore_suspend_patch = set()
        self.target_fail_restore_suspend = set()
        self.target_preexisting_backup_status = {}
        self.target_backup_create_suspension = {}
        self.target_backup_list_calls = {}
        self.target_backup_created = set()
        self.target_backup_job_names = {}
        self.target_backup_failed = set()
        self.target_no_new_backup = set()
        self.target_archived = {
            self.config.latest_namespace: 7,
            self.config.pitr_namespace: 9,
        }
        self.target_wal_verify = {}
        self.rendered_prefix_override = {}
        self.rendered_environment_overrides = {}
        self.rendered_restore_env_leak = False
        self.fail_command_fragment = ""

    @property
    def target_namespaces(self):
        return {self.config.latest_namespace, self.config.pitr_namespace}

    def target_prefix(self, namespace):
        return (
            f"s3://{self.config.run_id}/{namespace}/drycc-database/pg18"
        )

    def prepare_restore_ready(self):
        self.prepare_seeded_source()
        evidence = self.harness.run_source_backup()
        target = self.harness.prepare_restore_timeline()
        return evidence, target

    def target_backup_record(self, namespace):
        ordinal = 6 if namespace == self.config.latest_namespace else 8
        return self.backup_record(f"base_00000001000000000000000{ordinal}")

    def target_job(self, name, namespace):
        failed = namespace in self.target_backup_failed
        return {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": name, "namespace": namespace, "uid": name + "-uid"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "drycc-database-cronjob-backup",
                                "image": self.image(),
                                "imagePullPolicy": "IfNotPresent",
                            }
                        ]
                    }
                }
            },
            "status": (
                {
                    "failed": 1,
                    "conditions": [{"type": "Failed", "status": "True"}],
                }
                if failed
                else {
                    "succeeded": 1,
                    "conditions": [{"type": "Complete", "status": "True"}],
                }
            ),
        }

    def target_workload(self, kind, namespace):
        workload = self.workload(kind)
        workload["metadata"] = {
            "name": "drycc-database",
            "namespace": namespace,
            "uid": namespace + "-" + kind + "-uid",
        }
        restore_enabled = namespace not in self.post_restore_targets
        latest = namespace == self.config.latest_namespace
        environment = [
            {"name": "WALG_ENABLED", "value": "true"},
            {
                "name": "WALG_S3_PREFIX",
                "value": self.rendered_prefix_override.get(
                    namespace, self.target_prefix(namespace)
                ),
            },
            {"name": "WALG_PREVENT_WAL_OVERWRITE", "value": "true"},
        ]
        if restore_enabled or self.rendered_restore_env_leak:
            environment.extend(
                [
                    {
                        "name": "WALG_RESTORE_S3_PREFIX",
                        "value": self.harness._source_prefix,
                    },
                    {
                        "name": "WALG_RESTORE_BACKUP_NAME",
                        "value": (
                            "LATEST"
                            if latest
                            else self.harness._source_backup.name
                        ),
                    },
                    {
                        "name": "WALG_RESTORE_TARGET_TIME",
                        "value": "" if latest else self.database_target.isoformat(),
                    },
                ]
            )
        if kind == "cronjob":
            suspended = self.target_cronjob_suspension.get(
                namespace, restore_enabled
            )
            workload["spec"]["suspend"] = suspended
            containers = workload["spec"]["jobTemplate"]["spec"]["template"]["spec"][
                "containers"
            ]
            self.cronjob_observations[namespace].append(suspended)
        else:
            containers = workload["spec"]["template"]["spec"]["containers"]
        for container in containers:
            if container["name"] in {
                "drycc-database",
                "drycc-database-cronjob-backup",
            }:
                container["env"] = [
                    self.rendered_environment_overrides.get(
                        (namespace, entry["name"]), entry
                    )
                    for entry in environment
                ]
        return workload

    def source_guard_resource(self, kind):
        if kind == "statefulset":
            document = self.workload(kind)
            document["metadata"] = {
                "name": "drycc-database",
                "namespace": self.config.source_namespace,
                "uid": self.source_stateful_uid,
            }
            return document
        if kind == "pvc":
            names = ["database-data-drycc-database-0", "database-data-drycc-database-1"]
            return {
                "items": [
                    {
                        "metadata": {
                            "name": name,
                            "namespace": self.config.source_namespace,
                            "uid": uid,
                        }
                    }
                    for name, uid in zip(names, self.source_pvc_uids)
                ]
            }
        names = ["drycc-database-leader", "drycc-database-config"]
        return {
            "items": [
                {
                    "metadata": {
                        "name": name,
                        "namespace": self.config.source_namespace,
                        "uid": uid,
                    }
                }
                for name, uid in zip(names, self.source_dcs_uids)
            ]
        }

    def response(self, args):
        tool = Path(args[0]).name
        action = args[1:]
        namespace = (
            action[action.index("--namespace") + 1]
            if "--namespace" in action
            else ""
        )
        if self.fail_command_fragment and self.fail_command_fragment in " ".join(args):
            return subprocess.CalledProcessError(
                31, args, output="command failed", stderr="command failed"
            )
        if tool == "helm" and namespace in self.target_namespaces:
            values_path = Path(action[action.index("--values") + 1])
            values = json.loads(values_path.read_text(encoding="utf-8"))
            if self.source_backup_at_helm is not None:
                self.backup_after.append(
                    self.backup_record(self.source_backup_at_helm)
                )
                self.source_helm_observations.append(
                    (
                        values["walG"]["restore"]["backupName"],
                        [backup["backup_name"] for backup in self.backup_after],
                    )
                )
                self.source_backup_at_helm = None
            if values["walG"]["restore"]["enabled"]:
                self.installed_targets.add(namespace)
                self.post_restore_targets.discard(namespace)
                self.target_cronjob_suspension[namespace] = True
            else:
                self.post_restore_targets.add(namespace)
                self.target_cronjob_suspension[namespace] = (
                    self.post_cronjob_suspend
                )
            return ""
        if tool == "kubectl" and action[:2] == ["get", "namespace"]:
            if self.target_namespace_probe == "error":
                return subprocess.CalledProcessError(
                    1, args, stderr="Error from server (Forbidden): cannot detect DCS"
                )
            if self.target_namespace_probe == "existing":
                return json.dumps(
                    {"metadata": {"name": action[2], "uid": "existing-target-uid"}}
                )
            return subprocess.CalledProcessError(
                1,
                args,
                stderr=f"Error from server (NotFound): namespaces {action[2]} not found",
            )
        if namespace in self.target_namespaces:
            if tool == "kubectl" and action[:2] == ["get", "job"]:
                return json.dumps(self.target_job(action[2], namespace))
            if tool == "kubectl" and action[:2] == ["get", "jobs"]:
                items = []
                if namespace in self.target_preexisting_backup_status:
                    job = self.target_job("pre-suspension-backup", namespace)
                    job["status"] = self.target_preexisting_backup_status[namespace]
                    items.append(job)
                if namespace in self.target_backup_created:
                    name = self.target_backup_job_names[namespace]
                    items.append(self.target_job(name, namespace))
                return json.dumps({"items": items})
            if tool == "kubectl" and action[:2] == ["create", "job"]:
                self.target_backup_created.add(namespace)
                self.target_backup_job_names[namespace] = action[2]
                self.target_backup_create_suspension[namespace] = (
                    self.target_cronjob_suspension.get(namespace, False)
                )
                return ""
            if tool == "kubectl" and action[:2] == ["patch", "cronjob"]:
                patch = json.loads(action[action.index("--patch") + 1])
                suspended = patch["spec"]["suspend"]
                self.target_suspend_patch_attempts[namespace].append(suspended)
                if not suspended and namespace in self.target_fail_restore_suspend:
                    return subprocess.CalledProcessError(
                        33, args, stderr="target CronJob restore failed"
                    )
                if not (suspended and namespace in self.target_ignore_suspend_patch):
                    self.target_cronjob_suspension[namespace] = suspended
                return ""
            if tool == "kubectl" and action[:2] == ["get", "pods"]:
                selector = action[action.index("--selector") + 1]
                if selector.startswith("job-name="):
                    names = [selector.split("=", 1)[1] + "-pod"]
                    container_name = "drycc-database-cronjob-backup"
                else:
                    names = ["drycc-database-0", "drycc-database-1"]
                    container_name = "drycc-database"
                return json.dumps(
                    {
                        "items": [
                            {
                                "metadata": {
                                    "name": name,
                                    "namespace": namespace,
                                    "uid": namespace + "-" + name + "-uid",
                                },
                                "spec": {
                                    "containers": [
                                        {
                                            "name": container_name,
                                            "image": self.image(),
                                            "imagePullPolicy": "IfNotPresent",
                                        }
                                    ]
                                },
                                "status": {
                                    "phase": "Running",
                                    "containerStatuses": [{"ready": True}],
                                },
                            }
                            for name in names
                        ]
                    }
                )
            if tool == "kubectl" and action[:2] in (
                ["get", "statefulset"],
                ["get", "cronjob"],
            ):
                return json.dumps(self.target_workload(action[1], namespace))
        if (
            tool == "kubectl"
            and namespace == self.config.source_namespace
            and action[:2] == ["get", "jobs"]
            and self.source_preexisting_backup_status is not None
        ):
            result = json.loads(super().response(args))
            job = self.job("pre-suspension-backup", namespace)
            job["status"] = self.source_preexisting_backup_status
            result["items"].append(job)
            return json.dumps(result)
        if (
            tool == "kubectl"
            and namespace == self.config.source_namespace
            and action[:2] == ["get", "cronjob"]
        ):
            document = self.workload("cronjob")
            document["spec"]["suspend"] = self.source_cronjob_suspend
            self.source_cronjob_observations.append(self.source_cronjob_suspend)
            return json.dumps(document)
        if (
            tool == "kubectl"
            and namespace == self.config.source_namespace
            and action[:2] == ["patch", "cronjob"]
        ):
            patch = json.loads(action[action.index("--patch") + 1])
            suspended = patch["spec"]["suspend"]
            self.source_suspend_patch_attempts.append(suspended)
            if suspended is False and self.source_fail_restore_suspend:
                return subprocess.CalledProcessError(
                    32, args, stderr="source CronJob restore failed"
                )
            if not (suspended is True and self.source_ignore_suspend_patch):
                self.source_cronjob_suspend = suspended
            return ""
        if tool == "kubectl" and action[:2] == ["get", "statefulset"]:
            return json.dumps(self.source_guard_resource("statefulset"))
        if tool == "kubectl" and action[:2] == ["get", "pvc"]:
            if "--selector" in action:
                return json.dumps({"items": []})
            return json.dumps(self.source_guard_resource("pvc"))
        if tool == "kubectl" and action[:2] == ["get", "endpoints"]:
            return json.dumps(self.source_guard_resource("endpoints"))
        if tool == "kubectl" and action[:1] == ["exec"]:
            command = action[action.index("--") + 1 :]
            if namespace in self.target_namespaces:
                return self.target_exec_response(namespace, command)
            return self.source_exec_response(command)
        return super().response(args)

    def source_exec_response(self, command):
        joined = " ".join(command)
        if "pg_control_system" in joined:
            return "7520000000000000000|/data/postgresql\n"
        if "clock_timestamp()" in joined and "SELECT" in joined:
            return self.database_target.isoformat() + "\n"
        if "VALUES ('pitr-kept')" in joined:
            self.source_rows.append("pitr-kept")
            return "INSERT 0 1\n"
        if "DELETE FROM walg_e2e_business" in joined:
            self.source_rows = ["original", "latest-only"]
            return "DELETE 1\nINSERT 0 1\n"
        if "FROM walg_e2e_business" in joined and "ORDER BY id" in joined:
            return "\n".join(sorted(self.source_rows)) + "\n"
        if "pg_stat_archiver" in joined:
            if self.source_archive_sequence is not None:
                sequence = self.source_archive_sequence
                index = min(self.source_archive_sequence_index, len(sequence) - 1)
                self.source_archive_sequence_index += 1
                self.source_archived += 1
                self.source_last_archived = sequence[index]
            return json.dumps(
                {
                    "archived_count": self.source_archived,
                    "failed_count": 0,
                    "last_archived_wal": self.source_last_archived,
                }
            )
        if "pg_walfile_name(pg_switch_wal())" in joined:
            self.source_switches += 1
            target = (
                self.source_switch_targets.pop(0)
                if self.source_switch_targets
                else f"00000001{self.source_archived + 1:016X}"
            )
            self.source_transaction_switches.append(target)
            self.source_archive_sequence = (
                self.source_archive_sequences.pop(0)
                if self.source_archive_sequences
                else None
            )
            self.source_archive_sequence_index = 0
            if self.source_archive_sequence is None:
                self.source_archived += 1
                self.source_last_archived = f"00000001{self.source_archived:016X}"
            return target + "\n"
        if "pg_switch_wal" in joined:
            self.source_switches += 1
            self.source_archived += 1
            self.source_last_archived = f"00000001{self.source_archived:016X}"
            return f"0/{4000000 + self.source_switches:X}\n"
        return super().exec_response(command)

    def target_exec_response(self, namespace, command):
        joined = " ".join(command)
        if "cat /data/patroni.yaml" in joined:
            return self.bootstrap_config[namespace]
        if "WALG_RESTORE_BACKUP_NAME" in joined and "PGDATA" in joined:
            latest = namespace == self.config.latest_namespace
            return "\n".join(
                [
                    self.target_prefix(namespace),
                    self.harness._source_prefix,
                    "LATEST" if latest else self.harness._source_backup.name,
                    "" if latest else self.database_target.isoformat(),
                    "/data/postgresql",
                ]
            ) + "\n"
        if "patronictl" in command:
            return super().exec_response(command)
        if "wal-g" in command:
            if "backup-list" in command:
                calls = self.target_backup_list_calls.get(namespace, 0) + 1
                self.target_backup_list_calls[namespace] = calls
                backups = []
                if calls > 1 and namespace not in self.target_no_new_backup:
                    backups = [self.target_backup_record(namespace)]
                return json.dumps(backups)
            if "wal-show" in command:
                return json.dumps(self.wal_show)
            if "wal-verify" in command:
                result = json.loads(json.dumps(self.wal_verify))
                failed_check = self.target_wal_verify.get(namespace)
                if failed_check:
                    result[failed_check]["status"] = "FAILED"
                return json.dumps(result)
        if "FROM walg_e2e_business" in joined and "ORDER BY id" in joined:
            return "\n".join(sorted(self.target_rows[namespace])) + "\n"
        if "pg_create_restore_point" in joined:
            return self.restore_point_response(command)
        if "pg_stat_archiver" in joined:
            archived = self.target_archived[namespace]
            return json.dumps(
                {
                    "archived_count": archived,
                    "failed_count": 0,
                    "last_archived_wal": f"00000001000000000000000{archived}",
                }
            )
        if "pg_switch_wal" in joined:
            self.target_archived[namespace] += 1
            return "0/6000000\n"
        if "pg_current_wal_lsn" in joined:
            return "0/5000000\n"
        if "pg_last_wal_receive_lsn" in joined:
            return json.dumps(self.target_replica_health)
        if "streaming_replicas" in joined:
            return self.primary_health_response(self.target_primary_health, joined)
        return ""


class PrimaryHealthOracleTests(unittest.TestCase):
    """Exercise source and target health probes through the fake SQL boundary."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.next_pid = 8050

    def scenario(self):
        self.next_pid += 1
        scenario = RestoreScenario(self.root, self.next_pid)
        self.addCleanup(scenario.harness.cleanup)
        scenario.prepare_seeded_source()
        scenario.harness._restore_pods[scenario.config.latest_namespace] = (
            "drycc-database-0",
            "drycc-database-1",
        )
        return scenario

    @staticmethod
    def probe(scenario, topology):
        if topology == "source":
            return scenario.harness._primary_health_once()
        return scenario.harness._target_primary_health_once(
            scenario.config.latest_namespace
        )

    @staticmethod
    def health(scenario, topology):
        if topology == "source":
            return scenario.primary_health
        return scenario.target_primary_health

    def test_postgresql_5min_archive_timeout_is_300_seconds(self):
        for topology in ("source", "target"):
            with self.subTest(topology=topology):
                scenario = self.scenario()
                self.assertEqual(scenario.archive_timeout, "5min")
                try:
                    health = self.probe(scenario, topology)
                except kind_e2e._NotReady as error:
                    self.fail(f"PostgreSQL archive_timeout=5min was rejected: {error}")
                self.assertEqual(health["archive_timeout_seconds"], 300)
                self.assertNotIn("archive_timeout", health)

    def test_primary_health_rejects_invalid_archive_timeout_seconds(self):
        for topology in ("source", "target"):
            for value in (60, 300.5, "300", True, None, "missing"):
                with self.subTest(topology=topology, value=value):
                    scenario = self.scenario()
                    if value == "missing":
                        scenario.omit_archive_timeout_seconds = True
                    else:
                        self.health(scenario, topology)[
                            "archive_timeout_seconds"
                        ] = value
                    with self.assertRaisesRegex(kind_e2e._NotReady, "archive"):
                        self.probe(scenario, topology)


class RestoreOrchestrationTests(unittest.TestCase):
    """Fake-process restore contracts; no real cluster or restore is created."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.next_pid = 8100

    def scenario(self):
        self.next_pid += 1
        scenario = RestoreScenario(self.root, self.next_pid)
        self.addCleanup(scenario.harness.cleanup)
        return scenario

    def assert_no_helm_or_target_backup(self, scenario):
        self.assertFalse(
            any(call["args"][0] == "helm" for call in scenario.runner.calls)
        )
        self.assertFalse(scenario.target_backup_created)
        self.assertFalse(scenario.harness._restore_completed)

    def assert_not_accepted(self, scenario, namespace):
        self.assertNotIn(namespace, scenario.harness._restore_completed)
        self.assertFalse(
            any(
                call["args"][1:3] == ["create", "job"]
                and namespace in call["args"]
                for call in scenario.runner.calls
            )
        )

    def test_latest_restore_accepts_omitted_empty_target_time_value(self):
        scenario = self.scenario()
        _, target = scenario.prepare_restore_ready()
        namespace = scenario.config.latest_namespace
        scenario.rendered_environment_overrides[
            (namespace, "WALG_RESTORE_TARGET_TIME")
        ] = {"name": "WALG_RESTORE_TARGET_TIME"}

        try:
            scenario.harness.restore_latest(target)
        except RuntimeError as error:
            self.fail(f"Omitted empty target time was rejected: {error}")

        self.assertIn(namespace, scenario.harness._restore_completed)

    def test_latest_restore_accepts_explicit_empty_target_time_value(self):
        scenario = self.scenario()
        _, target = scenario.prepare_restore_ready()
        namespace = scenario.config.latest_namespace
        scenario.rendered_environment_overrides[
            (namespace, "WALG_RESTORE_TARGET_TIME")
        ] = {"name": "WALG_RESTORE_TARGET_TIME", "value": ""}

        scenario.harness.restore_latest(target)

        self.assertIn(namespace, scenario.harness._restore_completed)

    def test_restore_workloads_reject_value_from_spoofing(self):
        cases = (
            (
                "latest-omitted-plain-value",
                "restore_latest",
                "WALG_RESTORE_TARGET_TIME",
                None,
            ),
            (
                "latest-explicit-empty-plain-value",
                "restore_latest",
                "WALG_RESTORE_TARGET_TIME",
                "",
            ),
            (
                "latest-exact-backup-name",
                "restore_latest",
                "WALG_RESTORE_BACKUP_NAME",
                "LATEST",
            ),
            (
                "pitr-exact-target-time",
                "restore_pitr",
                "WALG_RESTORE_TARGET_TIME",
                "database-target",
            ),
        )
        for label, method_name, name, plain_value in cases:
            with self.subTest(case=label):
                scenario = self.scenario()
                _, target = scenario.prepare_restore_ready()
                namespace = (
                    scenario.config.latest_namespace
                    if method_name == "restore_latest"
                    else scenario.config.pitr_namespace
                )
                entry = {
                    "name": name,
                    "valueFrom": {
                        "fieldRef": {
                            "apiVersion": "v1",
                            "fieldPath": "metadata.name",
                        }
                    },
                }
                if plain_value is not None:
                    entry["value"] = (
                        target.isoformat()
                        if plain_value == "database-target"
                        else plain_value
                    )
                scenario.rendered_environment_overrides[(namespace, name)] = entry

                with self.assertRaisesRegex(
                    RuntimeError, "isolated restore contract"
                ):
                    getattr(scenario.harness, method_name)(target)

                self.assert_not_accepted(scenario, namespace)

    def test_pitr_restore_workload_requires_exact_nonempty_target_time(self):
        cases = (
            ("exact", "database-target", True),
            ("different", "2000-01-01T00:00:00+00:00", False),
            ("empty", "", False),
        )
        for label, rendered_value, accepted in cases:
            with self.subTest(value=label):
                scenario = self.scenario()
                _, target = scenario.prepare_restore_ready()
                namespace = scenario.config.pitr_namespace
                scenario.rendered_environment_overrides[
                    (namespace, "WALG_RESTORE_TARGET_TIME")
                ] = {
                    "name": "WALG_RESTORE_TARGET_TIME",
                    "value": (
                        target.isoformat()
                        if rendered_value == "database-target"
                        else rendered_value
                    ),
                }

                if accepted:
                    scenario.harness.restore_pitr(target)
                else:
                    with self.assertRaisesRegex(
                        RuntimeError, "isolated restore contract"
                    ):
                        scenario.harness.restore_pitr(target)

                self.assertEqual(
                    namespace in scenario.harness._restore_completed, accepted
                )

    def test_sql_helpers_authenticate_over_loopback_without_exposing_passwords(self):
        scenario = self.scenario()
        harness = scenario.harness
        harness._source_image = scenario.config.image
        harness.install_source_cluster()
        source_sql = "SELECT pg_current_wal_lsn()"
        target_sql = "SELECT pg_current_wal_lsn()"

        self.assertEqual(
            harness._sql("drycc-database-0", source_sql), "0/3000000"
        )
        self.assertEqual(
            harness._sql_target(
                scenario.config.latest_namespace, "drycc-database-0", target_sql
            ),
            "0/5000000",
        )

        sql_calls = scenario.runner.calls[-2:]
        expectations = (
            (scenario.config.source_namespace, "postgres", source_sql),
            (scenario.config.latest_namespace, "postgres", target_sql),
        )
        for call, (namespace, database, sql) in zip(sql_calls, expectations):
            args = call["args"]
            self.assertEqual(args[:2], ["kubectl", "exec"])
            self.assertEqual(args[args.index("--namespace") + 1], namespace)
            self.assertEqual(call["timeout"], 60)
            command = args[args.index("--") + 1 :]
            self.assertEqual(command[:3], ["init-stack", "bash", "-c"])
            self.assertEqual(command[4], "psql")
            self.assertEqual(command[5:], [database, sql])
            script = command[3]
            self.assertIn("--host=127.0.0.1", script)
            self.assertIn(
                'export PGPASSWORD="$DRYCC_DATABASE_SUPERUSER_PASSWORD"', script
            )
            self.assertIn('--username="$DRYCC_DATABASE_SUPERUSER"', script)
            self.assertIn("exec psql -X -w", script)
            self.assertIn("ON_ERROR_STOP=1", script)
            self.assertIn('--dbname="$1"', script)
            self.assertIn('--command="$2"', script)

        generated_passwords = tuple(harness._database_credentials.values())
        self.assertEqual(len(generated_passwords), 3)
        command_arguments = "\n".join(
            argument for call in scenario.runner.calls for argument in call["args"]
        )
        fake_log = json.dumps(scenario.runner.calls)
        for password in generated_passwords:
            self.assertFalse(password in command_arguments)
            self.assertFalse(password in fake_log)

    def test_restore_timeline_and_named_pitr_contract(self):
        scenario = self.scenario()
        scenario.prepare_seeded_source()
        evidence = scenario.harness.run_source_backup()
        target = scenario.harness.prepare_restore_timeline()

        self.assertEqual(target, scenario.database_target)
        self.assertIsNotNone(target.tzinfo)
        self.assertIsNotNone(target.utcoffset())
        self.assertGreater(target, evidence.finish_time)
        commands = [" ".join(call["args"]) for call in scenario.runner.calls]

        def next_index(fragment, start):
            return next(
                index
                for index in range(start, len(commands))
                if fragment in commands[index]
            )

        backup_index = next_index("create job", 0)
        self.assertIn("source-backup", commands[backup_index])
        kept_index = next_index("VALUES ('pitr-kept')", backup_index)
        kept_switch = next_index("pg_switch_wal", kept_index)
        kept_archive = next_index("pg_stat_archiver", kept_switch)
        target_index = next_index("clock_timestamp()", kept_archive)
        delete_index = next_index("DELETE FROM walg_e2e_business", target_index)
        self.assertIn("latest-only", commands[delete_index])
        latest_switch = next_index("pg_switch_wal", delete_index)
        next_index("pg_stat_archiver", latest_switch)
        self.assertEqual(scenario.source_rows, ["original", "latest-only"])
        self.assertFalse(scenario.installed_targets)

    def test_restore_timeline_requires_exact_transaction_wal_archival(self):
        target_six = "000000010000000000000006"
        target_seven = "000000010000000000000007"
        for failure, archived in (
            ("older-backlog", "000000010000000000000005"),
            ("never-archived", "000000010000000000000004"),
        ):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                scenario.prepare_seeded_source()
                scenario.harness.run_source_backup()
                scenario.source_switch_targets = [target_six, target_seven]
                scenario.source_archive_sequences = [[archived], [target_seven]]
                with mock.patch.object(kind_e2e, "ARCHIVER_TIMEOUT", 0, create=True):
                    with self.assertRaisesRegex(RuntimeError, "archiv|WAL|segment"):
                        scenario.harness.prepare_restore_timeline()
                self.assertEqual(scenario.source_transaction_switches, [target_six])
                self.assertFalse(scenario.installed_targets)
                self.assertFalse(scenario.harness._restore_requests)

        scenario = self.scenario()
        scenario.prepare_seeded_source()
        scenario.harness.run_source_backup()
        scenario.source_switch_targets = [target_six, target_seven]
        scenario.source_archive_sequences = [
            ["000000010000000000000005", target_six],
            [target_six, "000000010000000000000008"],
        ]
        with (
            mock.patch.object(kind_e2e, "ARCHIVER_TIMEOUT", 1, create=True),
            mock.patch.object(kind_e2e.time, "sleep", return_value=None),
        ):
            target = scenario.harness.prepare_restore_timeline()
        self.assertEqual(target, scenario.database_target)
        self.assertEqual(
            scenario.source_transaction_switches, [target_six, target_seven]
        )
        self.assertEqual(
            scenario.source_last_archived, "000000010000000000000008"
        )

    def test_restore_timeline_rejects_malformed_or_other_timeline_wal(self):
        target = "000000010000000000000006"
        for failure, switch_target, archived in (
            ("malformed-target", target + ".backup", target),
            ("prefix-is-not-a-wal-file", target, target + "0"),
            ("other-timeline", target, "000000020000000000000006"),
        ):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                scenario.prepare_seeded_source()
                scenario.harness.run_source_backup()
                scenario.source_switch_targets = [switch_target]
                scenario.source_archive_sequences = [[archived]]
                with mock.patch.object(kind_e2e, "ARCHIVER_TIMEOUT", 0, create=True):
                    with self.assertRaisesRegex(RuntimeError, "WAL|timeline|segment"):
                        scenario.harness.prepare_restore_timeline()
                self.assertFalse(scenario.installed_targets)
                self.assertFalse(scenario.harness._restore_requests)

    def test_latest_rejects_changed_source_backups_before_helm(self):
        for failure in ("new-completed", "retained-missing"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                evidence, target = scenario.prepare_restore_ready()
                if failure == "new-completed":
                    scenario.backup_after.append(
                        scenario.backup_record("base_000000010000000000000009")
                    )
                else:
                    scenario.backup_after = [scenario.old_backup]
                with self.assertRaisesRegex(RuntimeError, "backup|LATEST|retained"):
                    scenario.harness.restore_latest(target)
                self.assert_no_helm_or_target_backup(scenario)
                self.assertFalse(scenario.installed_targets)
                self.assertFalse(scenario.source_cronjob_suspend)
                self.assertEqual(scenario.source_suspend_patch_attempts[-1], False)
                self.assertNotEqual(evidence.name, "LATEST")

    def test_latest_rejects_pending_job_race_before_helm(self):
        scenario = self.scenario()
        scenario.prepare_seeded_source()
        evidence = scenario.harness.run_source_backup()
        scenario.source_preexisting_backup_status = {}
        newer_backup = "base_000000010000000000000009"
        scenario.source_backup_at_helm = newer_backup
        target = scenario.harness.prepare_restore_timeline()

        with self.assertRaisesRegex(
            RuntimeError, "terminal-successful|Complete|backup Job"
        ):
            scenario.harness.restore_latest(target)

        self.assertEqual(evidence.name, "base_000000010000000000000004")
        self.assertEqual(scenario.source_helm_observations, [])
        self.assert_no_helm_or_target_backup(scenario)
        self.assertFalse(scenario.installed_targets)
        self.assertFalse(scenario.source_cronjob_suspend)

    def test_latest_rejects_nonterminal_or_malformed_backup_job_status(self):
        cases = (
            ("pending", {}),
            ("active", {"active": 1}),
            (
                "failed",
                {
                    "failed": 1,
                    "conditions": [{"type": "Failed", "status": "True"}],
                },
            ),
            (
                "unknown",
                {"conditions": [{"type": "Complete", "status": "Unknown"}]},
            ),
            ("malformed", {"conditions": "malformed"}),
        )
        for label, status in cases:
            with self.subTest(status=label):
                scenario = self.scenario()
                scenario.prepare_seeded_source()
                scenario.harness.run_source_backup()
                scenario.source_preexisting_backup_status = status
                target = scenario.harness.prepare_restore_timeline()

                with self.assertRaisesRegex(
                    RuntimeError, "terminal-successful|Complete|backup Job"
                ):
                    scenario.harness.restore_latest(target)

                self.assert_no_helm_or_target_backup(scenario)
                self.assertFalse(scenario.installed_targets)
                self.assertFalse(scenario.source_cronjob_suspend)

    def test_latest_allows_terminal_successful_evidence_jobs(self):
        scenario = self.scenario()
        scenario.prepare_seeded_source()
        scenario.harness.run_source_backup()
        scenario.source_preexisting_backup_status = {
            "succeeded": 1,
            "conditions": [{"type": "Complete", "status": "True"}],
        }
        target = scenario.harness.prepare_restore_timeline()

        scenario.harness.restore_latest(target)

        self.assertIn(
            scenario.config.latest_namespace, scenario.harness._restore_completed
        )
        self.assertFalse(
            any(
                call["args"][0] == "kubectl"
                and call["args"][1:2] == ["delete"]
                and "job" in call["args"]
                for call in scenario.runner.calls
            )
        )

    def test_latest_baseline_is_retained_backup_not_suspension_time(self):
        scenario = self.scenario()
        scenario.prepare_seeded_source()
        evidence = scenario.harness.run_source_backup()
        scenario.backup_after.append(
            scenario.backup_record("base_000000010000000000000009")
        )
        target = scenario.harness.prepare_restore_timeline()

        with self.assertRaisesRegex(RuntimeError, "New completed|retained|LATEST"):
            scenario.harness.restore_latest(target)
        self.assert_no_helm_or_target_backup(scenario)
        self.assertFalse(scenario.installed_targets)
        self.assertFalse(scenario.source_cronjob_suspend)
        self.assertNotEqual(evidence.name, "LATEST")

    def test_latest_source_suspension_is_verified_and_restored(self):
        scenario = self.scenario()
        scenario.prepare_seeded_source()
        scenario.harness.run_source_backup()
        scenario.source_ignore_suspend_patch = True
        with self.assertRaisesRegex(RuntimeError, "suspend|CronJob"):
            scenario.harness.prepare_restore_timeline()
        self.assertEqual(scenario.source_rows, ["original"])
        self.assertFalse(scenario.source_cronjob_suspend)
        self.assertFalse(scenario.installed_targets)

        for original in (False, True):
            with self.subTest(original=original):
                scenario = self.scenario()
                scenario.source_cronjob_suspend = original
                _, target = scenario.prepare_restore_ready()
                self.assertTrue(scenario.source_cronjob_suspend)
                scenario.harness.restore_latest(target)
                self.assertEqual(scenario.source_cronjob_suspend, original)
                self.assertEqual(scenario.source_suspend_patch_attempts[0], True)
                self.assertEqual(scenario.source_suspend_patch_attempts[-1], original)
                self.assertTrue(scenario.source_cronjob_observations)

        scenario = self.scenario()
        _, target = scenario.prepare_restore_ready()
        scenario.source_fail_restore_suspend = True
        with self.assertRaisesRegex(RuntimeError, "restore|suspend|CronJob"):
            scenario.harness.restore_latest(target)
        self.assertTrue(scenario.source_cronjob_suspend)
        self.assertNotIn(
            scenario.config.latest_namespace, scenario.harness._restore_completed
        )

    def test_restore_rejects_missing_naive_and_not_later_targets_before_mutation(self):
        finish = datetime(2026, 12, 4, 3, 5, tzinfo=timezone.utc)
        cases = (
            ("missing", None),
            ("naive", datetime(2026, 12, 4, 3, 6, 30)),
            ("at-finish", finish),
            ("before-finish", datetime(2026, 12, 4, 3, 4, tzinfo=timezone.utc)),
        )
        for name, target in cases:
            for method_name in ("restore_latest", "restore_pitr"):
                with self.subTest(name=name, method=method_name):
                    scenario = self.scenario()
                    scenario.prepare_seeded_source()
                    scenario.harness._source_backup = kind_e2e.BackupEvidence(
                        name="base_000000010000000000000004",
                        finish_time=finish,
                        wal_json={},
                    )
                    with self.assertRaisesRegex(
                        (TypeError, ValueError), "target|timezone|later"
                    ):
                        getattr(scenario.harness, method_name)(target)
                    self.assert_no_helm_or_target_backup(scenario)

    def test_restore_rejects_latest_pitr_equal_or_noncanonical_prefixes(self):
        for failure in ("latest-pitr", "equal", "source-slash", "target-slash"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                evidence, target = scenario.prepare_restore_ready()
                if failure == "latest-pitr":
                    scenario.harness._source_backup = kind_e2e.BackupEvidence(
                        name="LATEST",
                        finish_time=evidence.finish_time,
                        wal_json=evidence.wal_json,
                    )
                elif failure == "equal":
                    scenario.harness._source_prefix = scenario.target_prefix(
                        scenario.config.pitr_namespace
                    )
                elif failure == "source-slash":
                    scenario.harness._source_prefix += "/"
                if failure == "target-slash":
                    with mock.patch.object(
                        scenario.harness,
                        "_target_prefix",
                        return_value=scenario.target_prefix(
                            scenario.config.pitr_namespace
                        )
                        + "/",
                        create=True,
                    ):
                        with self.assertRaisesRegex(ValueError, "canonical|trailing"):
                            scenario.harness.restore_pitr(target)
                else:
                    with self.assertRaisesRegex(
                        ValueError, "LATEST|specific|differ|canonical|trailing"
                    ):
                        scenario.harness.restore_pitr(target)
                self.assertFalse(scenario.installed_targets)
                self.assertFalse(scenario.target_backup_created)

    def test_existing_or_failed_empty_target_dcs_probe_stops_before_helm(self):
        for probe in ("existing", "error"):
            with self.subTest(probe=probe):
                scenario = self.scenario()
                _, target = scenario.prepare_restore_ready()
                scenario.target_namespace_probe = probe
                with self.assertRaisesRegex(RuntimeError, "DCS|namespace|detect|exist"):
                    scenario.harness.restore_latest(target)
                self.assertFalse(scenario.installed_targets)
                self.assertFalse(scenario.target_backup_created)

    def test_all_source_latest_and_pitr_upgrades_share_one_prepared_chart(self):
        scenario = self.scenario()
        scenario.harness._source_image = scenario.config.image
        scenario.harness.install_source_cluster()
        _, target = scenario.prepare_restore_ready()

        scenario.harness.restore_latest(target)
        scenario.harness.restore_pitr(target)

        prepared_chart = scenario.config.work_directory / "database-chart"
        helm_calls = [
            call
            for call in scenario.runner.calls
            if call["args"][0] == "helm"
        ]
        builds = [
            call
            for call in helm_calls
            if call["args"][1:3] == ["dependency", "build"]
        ]
        upgrades = [
            call
            for call in helm_calls
            if call["args"][1:3] == ["upgrade", "--install"]
        ]
        self.assertEqual(
            [call["args"] for call in builds],
            [["helm", "dependency", "build", str(prepared_chart)]],
        )
        self.assertEqual(
            scenario.chart_dependency_builds, [(str(prepared_chart), True)]
        )
        self.assertEqual(len(helm_calls), len(builds) + len(upgrades))
        self.assertEqual(len(upgrades), 5)
        self.assertEqual(
            [call["args"][4] for call in upgrades],
            [str(prepared_chart)] * 5,
        )
        self.assertEqual(
            [call["args"][call["args"].index("--namespace") + 1] for call in upgrades],
            [
                scenario.config.source_namespace,
                scenario.config.latest_namespace,
                scenario.config.latest_namespace,
                scenario.config.pitr_namespace,
                scenario.config.pitr_namespace,
            ],
        )
        self.assertLess(
            scenario.runner.calls.index(builds[0]),
            scenario.runner.calls.index(upgrades[0]),
        )
        self.assertNotIn(
            str(ROOT / "charts" / "database"),
            [argument for call in helm_calls for argument in call["args"]],
        )

    def test_latest_and_named_pitr_are_isolated_and_complete_new_target_backups(self):
        scenario = self.scenario()
        evidence, target = scenario.prepare_restore_ready()
        scenario.harness.restore_latest(target)
        scenario.harness.restore_pitr(target)

        source_prefix = (
            f"s3://{scenario.config.run_id}/{scenario.config.source_namespace}/"
            "drycc-database/pg18"
        )
        prefixes = {source_prefix}
        for mode, namespace, backup_name, target_time, rows in (
            (
                "latest",
                scenario.config.latest_namespace,
                "LATEST",
                "",
                {"original", "latest-only"},
            ),
            (
                "pitr",
                scenario.config.pitr_namespace,
                evidence.name,
                target.isoformat(),
                {"original", "pitr-kept"},
            ),
        ):
            with self.subTest(mode=mode):
                restore = json.loads(
                    (
                        scenario.config.work_directory / f"{mode}-restore-values.json"
                    ).read_text(encoding="utf-8")
                )
                disabled = json.loads(
                    (
                        scenario.config.work_directory
                        / f"{mode}-post-restore-values.json"
                    ).read_text(encoding="utf-8")
                )
                target_prefix = scenario.target_prefix(namespace)
                prefixes.add(target_prefix)
                self.assertNotEqual(target_prefix, source_prefix)
                self.assertFalse(target_prefix.endswith("/"))
                self.assertEqual(restore["walG"]["prefix"], target_prefix)
                self.assertEqual(
                    restore["walG"]["restore"],
                    {
                        "enabled": True,
                        "sourcePrefix": source_prefix,
                        "backupName": backup_name,
                        "targetTime": target_time,
                    },
                )
                self.assertFalse(disabled["walG"]["restore"]["enabled"])
                self.assertEqual(disabled["walG"]["prefix"], target_prefix)
                observations = scenario.cronjob_observations[namespace]
                self.assertIn(False, observations)
                first_unsuspended = observations.index(False)
                self.assertTrue(observations[:first_unsuspended])
                self.assertTrue(all(observations[:first_unsuspended]))
                self.assertIn(True, observations[first_unsuspended:])
                self.assertFalse(observations[-1])
                self.assertEqual(
                    scenario.target_suspend_patch_attempts[namespace], [True, False]
                )
                self.assertIs(
                    scenario.target_backup_create_suspension[namespace], True
                )
                self.assertIn(namespace, scenario.harness._restore_completed)
                self.assertEqual(
                    set(scenario.target_rows[namespace]),
                    rows,
                )
                self.assertIn(namespace, scenario.target_backup_created)
                self.assertIn(
                    namespace,
                    scenario.harness._post_restore_backups,
                )
        self.assertEqual(len(prefixes), 3)
        self.assertNotEqual(evidence.name, "LATEST")
        commands = [" ".join(call["args"]) for call in scenario.runner.calls]
        self.assertFalse(any(" initdb" in command for command in commands))
        self.assertFalse(
            any(call["args"][1:2] == ["delete"] for call in scenario.runner.calls)
        )
        for namespace in scenario.target_namespaces:
            target_commands = [
                command
                for command in commands
                if f"--namespace {namespace}" in command
            ]
            self.assertTrue(any("wal-verify" in command for command in target_commands))
            self.assertTrue(any("pg_switch_wal" in command for command in target_commands))
        source_guard_calls = [
            command
            for command in commands
            if f"--namespace {scenario.config.source_namespace}" in command
            and ("pg_control_system" in command or "get pvc" in command)
        ]
        self.assertGreaterEqual(len(source_guard_calls), 6)

    def test_source_and_target_markers_are_unique_and_ordered_before_archiver_checks(self):
        scenario = self.scenario()
        _, target = scenario.prepare_restore_ready()

        scenario.harness.restore_latest(target)
        scenario.harness.restore_pitr(target)

        expected_markers = [
            f"{scenario.config.run_id}-archive-{sequence}"
            for sequence in range(1, 4)
        ]
        self.assertEqual(scenario.restore_point_markers, expected_markers)
        self.assertEqual(len(set(scenario.restore_point_markers)), 3)
        self.assertTrue(all(scenario.restore_point_markers))
        commands = [" ".join(call["args"]) for call in scenario.runner.calls]
        fragments = (
            "pg_create_restore_point",
            "pg_stat_archiver",
            "pg_switch_wal",
            "pg_stat_archiver",
        )
        for namespace in (
            scenario.config.latest_namespace,
            scenario.config.pitr_namespace,
        ):
            with self.subTest(namespace=namespace):
                target_commands = [
                    command
                    for command in commands
                    if f"--namespace {namespace}" in command
                ]
                switch_indexes = [
                    index
                    for index, command in enumerate(target_commands)
                    if "pg_switch_wal" in command
                ]
                self.assertEqual(len(switch_indexes), 1)
                switch_index = switch_indexes[0]
                ordered = target_commands[switch_index - 2 : switch_index + 2]
                self.assertEqual(len(ordered), len(fragments))
                for fragment, command in zip(fragments, ordered):
                    self.assertIn(fragment, command)

    def test_target_marker_failure_blocks_baseline_switch_and_poll(self):
        for failure in ("command", "invalid-lsn"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                _, target = scenario.prepare_restore_ready()
                namespace = scenario.config.latest_namespace
                if failure == "command":
                    scenario.restore_point_error = subprocess.CalledProcessError(
                        59, ["psql"], stderr="target restore point failure"
                    )
                else:
                    scenario.restore_point_lsn = "not-an-lsn\n"

                with self.assertRaises(
                    (subprocess.CalledProcessError, RuntimeError)
                ):
                    scenario.harness.restore_latest(target)

                target_commands = [
                    " ".join(call["args"])
                    for call in scenario.runner.calls
                    if f"--namespace {namespace}" in " ".join(call["args"])
                ]
                marker_indexes = [
                    index
                    for index, command in enumerate(target_commands)
                    if "pg_create_restore_point" in command
                ]
                self.assertEqual(len(marker_indexes), 1)
                after_marker = target_commands[marker_indexes[0] + 1 :]
                self.assertFalse(
                    any("pg_switch_wal" in command for command in after_marker)
                )
                self.assertFalse(
                    any("pg_stat_archiver" in command for command in after_marker)
                )
                self.assertNotIn(namespace, scenario.harness._restore_completed)
                self.assertFalse(scenario.target_cronjob_suspension[namespace])

    def test_bootstrap_requires_exact_mode_specific_recovery_target_time(self):
        for failure in ("latest-unexpected", "pitr-wrong", "pitr-missing"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                _, target = scenario.prepare_restore_ready()
                latest = failure == "latest-unexpected"
                namespace = (
                    scenario.config.latest_namespace if latest else scenario.config.pitr_namespace
                )
                if failure == "latest-unexpected":
                    scenario.bootstrap_config[namespace] = scenario.bootstrap_config[
                        namespace
                    ].replace(
                        "      recovery_target_action: promote\n",
                        "      recovery_target_action: promote\n"
                        f"      recovery_target_time: '{target.isoformat()}'\n",
                    )
                elif failure == "pitr-wrong":
                    scenario.bootstrap_config[namespace] = scenario.bootstrap_config[
                        namespace
                    ].replace(target.isoformat(), "2000-01-01T00:00:00+00:00")
                else:
                    scenario.bootstrap_config[namespace] = "\n".join(
                        line
                        for line in scenario.bootstrap_config[namespace].splitlines()
                        if "recovery_target_time:" not in line
                    ) + "\n"

                with self.assertRaisesRegex(RuntimeError, "recovery_target_time"):
                    if latest:
                        scenario.harness.restore_latest(target)
                    else:
                        scenario.harness.restore_pitr(target)

                self.assert_not_accepted(scenario, namespace)
                self.assertNotIn(namespace, scenario.harness._post_restore_backups)

    def test_post_restore_rejects_empty_pending_and_nonterminal_target_jobs(self):
        cases = (
            ("empty", {}),
            ("active", {"active": 1}),
            (
                "failed",
                {
                    "failed": 1,
                    "conditions": [{"type": "Failed", "status": "True"}],
                },
            ),
            (
                "unknown",
                {"conditions": [{"type": "Complete", "status": "Unknown"}]},
            ),
            ("malformed", {"conditions": "malformed"}),
        )
        for label, status in cases:
            with self.subTest(status=label):
                scenario = self.scenario()
                _, target = scenario.prepare_restore_ready()
                namespace = scenario.config.latest_namespace
                scenario.target_preexisting_backup_status[namespace] = status

                with self.assertRaisesRegex(
                    RuntimeError, "terminal-successful|Complete|backup Job"
                ):
                    scenario.harness.restore_latest(target)

                self.assert_not_accepted(scenario, namespace)
                self.assertNotIn(
                    namespace, scenario.harness._post_restore_backups
                )
                self.assertFalse(scenario.target_cronjob_suspension[namespace])

    def test_post_restore_failure_paths_restore_the_unsuspended_state(self):
        for failure in ("suspend-readback", "failed-job", "wal-verification"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                _, target = scenario.prepare_restore_ready()
                namespace = scenario.config.latest_namespace
                if failure == "suspend-readback":
                    scenario.target_ignore_suspend_patch.add(namespace)
                elif failure == "failed-job":
                    scenario.target_backup_failed.add(namespace)
                else:
                    scenario.target_wal_verify[namespace] = "integrity"

                with self.assertRaises(RuntimeError):
                    scenario.harness.restore_latest(target)

                self.assertEqual(
                    scenario.target_suspend_patch_attempts[namespace], [True, False]
                )
                self.assertFalse(scenario.target_cronjob_suspension[namespace])
                self.assertNotIn(namespace, scenario.harness._restore_completed)
                self.assertNotIn(namespace, scenario.harness._post_restore_backups)
                if failure == "suspend-readback":
                    self.assertNotIn(namespace, scenario.target_backup_created)
                else:
                    self.assertIn(namespace, scenario.target_backup_created)

    def test_post_restore_unsuspend_failure_blocks_acceptance(self):
        for primary_failure in (False, True):
            with self.subTest(primary_failure=primary_failure):
                scenario = self.scenario()
                _, target = scenario.prepare_restore_ready()
                namespace = scenario.config.latest_namespace
                if primary_failure:
                    scenario.target_backup_failed.add(namespace)
                scenario.target_fail_restore_suspend.add(namespace)

                with self.assertRaises(RuntimeError) as raised:
                    scenario.harness.restore_latest(target)

                self.assertEqual(
                    scenario.target_suspend_patch_attempts[namespace], [True, False]
                )
                self.assertTrue(scenario.target_cronjob_suspension[namespace])
                self.assertNotIn(namespace, scenario.harness._restore_completed)
                self.assertNotIn(namespace, scenario.harness._post_restore_backups)
                if primary_failure:
                    self.assertIn("Job", str(raised.exception))
                    self.assertTrue(
                        any(
                            "unsuspend" in note.lower()
                            for note in getattr(raised.exception, "__notes__", [])
                        )
                    )

    def test_post_restore_allows_terminal_successful_evidence_jobs(self):
        scenario = self.scenario()
        _, target = scenario.prepare_restore_ready()
        namespace = scenario.config.latest_namespace
        scenario.target_preexisting_backup_status[namespace] = {
            "succeeded": 1,
            "conditions": [{"type": "Complete", "status": "True"}],
        }

        scenario.harness.restore_latest(target)

        self.assertIn(namespace, scenario.harness._restore_completed)
        self.assertEqual(scenario.target_suspend_patch_attempts[namespace], [True, False])
        self.assertIs(scenario.target_backup_create_suspension[namespace], True)
        self.assertFalse(scenario.target_cronjob_suspension[namespace])

    def test_data_bootstrap_replay_streaming_slot_command_and_source_failures_are_fatal(self):
        failures = (
            "data",
            "bootstrap",
            "replay",
            "streaming",
            "slot",
            "command",
            "source-preservation",
        )
        for failure in failures:
            with self.subTest(failure=failure):
                scenario = self.scenario()
                _, target = scenario.prepare_restore_ready()
                namespace = scenario.config.latest_namespace
                if failure == "data":
                    scenario.target_rows[namespace] = [
                        "original",
                        "latest-only",
                        "pitr-kept",
                    ]
                elif failure == "bootstrap":
                    scenario.bootstrap_config[namespace] += (
                        "  initdb:\n    - auth-local: trust\n"
                    )
                elif failure == "replay":
                    scenario.target_replica_health["replay_lsn"] = "0/1"
                elif failure == "streaming":
                    scenario.target_primary_health["streaming_replicas"] = 0
                elif failure == "slot":
                    scenario.target_primary_health["active_physical_slots"] = 0
                elif failure == "command":
                    scenario.fail_command_fragment = "cat /data/patroni.yaml"
                else:
                    scenario.source_stateful_uid = "replacement-statefulset-uid"
                with mock.patch.object(kind_e2e, "SOURCE_TIMEOUT", 0, create=True):
                    with self.assertRaises((RuntimeError, subprocess.CalledProcessError)):
                        scenario.harness.restore_latest(target)
                self.assert_not_accepted(scenario, namespace)
                self.assertNotIn(namespace, scenario.post_restore_targets)

    def test_post_restore_disable_new_backup_and_semantic_wal_are_mandatory(self):
        failures = (
            "suspend",
            "rendered-prefix",
            "restore-env-leak",
            "job",
            "missing-backup",
            "integrity",
            "timeline",
        )
        for failure in failures:
            with self.subTest(failure=failure):
                scenario = self.scenario()
                _, target = scenario.prepare_restore_ready()
                namespace = scenario.config.latest_namespace
                if failure == "suspend":
                    scenario.post_cronjob_suspend = True
                elif failure == "rendered-prefix":
                    scenario.rendered_prefix_override[namespace] = (
                        scenario.harness._source_prefix
                    )
                elif failure == "restore-env-leak":
                    scenario.rendered_restore_env_leak = True
                elif failure == "job":
                    scenario.target_backup_failed.add(namespace)
                elif failure == "missing-backup":
                    scenario.target_no_new_backup.add(namespace)
                else:
                    scenario.target_wal_verify[namespace] = failure
                with self.assertRaises(RuntimeError):
                    scenario.harness.restore_latest(target)
                self.assertNotIn(namespace, scenario.harness._restore_completed)
                self.assertNotIn(namespace, scenario.harness._post_restore_backups)
                if failure in {"suspend", "rendered-prefix", "restore-env-leak"}:
                    self.assertNotIn(namespace, scenario.target_backup_created)


class ReplicaRebuildScenario(RestoreScenario):
    """Stateful fake source topology/PVC boundary for the final scenario."""

    def __init__(self, root, pid=9000):
        super().__init__(root, pid)
        self.prepare_seeded_source()
        self.harness._source_backup = kind_e2e.BackupEvidence(
            name=self.new_backup["backup_name"],
            finish_time=datetime(2026, 12, 4, 3, 5, tzinfo=timezone.utc),
            wal_json={},
        )
        self.harness._restore_completed = set(self.target_namespaces)
        self.source_primary = "drycc-database-0"
        self.source_replica = "drycc-database-1"
        self.source_topology_sequence = []
        self.source_replicas = 2
        self.source_pod_deleted = False
        self.source_pvc_deleted = False
        self.source_rebuilt = False
        self.source_pod_absence_probes = 0
        self.source_pod_uids = ["source-pod-0-uid", "source-pod-1-uid"]
        self.source_pod_claims = None
        self.source_scale_observations = []
        self.source_scale_pause_states = []
        self.source_pvc_delete_calls = []
        self.source_pvc_delete_pause_states = []
        self.source_failover_calls = []
        self.source_candidate_health_calls = 0
        self.source_current_lsn = "0/3000000"
        self.source_primary_advance_on_candidate_health = None
        self.source_pause_calls = []
        self.source_paused = False
        self.source_pause_failure = None
        self.source_resume_failure = None
        self.source_final_topology_failure = False
        self.source_final_role_change = None
        self.source_role_overrides = {}
        self.source_final_role_checks = []
        self.source_rows = ["original", "latest-only"]
        self.source_replica_logs = (
            "INFO trying to bootstrap using wal_g\n"
            "INFO replica has been created using wal_g\n"
        )
        self.pg_version_output = "18\n"
        self.candidate_health = {
            "in_recovery": True,
            "receiver_status": "streaming",
            "receive_lsn": "0/3000000",
            "replay_lsn": "0/3000000",
            "replay_pause_state": "not paused",
            "replay_lag_bytes": 0,
        }
        self.rebuilt_primary_health = dict(self.primary_health)
        self.rebuilt_replica_health = {
            **self.replica_health,
            "receive_lsn": "0/7000000",
            "replay_lsn": "0/7000000",
        }
        self.reuse_old_target_pvc = False
        self.change_survivor_pvc = False

    def source_topology(self):
        if self.source_topology_sequence:
            return self.source_topology_sequence.pop(0)
        return self.source_primary, self.source_replica

    def source_patroni_document(self):
        primary, replica = self.source_topology()
        return [
            {
                "Cluster": "drycc-database",
                "Member": primary,
                "Host": "10.244.0.10",
                "Role": "Leader",
                "State": self.patroni_leader_state,
                "TL": 1,
                "Lag in MB": "",
            },
            {
                "Cluster": "drycc-database",
                "Member": replica,
                "Host": "10.244.0.11",
                "Role": "Replica",
                "State": self.patroni_replica_state,
                "TL": 1,
                "Lag in MB": 0,
            },
        ]

    def source_pod(self, name):
        ordinal = int(name.rsplit("-", 1)[1])
        claims = self.source_pod_claims
        if claims is None:
            claims = [f"database-data-{name}"]
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": name,
                "namespace": self.config.source_namespace,
                "uid": self.source_pod_uids[ordinal],
                "ownerReferences": [
                    {
                        "apiVersion": "apps/v1",
                        "kind": "StatefulSet",
                        "name": "drycc-database",
                        "uid": self.source_stateful_uid,
                        "controller": True,
                    }
                ],
            },
            "spec": {
                "containers": [
                    {
                        "name": "drycc-database",
                        "image": self.image(),
                        "imagePullPolicy": "IfNotPresent",
                    }
                ],
                "volumes": [
                    {
                        "name": f"database-data-{index}",
                        "persistentVolumeClaim": {"claimName": claim},
                    }
                    for index, claim in enumerate(claims)
                ],
            },
            "status": {
                "phase": "Running",
                "containerStatuses": [{"ready": True}],
            },
        }

    def source_pvc(self, name):
        ordinal = int(name.rsplit("-", 1)[1])
        uid = self.source_pvc_uids[ordinal]
        return {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {
                "name": name,
                "namespace": self.config.source_namespace,
                "uid": uid,
            },
            "spec": {"volumeName": "pv-" + uid},
            "status": {"phase": "Bound"},
        }

    @staticmethod
    def replica_count(action):
        if "--replicas" in action:
            return int(action[action.index("--replicas") + 1])
        return int(next(value.split("=", 1)[1] for value in action if value.startswith("--replicas=")))

    def response(self, args):
        tool = Path(args[0]).name
        action = args[1:]
        namespace = (
            action[action.index("--namespace") + 1]
            if "--namespace" in action
            else ""
        )
        if tool == "kubectl" and namespace == self.config.source_namespace:
            if action[:2] == ["get", "pods"]:
                result = json.loads(super().response(args))
                if self.source_pod_deleted:
                    result["items"] = [
                        item for item in result["items"]
                        if item["metadata"]["name"] != "drycc-database-1"
                    ]
                return json.dumps(result)
            if action[:2] == ["get", "pod"]:
                name = action[2]
                if name == "drycc-database-1" and self.source_pod_deleted:
                    self.source_pod_absence_probes += 1
                    return subprocess.CalledProcessError(
                        1, args, stderr=f"Error from server (NotFound): pods {name} not found"
                    )
                return json.dumps(self.source_pod(name))
            if (
                action[:2] == ["get", "pvc"]
                and len(action) > 2
                and not action[2].startswith("-")
            ):
                name = action[2]
                if name == "database-data-drycc-database-1" and self.source_pvc_deleted:
                    return subprocess.CalledProcessError(
                        1, args, stderr=f"Error from server (NotFound): pvc {name} not found"
                    )
                return json.dumps(self.source_pvc(name))
            if action[:2] == ["get", "statefulset"]:
                result = json.loads(super().response(args))
                result["spec"]["replicas"] = self.source_replicas
                result["spec"]["selector"] = {
                    "matchLabels": {
                        "app": "drycc-database",
                        "cluster-name": "drycc-database",
                    }
                }
                result["spec"]["volumeClaimTemplates"] = [
                    {"metadata": {"name": "database-data"}}
                ]
                return json.dumps(result)
            if action[:2] == ["scale", "statefulset"]:
                replicas = self.replica_count(action)
                self.source_scale_observations.append(replicas)
                self.source_scale_pause_states.append((replicas, self.source_paused))
                self.source_replicas = replicas
                if replicas == 1:
                    self.source_pod_deleted = True
                    return ""
                if replicas == 2:
                    if not self.source_pvc_deleted:
                        return subprocess.CalledProcessError(
                            1, args, stderr="the old target PVC was not deleted"
                        )
                    self.source_pvc_deleted = False
                    self.source_pod_deleted = False
                    self.source_rebuilt = True
                    self.source_pod_uids[1] = "rebuilt-pod-1-uid"
                    self.source_pvc_uids[1] = (
                        "source-pvc-1-uid"
                        if self.reuse_old_target_pvc
                        else "rebuilt-pvc-1-uid"
                    )
                    if self.change_survivor_pvc:
                        self.source_pvc_uids[0] = "unexpected-survivor-pvc-change"
                    return ""
            if action[:2] == ["delete", "pvc"]:
                name = action[2]
                self.source_pvc_delete_calls.append(name)
                self.source_pvc_delete_pause_states.append(self.source_paused)
                if not self.source_pod_deleted or self.source_pod_absence_probes < 1:
                    return subprocess.CalledProcessError(
                        1, args, stderr="target Pod still exists or absence was not observed"
                    )
                if name != "database-data-drycc-database-1":
                    return subprocess.CalledProcessError(
                        1, args, stderr="refused an unexpected PVC"
                    )
                self.source_pvc_deleted = True
                return ""
            if action[:1] == ["logs"]:
                return self.source_replica_logs
            if action[:1] == ["exec"] and action[-1:] == [
                "SELECT pg_is_in_recovery()"
            ]:
                member = action[1]
                in_recovery = self.source_role_overrides.get(
                    member, member != self.source_primary
                )
                self.source_final_role_checks.append((member, in_recovery))
                return ("t" if in_recovery else "f") + "\n"
        return super().response(args)

    def source_exec_response(self, command):
        joined = " ".join(command)
        if "patronictl" in command and (
            "pause" in command or "resume" in command
        ):
            action = "pause" if "pause" in command else "resume"
            self.source_pause_calls.append(action)
            failure = (
                self.source_pause_failure
                if action == "pause"
                else self.source_resume_failure
            )
            if failure == "command":
                return subprocess.CalledProcessError(
                    1, command, stderr=f"injected Patroni {action} failure"
                )
            self.source_paused = action == "pause"
            if action == "pause" and self.source_final_role_change:
                if self.source_final_role_change == "topology":
                    self.source_primary, self.source_replica = (
                        self.source_replica,
                        self.source_primary,
                    )
                elif self.source_final_role_change == "target":
                    self.source_role_overrides[self.source_replica] = False
                else:
                    self.source_role_overrides[self.source_primary] = True
            if failure == "readback":
                return f"injected member did not recognize {action}\n"
            return (
                f"'{action}' request sent, waiting until it is recognized by all nodes\n"
                f"Success: cluster management is {'paused' if self.source_paused else 'resumed'}\n"
            )
        if "patronictl" in command and "list" in command:
            if self.source_final_topology_failure and self.source_paused:
                self.source_final_topology_failure = False
                return subprocess.CalledProcessError(
                    1, command, stderr="injected final topology read-back failure"
                )
            return json.dumps(self.source_patroni_document())
        if "patronictl" in command and "failover" in command:
            candidate = command[command.index("--candidate") + 1]
            self.source_failover_calls.append(candidate)
            if self.source_candidate_health_calls < 1:
                return subprocess.CalledProcessError(
                    1, command, stderr="candidate health was not checked"
                )
            old_primary = self.source_primary
            self.source_primary = candidate
            self.source_replica = old_primary
            return ""
        if "replay_pause_state" in joined:
            self.source_candidate_health_calls += 1
            if self.source_primary_advance_on_candidate_health is not None:
                self.source_current_lsn = (
                    self.source_primary_advance_on_candidate_health
                )
            return json.dumps(self.candidate_health)
        if "PG_VERSION" in joined and "cat" in joined:
            if not self.pg_version_output:
                return subprocess.CalledProcessError(
                    1, command, stderr="PG_VERSION is missing or empty"
                )
            return self.pg_version_output
        if "VALUES ('pvc-rebuilt')" in joined:
            if "pvc-rebuilt" not in self.source_rows:
                self.source_rows.append("pvc-rebuilt")
            self.source_current_lsn = "0/7000000"
            return "INSERT 0 1\n"
        if "pg_current_wal_lsn" in joined:
            return self.source_current_lsn + "\n"
        if "pg_last_wal_receive_lsn" in joined:
            health = (
                self.rebuilt_replica_health
                if self.source_rebuilt
                else self.replica_health
            )
            return json.dumps(health)
        if "streaming_replicas" in joined:
            health = (
                self.rebuilt_primary_health
                if self.source_rebuilt
                else self.primary_health
            )
            return self.primary_health_response(health, joined)
        return super().source_exec_response(command)


class FinalOrchestrationTests(unittest.TestCase):
    """Fake-only PVC rebuild and complete-run contracts, not real E2E evidence."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.next_pid = 9100

    def scenario(self):
        self.next_pid += 1
        scenario = ReplicaRebuildScenario(self.root, self.next_pid)
        self.addCleanup(scenario.harness.cleanup)
        return scenario

    def assert_no_member_mutation(self, scenario):
        self.assertEqual(scenario.source_scale_observations, [])
        self.assertEqual(scenario.source_pvc_delete_calls, [])

    def test_rebuild_selects_highest_nonleader_and_preserves_survivor(self):
        scenario = self.scenario()

        scenario.harness.rebuild_replica_pvc()

        self.assertEqual(scenario.source_failover_calls, [])
        self.assertEqual(scenario.source_scale_observations, [1, 2])
        self.assertEqual(
            scenario.source_pvc_delete_calls,
            ["database-data-drycc-database-1"],
        )
        self.assertEqual(scenario.source_pvc_uids[0], "source-pvc-0-uid")
        self.assertEqual(scenario.source_pvc_uids[1], "rebuilt-pvc-1-uid")
        self.assertEqual(scenario.source_pod_uids[1], "rebuilt-pod-1-uid")
        self.assertEqual(
            set(scenario.source_rows), {"original", "latest-only", "pvc-rebuilt"}
        )
        self.assertEqual(scenario.harness._primary_pod, "drycc-database-0")
        self.assertEqual(scenario.harness._replica_pod, "drycc-database-1")
        self.assertTrue(scenario.harness._replica_rebuild_complete)

    def test_rebuild_observes_pod_absence_before_exact_pvc_deletion_and_scale_up(self):
        scenario = self.scenario()

        scenario.harness.rebuild_replica_pvc()

        self.assertGreaterEqual(scenario.source_pod_absence_probes, 1)
        commands = [" ".join(call["args"]) for call in scenario.runner.calls]

        def index(fragment, alternative=""):
            return next(
                position for position, command in enumerate(commands)
                if fragment in command or (alternative and alternative in command)
            )

        down = index("scale statefulset drycc-database", "scale statefulset")
        down = next(
            position for position, command in enumerate(commands)
            if "scale statefulset" in command
            and ("--replicas=1" in command or "--replicas 1" in command)
        )
        absent = next(
            position for position, command in enumerate(commands)
            if position > down and "get pod drycc-database-1" in command
        )
        delete = index("delete pvc database-data-drycc-database-1")
        up = next(
            position for position, command in enumerate(commands)
            if "scale statefulset" in command
            and ("--replicas=2" in command or "--replicas 2" in command)
        )
        self.assertLess(down, absent)
        self.assertLess(absent, delete)
        self.assertLess(delete, up)

    def test_rebuild_refuses_a_member_that_becomes_leader_before_scale_down(self):
        scenario = self.scenario()
        scenario.source_topology_sequence = [
            ("drycc-database-0", "drycc-database-1"),
            ("drycc-database-1", "drycc-database-0"),
        ]

        with self.assertRaisesRegex(RuntimeError, "leader|non-leader|topology"):
            scenario.harness.rebuild_replica_pvc()

        self.assert_no_member_mutation(scenario)
        self.assertEqual(scenario.source_failover_calls, [])

    def test_highest_ordinal_leader_requires_candidate_lsn_lag_check_then_failover(self):
        scenario = self.scenario()
        scenario.source_primary = "drycc-database-1"
        scenario.source_replica = "drycc-database-0"
        scenario.harness._primary_pod = "drycc-database-1"
        scenario.harness._replica_pod = "drycc-database-0"

        scenario.harness.rebuild_replica_pvc()

        self.assertEqual(scenario.source_failover_calls, ["drycc-database-0"])
        self.assertGreaterEqual(scenario.source_candidate_health_calls, 1)
        self.assertEqual(scenario.harness._primary_pod, "drycc-database-0")
        self.assertEqual(scenario.harness._replica_pod, "drycc-database-1")
        commands = [" ".join(call["args"]) for call in scenario.runner.calls]
        candidate_check = next(
            position for position, command in enumerate(commands)
            if "pg_get_wal_replay_pause_state" in command
        )
        failover = next(
            position for position, command in enumerate(commands)
            if "patronictl" in command and "failover" in command
        )
        self.assertLess(candidate_check, failover)
        self.assertEqual(
            scenario.source_pvc_delete_calls,
            ["database-data-drycc-database-1"],
        )

    def test_primary_advancement_during_candidate_read_blocks_failover_and_mutation(self):
        scenario = self.scenario()
        scenario.source_primary = "drycc-database-1"
        scenario.source_replica = "drycc-database-0"
        scenario.source_primary_advance_on_candidate_health = "0/5000000"

        with mock.patch.object(kind_e2e, "SOURCE_TIMEOUT", 0, create=True):
            with self.assertRaises(RuntimeError):
                scenario.harness.rebuild_replica_pvc()

        self.assertEqual(scenario.source_failover_calls, [])
        self.assert_no_member_mutation(scenario)
        self.assertEqual(scenario.source_pause_calls, [])
        commands = [" ".join(call["args"]) for call in scenario.runner.calls]
        candidate_check = next(
            position for position, command in enumerate(commands)
            if "pg_get_wal_replay_pause_state" in command
        )
        primary_check = next(
            position for position, command in enumerate(commands)
            if "pg_current_wal_lsn" in command
        )
        self.assertLess(candidate_check, primary_check)

    def test_pause_fences_final_roles_and_exact_pvc_mutation_order(self):
        scenario = self.scenario()

        scenario.harness.rebuild_replica_pvc()

        self.assertEqual(scenario.source_pause_calls, ["pause", "resume"])
        self.assertEqual(scenario.source_scale_pause_states, [(1, True), (2, True)])
        self.assertEqual(scenario.source_pvc_delete_pause_states, [True])
        self.assertFalse(scenario.source_paused)
        commands = [" ".join(call["args"]) for call in scenario.runner.calls]

        def index(fragment, *, after=-1, member=""):
            return next(
                position
                for position, command in enumerate(commands)
                if position > after
                and fragment in command
                and (not member or f"exec {member} " in command)
            )

        pause = index("patronictl -c /data/patroni.yaml pause drycc-database --wait")
        topology = index("patronictl list drycc-database --format json", after=pause)
        target_role = index(
            "SELECT pg_is_in_recovery()", after=topology, member="drycc-database-1"
        )
        survivor_role = index(
            "SELECT pg_is_in_recovery()", after=target_role, member="drycc-database-0"
        )
        down = index("scale statefulset", after=survivor_role)
        self.assertIn("--replicas=1", commands[down])
        absent = index("get pod drycc-database-1", after=down)
        delete = index("delete pvc database-data-drycc-database-1", after=absent)
        up = index("scale statefulset", after=delete)
        self.assertIn("--replicas=2", commands[up])
        resume = index(
            "patronictl -c /data/patroni.yaml resume drycc-database --wait", after=up
        )
        logs = index("logs drycc-database-1", after=resume)
        self.assertLess(pause, topology)
        self.assertLess(topology, target_role)
        self.assertLess(target_role, survivor_role)
        self.assertLess(survivor_role, down)
        self.assertLess(down, absent)
        self.assertLess(absent, delete)
        self.assertLess(delete, up)
        self.assertLess(up, resume)
        self.assertLess(resume, logs)
        for position, action in ((pause, "pause"), (resume, "resume")):
            args = scenario.runner.calls[position]["args"]
            self.assertEqual(
                args[args.index("--") + 1 :],
                [
                    "init-stack",
                    "patronictl",
                    "-c",
                    "/data/patroni.yaml",
                    action,
                    "drycc-database",
                    "--wait",
                ],
            )
            self.assertNotIn("--force", args)

    def test_final_role_change_after_pause_blocks_scale_and_pvc_deletion(self):
        for change in ("topology", "target", "survivor"):
            with self.subTest(change=change):
                scenario = self.scenario()
                scenario.source_final_role_change = change

                with self.assertRaises(RuntimeError):
                    scenario.harness.rebuild_replica_pvc()

                self.assert_no_member_mutation(scenario)
                self.assertEqual(scenario.source_failover_calls, [])
                self.assertEqual(scenario.source_pause_calls, ["pause", "resume"])
                self.assertFalse(scenario.harness._replica_rebuild_complete)

    def test_pause_and_final_topology_readback_failures_block_mutation(self):
        for failure in ("pause-command", "pause-readback", "topology-readback"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                if failure == "pause-command":
                    scenario.source_pause_failure = "command"
                elif failure == "pause-readback":
                    scenario.source_pause_failure = "readback"
                else:
                    scenario.source_final_topology_failure = True

                with self.assertRaises(
                    (RuntimeError, subprocess.CalledProcessError)
                ):
                    scenario.harness.rebuild_replica_pvc()

                self.assert_no_member_mutation(scenario)
                self.assertEqual(scenario.source_pause_calls[0], "pause")
                self.assertIn("resume", scenario.source_pause_calls[1:])
                self.assertFalse(scenario.harness._replica_rebuild_complete)

    def test_resume_failures_are_nonzero_before_walg_acceptance(self):
        for failure in ("command", "readback"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                scenario.source_resume_failure = failure

                with self.assertRaises(
                    (RuntimeError, subprocess.CalledProcessError)
                ):
                    scenario.harness.rebuild_replica_pvc()

                self.assertEqual(scenario.source_scale_observations, [1, 2])
                self.assertEqual(
                    scenario.source_pvc_delete_calls,
                    ["database-data-drycc-database-1"],
                )
                self.assertIn("resume", scenario.source_pause_calls)
                self.assertFalse(scenario.harness._replica_rebuild_complete)
                self.assertNotIn("pvc-rebuilt", scenario.source_rows)
                commands = [" ".join(call["args"]) for call in scenario.runner.calls]
                self.assertFalse(
                    any(command.startswith("kubectl logs drycc-database-1") for command in commands)
                )

    def test_final_role_error_is_preserved_when_failure_safe_resume_also_fails(self):
        scenario = self.scenario()
        scenario.source_final_role_change = "target"
        scenario.source_resume_failure = "command"

        with self.assertRaises(RuntimeError) as raised:
            scenario.harness.rebuild_replica_pvc()

        self.assertRegex(str(raised.exception), "role|recovery|topology")
        self.assertNotIn("injected Patroni resume failure", str(raised.exception))
        self.assert_no_member_mutation(scenario)
        self.assertEqual(scenario.source_pause_calls, ["pause", "resume"])

    def test_unhealthy_paused_or_lagging_failover_candidate_blocks_mutation(self):
        for failure in ("streaming", "paused", "receive-lag", "replay-lag"):
            with self.subTest(failure=failure):
                scenario = self.scenario()
                scenario.source_primary = "drycc-database-1"
                scenario.source_replica = "drycc-database-0"
                if failure == "streaming":
                    scenario.candidate_health["receiver_status"] = "stopped"
                elif failure == "paused":
                    scenario.candidate_health["replay_pause_state"] = "paused"
                elif failure == "receive-lag":
                    scenario.candidate_health.update(
                        receive_lsn="0/1000",
                        replay_lsn="0/1000",
                    )
                else:
                    scenario.candidate_health.update(
                        receive_lsn="0/3000000",
                        replay_lsn="0/1000",
                        replay_lag_bytes=0x2FFF000,
                    )
                with mock.patch.object(kind_e2e, "SOURCE_TIMEOUT", 0, create=True):
                    with self.assertRaises(RuntimeError):
                        scenario.harness.rebuild_replica_pvc()
                self.assertEqual(scenario.source_failover_calls, [])
                self.assert_no_member_mutation(scenario)

    def test_rebuild_requires_exactly_one_claim_owned_by_the_selected_member(self):
        scenario = self.scenario()
        scenario.source_pod_claims = [
            "database-data-drycc-database-1",
            "database-data-drycc-database-0",
        ]

        with self.assertRaisesRegex(RuntimeError, "PVC|claim|volume|owned"):
            scenario.harness.rebuild_replica_pvc()

        self.assert_no_member_mutation(scenario)

    def test_walg_pgversion_streaming_slot_lsn_identity_and_archive_failures_are_fatal(self):
        failures = (
            "wal-g",
            "basebackup-after-walg",
            "pg-version",
            "streaming",
            "slots",
            "unchanged-lsn",
            "old-target-pvc",
            "survivor-pvc",
            "archive",
        )
        for failure in failures:
            with self.subTest(failure=failure):
                scenario = self.scenario()
                if failure == "wal-g":
                    scenario.source_replica_logs = (
                        "ERROR wal_g backup-fetch failed\n"
                        "INFO replica has been created using basebackup\n"
                    )
                elif failure == "basebackup-after-walg":
                    scenario.source_replica_logs = (
                        "INFO replica has been created using wal_g\n"
                        "INFO replica has been created using basebackup\n"
                    )
                elif failure == "pg-version":
                    scenario.pg_version_output = ""
                elif failure == "streaming":
                    scenario.rebuilt_replica_health["receiver_status"] = "stopped"
                elif failure == "slots":
                    scenario.rebuilt_primary_health["active_physical_slots"] = 0
                elif failure == "unchanged-lsn":
                    scenario.rebuilt_replica_health.update(
                        receive_lsn="0/3000000", replay_lsn="0/3000000"
                    )
                elif failure == "old-target-pvc":
                    scenario.reuse_old_target_pvc = True
                elif failure == "survivor-pvc":
                    scenario.change_survivor_pvc = True
                else:
                    scenario.source_archive_sequences = [
                        ["000000010000000000000003"]
                    ]
                with (
                    mock.patch.object(kind_e2e, "SOURCE_TIMEOUT", 0, create=True),
                    mock.patch.object(kind_e2e, "ARCHIVER_TIMEOUT", 0, create=True),
                ):
                    with self.assertRaises(
                        (RuntimeError, subprocess.CalledProcessError)
                    ):
                        scenario.harness.rebuild_replica_pvc()
                self.assertEqual(scenario.source_scale_observations, [1, 2])
                self.assertFalse(scenario.harness._replica_rebuild_complete)

    def test_complete_run_order_and_recorded_evidence_exclude_credentials(self):
        scenario = self.scenario()
        harness = scenario.harness
        generated_passwords = {
            name: kind_e2e.secrets.token_hex(24)
            for name in ("superuserPassword", "replicatorPassword", "password")
        }
        harness._database_credentials = generated_passwords
        harness._register_sensitive(*generated_passwords.values())
        stages = [
            "preflight",
            "build_and_load_image",
            "create_cluster_and_storage",
            "install_source_cluster",
            "seed_and_verify_source",
            "run_source_backup",
            "prepare_restore_timeline",
            "restore_latest",
            "restore_pitr",
            "rebuild_replica_pvc",
        ]
        events = []
        source_backup = harness._source_backup
        target = datetime(2026, 12, 4, 3, 6, 30, 123456, tzinfo=timezone.utc)
        latest_backup = kind_e2e.BackupEvidence(
            "base_000000010000000000000006",
            datetime(2026, 12, 4, 3, 10, tzinfo=timezone.utc),
            {},
        )
        pitr_backup = kind_e2e.BackupEvidence(
            "base_000000010000000000000008",
            datetime(2026, 12, 4, 3, 15, tzinfo=timezone.utc),
            {},
        )

        def record(name, *args):
            events.append((name, args))
            if name == "preflight":
                harness.resolved_versions["kind"] = "v0.29.0"
            elif name == "build_and_load_image":
                harness.resolved_versions["node_image"] = "kindest/node:v1.33.1"
                harness.image_versions.update(
                    postgres="18.6", patroni="4.1.5", **{"wal-g": "3.0.11"}
                )
                return harness.config.image
            elif name == "run_source_backup":
                return source_backup
            elif name == "prepare_restore_timeline":
                return target
            elif name == "restore_latest":
                harness._post_restore_backups[harness.config.latest_namespace] = (
                    latest_backup
                )
            elif name == "restore_pitr":
                harness._post_restore_backups[harness.config.pitr_namespace] = (
                    pitr_backup
                )
            elif name == "rebuild_replica_pvc":
                harness._replica_rebuild_complete = True
            return None

        with ExitStack() as stack:
            for name in stages:
                stack.enter_context(
                    mock.patch.object(
                        harness,
                        name,
                        side_effect=lambda *args, _name=name: record(_name, *args),
                    )
                )
            output = io.StringIO()
            with redirect_stdout(output):
                harness.run()

        self.assertEqual([name for name, _ in events], stages)
        self.assertEqual(events[7][1], (target,))
        self.assertEqual(events[8][1], (target,))
        self.assertEqual(list(harness.scenario_durations), stages)
        self.assertTrue(
            all(duration >= 0 for duration in harness.scenario_durations.values())
        )
        evidence_lines = [
            line for line in output.getvalue().splitlines()
            if line.startswith("kind WAL-G E2E evidence: ")
        ]
        self.assertEqual(len(evidence_lines), 1)
        evidence = json.loads(evidence_lines[0].split(": ", 1)[1])
        self.assertEqual(
            evidence["image_versions"],
            {"postgres": "18.6", "patroni": "4.1.5", "wal-g": "3.0.11"},
        )
        self.assertEqual(
            evidence["backup_names"],
            {
                "source": source_backup.name,
                "latest": latest_backup.name,
                "pitr": pitr_backup.name,
            },
        )
        self.assertEqual(evidence["pitr_target_time"], target.isoformat())
        self.assertEqual(set(evidence["scenario_durations"]), set(stages))
        self.assertNotIn(scenario.config.codename, output.getvalue())
        self.assertNotIn(scenario.config.dev_registry, output.getvalue())
        for password in generated_passwords.values():
            self.assertFalse(password in evidence_lines[0])
            self.assertFalse(password in output.getvalue())


if __name__ == "__main__":
    unittest.main()
