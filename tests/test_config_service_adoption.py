"""Executable checks for safe adoption of Patroni's config Service."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.script_helpers import FakeBin


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = PROJECT_ROOT / "charts/database/scripts/adopt_config_service.py"
CONTEXT = "disposable-config-adoption-test"
NAMESPACE = "drycc"
RELEASE = "drycc-database"

FAKE_KUBECTL = r"""#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

arguments = sys.argv[1:]
state_path = Path(os.environ["KUBECTL_STATE"])
log_path = Path(os.environ["KUBECTL_LOG"])
with log_path.open("a", encoding="utf-8") as log:
    log.write(json.dumps(arguments) + "\n")

if arguments[:5] != [
    "--context",
    os.environ["EXPECTED_CONTEXT"],
    "--namespace",
    os.environ["EXPECTED_NAMESPACE"],
    "get",
] and arguments[:5] != [
    "--context",
    os.environ["EXPECTED_CONTEXT"],
    "--namespace",
    os.environ["EXPECTED_NAMESPACE"],
    "patch",
]:
    print("kubectl was not called with the explicit context and namespace", file=sys.stderr)
    sys.exit(90)

state = json.loads(state_path.read_text(encoding="utf-8"))
operation = arguments[4]
service = state["service"]

if operation == "get":
    state["get_count"] = state.get("get_count", 0) + 1
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if int(os.environ.get("KUBECTL_FAIL_GET", "0")) == state["get_count"]:
        print("injected get failure", file=sys.stderr)
        sys.exit(1)
    if arguments[5:] != ["service", "drycc-database-config", "-o", "json"]:
        print("unexpected get arguments", file=sys.stderr)
        sys.exit(91)
    print(json.dumps(service))
    sys.exit(0)

if operation == "patch":
    if arguments[5:9] != [
        "service",
        "drycc-database-config",
        "--type=json",
        "--patch",
    ] or len(arguments) != 10:
        print("unexpected patch arguments", file=sys.stderr)
        sys.exit(92)
    if os.environ.get("KUBECTL_PATCH_EXIT"):
        print("injected patch conflict", file=sys.stderr)
        sys.exit(int(os.environ["KUBECTL_PATCH_EXIT"]))

    def resolve(document, pointer):
        current = document
        for raw_part in pointer.lstrip("/").split("/"):
            part = raw_part.replace("~1", "/").replace("~0", "~")
            current = current[part]
        return current

    operations = json.loads(arguments[9])
    candidate = json.loads(json.dumps(service))
    try:
        for operation in operations:
            path = operation["path"]
            if operation["op"] == "test":
                if resolve(candidate, path) != operation["value"]:
                    raise ValueError("resourceVersion test failed")
            elif operation["op"] in ("add", "replace"):
                parts = path.lstrip("/").split("/")
                parts = [part.replace("~1", "/").replace("~0", "~") for part in parts]
                parent = candidate
                for part in parts[:-1]:
                    parent = parent[part]
                parent[parts[-1]] = operation["value"]
            else:
                raise ValueError("unsupported patch operation")
    except (KeyError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)

    candidate["metadata"]["resourceVersion"] = str(
        int(candidate["metadata"]["resourceVersion"]) + 1
    )
    state["service"] = candidate
    state["patch_count"] = state.get("patch_count", 0) + 1
    state_path.write_text(json.dumps(state), encoding="utf-8")
    print(json.dumps(candidate))
    sys.exit(0)

print("unexpected kubectl operation", file=sys.stderr)
sys.exit(93)
"""


class ConfigServiceAdoptionTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory(
            prefix="config-service-adoption-test-"
        )
        self.root = Path(self.temporary_directory.name)
        self.backup_dir = self.root / "backups"
        self.state_path = self.root / "kubectl-state.json"
        self.log_path = self.root / "kubectl-log.jsonl"
        self.fake_bin_context = FakeBin()
        self.fake_bin = self.fake_bin_context.__enter__()
        self.fake_bin.add("kubectl", FAKE_KUBECTL)

    def tearDown(self):
        self.fake_bin_context.__exit__(None, None, None)
        self.temporary_directory.cleanup()

    def patroni_service(self):
        return {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": "drycc-database-config",
                "namespace": NAMESPACE,
                "uid": "ce0e2760-5a4b-4f69-9ee0-c649b505872f",
                "resourceVersion": "120",
                "labels": {
                    "app": "drycc-database",
                    "cluster-name": "drycc-database",
                    "operator.example/retained": "true",
                },
                "annotations": {"operator.example/retained": "yes"},
            },
            "spec": {
                "clusterIP": "None",
                "clusterIPs": ["None"],
                "type": "ClusterIP",
                "sessionAffinity": "None",
            },
        }

    def run_adoption(self, service=None, environment=None, backup_dir=None):
        if service is None:
            service = self.patroni_service()
        self.state_path.write_text(
            json.dumps({"service": service, "get_count": 0, "patch_count": 0}),
            encoding="utf-8",
        )
        self.log_path.unlink(missing_ok=True)
        selected_backup_dir = Path(backup_dir) if backup_dir else self.backup_dir
        env = os.environ.copy()
        env.update(
            {
                "KUBECTL_STATE": str(self.state_path),
                "KUBECTL_LOG": str(self.log_path),
                "EXPECTED_CONTEXT": CONTEXT,
                "EXPECTED_NAMESPACE": NAMESPACE,
            }
        )
        env.update(environment or {})
        self.fake_bin.prepend_to_path(env)
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--context",
                CONTEXT,
                "--namespace",
                NAMESPACE,
                "--release",
                RELEASE,
                "--backup-dir",
                str(selected_backup_dir),
            ],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        calls = []
        if self.log_path.exists():
            calls = [
                json.loads(line)
                for line in self.log_path.read_text(encoding="utf-8").splitlines()
            ]
        return result, state, calls

    def backup_documents(self):
        if not self.backup_dir.exists():
            return []
        return [
            json.loads(path.read_text(encoding="utf-8"))
            for path in self.backup_dir.glob("*.json")
        ]

    def test_valid_unowned_service_is_backed_up_and_adopted(self):
        original = self.patroni_service()
        result, state, calls = self.run_adoption(original)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.backup_documents(), [original])
        adopted = state["service"]
        self.assertEqual(state["patch_count"], 1)
        self.assertEqual(state["get_count"], 2)
        self.assertEqual(adopted["metadata"]["uid"], original["metadata"]["uid"])
        self.assertEqual(adopted["spec"], original["spec"])
        self.assertEqual(
            adopted["metadata"]["labels"],
            {
                **original["metadata"]["labels"],
                "app.kubernetes.io/managed-by": "Helm",
            },
        )
        self.assertEqual(
            adopted["metadata"]["annotations"],
            {
                **original["metadata"]["annotations"],
                "meta.helm.sh/release-name": RELEASE,
                "meta.helm.sh/release-namespace": NAMESPACE,
            },
        )
        self.assertEqual([call[4] for call in calls], ["get", "patch", "get"])
        patch = json.loads(calls[1][9])
        self.assertEqual(
            patch[0],
            {
                "op": "test",
                "path": "/metadata/resourceVersion",
                "value": original["metadata"]["resourceVersion"],
            },
        )

    def test_invalid_or_non_patroni_services_are_never_backed_up_or_patched(self):
        cases = {}
        service = self.patroni_service()
        service["spec"]["clusterIP"] = "10.43.0.10"
        service["spec"]["clusterIPs"] = ["10.43.0.10"]
        cases["not headless"] = service
        service = self.patroni_service()
        service["spec"]["selector"] = {"app": "drycc-database"}
        cases["selector"] = service
        service = self.patroni_service()
        service["spec"]["selector"] = {}
        cases["empty selector is still a selector"] = service
        service = self.patroni_service()
        service["metadata"]["labels"]["app"] = "another-application"
        cases["wrong Patroni app label"] = service
        service = self.patroni_service()
        del service["metadata"]["labels"]["cluster-name"]
        cases["missing Patroni cluster label"] = service
        service = self.patroni_service()
        service["metadata"]["name"] = "another-service"
        cases["wrong name"] = service
        service = self.patroni_service()
        service["kind"] = "Endpoints"
        cases["wrong kind"] = service
        service = self.patroni_service()
        service["spec"]["type"] = "ExternalName"
        cases["wrong type"] = service
        service = self.patroni_service()
        service["spec"]["clusterIPs"] = ["None", "10.43.0.10"]
        cases["multiple cluster IPs"] = service

        for label, service in cases.items():
            with self.subTest(label=label):
                self.backup_dir.mkdir(exist_ok=True)
                for backup in self.backup_dir.glob("*.json"):
                    backup.unlink()
                result, state, calls = self.run_adoption(service)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("refusing", result.stderr.lower())
                self.assertEqual(state["patch_count"], 0)
                self.assertEqual([call[4] for call in calls], ["get"])
                self.assertEqual(self.backup_documents(), [])

    def test_foreign_ownership_is_never_overwritten(self):
        cases = (
            ("annotations", "meta.helm.sh/release-name", "another-release"),
            ("annotations", "meta.helm.sh/release-namespace", "another-namespace"),
            ("labels", "app.kubernetes.io/managed-by", "kustomize"),
        )
        for metadata_section, key, value in cases:
            with self.subTest(key=key):
                service = self.patroni_service()
                service["metadata"][metadata_section][key] = value
                result, state, calls = self.run_adoption(service)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ownership", result.stderr.lower())
                self.assertEqual(
                    state["service"]["metadata"][metadata_section][key], value
                )
                self.assertEqual(state["patch_count"], 0)
                self.assertEqual([call[4] for call in calls], ["get"])
                self.assertEqual(self.backup_documents(), [])

    def test_already_adopted_service_is_an_idempotent_noop(self):
        service = self.patroni_service()
        service["metadata"]["labels"]["app.kubernetes.io/managed-by"] = "Helm"
        service["metadata"]["annotations"].update(
            {
                "meta.helm.sh/release-name": RELEASE,
                "meta.helm.sh/release-namespace": NAMESPACE,
            }
        )
        result, state, calls = self.run_adoption(service)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already owned", result.stdout)
        self.assertEqual(state["service"], service)
        self.assertEqual(state["patch_count"], 0)
        self.assertEqual([call[4] for call in calls], ["get"])
        self.assertEqual(self.backup_documents(), [])

    def test_patch_conflict_preserves_backup_and_does_not_mutate_service(self):
        original = self.patroni_service()
        result, state, calls = self.run_adoption(
            original, environment={"KUBECTL_PATCH_EXIT": "1"}
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("patch failed", result.stderr)
        self.assertEqual(self.backup_documents(), [original])
        self.assertEqual(state["service"], original)
        self.assertEqual(state["patch_count"], 0)
        self.assertEqual([call[4] for call in calls], ["get", "patch"])

    def test_backup_failure_prevents_patch(self):
        original = self.patroni_service()
        backup_file = self.root / "not-a-directory"
        backup_file.write_text("occupied", encoding="utf-8")
        result, state, calls = self.run_adoption(
            original, backup_dir=backup_file
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("backup", result.stderr.lower())
        self.assertEqual(state["service"], original)
        self.assertEqual(state["patch_count"], 0)
        self.assertEqual([call[4] for call in calls], ["get"])

    def test_post_patch_read_failure_is_not_reported_as_success(self):
        original = self.patroni_service()
        result, state, calls = self.run_adoption(
            original, environment={"KUBECTL_FAIL_GET": "2"}
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("verify", result.stderr.lower())
        self.assertEqual(state["patch_count"], 1)
        self.assertEqual([call[4] for call in calls], ["get", "patch", "get"])
        self.assertEqual(self.backup_documents(), [original])


if __name__ == "__main__":
    unittest.main()
