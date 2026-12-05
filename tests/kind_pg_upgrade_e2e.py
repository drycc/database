#!/usr/bin/env python3
"""Owned kind end-to-end test for an offline PostgreSQL major upgrade."""

from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import subprocess
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.kind_e2e import (
    COMMAND_TIMEOUT,
    DIAGNOSTIC_TOTAL_LIMIT,
    E2EHarness,
    IMAGE_BUILD_TIMEOUT,
    POLL_INTERVAL,
    RunConfig,
    _NotReady,
    _diagnostic_section,
    _exception_text,
    _sanitize,
)


class MajorUpgradeHarness(E2EHarness):
    """Run the source cluster, upgrade its primary PVC, then verify PG19."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.upgrade_image_tag = f"{self.config.image_tag}-pg19"
        self.upgrade_image = (
            f"{self.config.image_repository}:{self.upgrade_image_tag}"
        )
        self.upgrade_archive_path = self.config.work_directory / "upgrade-image.tar"
        self.upgrade_prefix = (
            f"s3://{self.config.run_id}/{self.config.source_namespace}/"
            "drycc-database/pg19"
        )
        self.upgrade_job_name = ""

    def build_and_load_upgrade_image(self) -> str:
        """Build the target major, verify its real binary, and load the archive."""

        self._require_preflight()
        image = self.upgrade_image
        if (
            not image.startswith(f"{self.config.image_repository}:")
            or "canary" in image
        ):
            raise RuntimeError("A unique immutable target E2E image is required")
        self._run(
            [
                self._tools["make"],
                "podman-build",
                f"VERSION={self.upgrade_image_tag}",
                f"MUTABLE_VERSION={self.upgrade_image_tag}",
                f"CODENAME={self.config.codename}",
                f"DEV_REGISTRY={self.config.dev_registry}",
                f"DRYCC_REGISTRY={self.config.dev_registry}",
                f"IMAGE_PREFIX={self._image_org()}",
                "PG_MAJOR=19",
                "PG_MINOR=0",
                "PRELOAD_STACK_VERSION=18.6",
            ],
            timeout=IMAGE_BUILD_TIMEOUT,
        )
        output = self._run(
            [
                self._tools["podman"],
                "run",
                "--rm",
                "--entrypoint",
                "init-stack",
                image,
                "postgres",
                "--version",
            ],
            timeout=60,
        ).stdout.strip()
        if "19.0" not in output:
            raise RuntimeError(f"Unexpected target PostgreSQL version: {output}")
        self.image_versions["postgres_upgrade"] = "19.0"

        self._save_image_archive(image, self.upgrade_archive_path)
        self._load_image_archive(image, self.upgrade_archive_path)
        return image

    def _switch_to_ordinal_zero(self) -> None:
        leader, _replica = self._patroni_topology_once()
        if leader != "drycc-database-0":
            self._exec(
                leader,
                [
                    "init-stack",
                    "patronictl",
                    "switchover",
                    "drycc-database",
                    "--candidate",
                    "drycc-database-0",
                    "--force",
                ],
            )
        self._poll(
            "Patroni leader on ordinal 0",
            lambda: self._patroni_topology_once()[0] == "drycc-database-0",
            timeout=180,
            interval=POLL_INTERVAL,
        )

    def _scale_to_zero(self) -> None:
        namespace = self.config.source_namespace
        for ordinal, replicas in ((1, 1), (0, 0)):
            self._run(
                [
                    self._tools["kubectl"],
                    "scale",
                    "statefulset",
                    "drycc-database",
                    "--namespace",
                    namespace,
                    f"--replicas={replicas}",
                ],
                timeout=COMMAND_TIMEOUT,
            )
            self._run(
                [
                    self._tools["kubectl"],
                    "wait",
                    "--for=delete",
                    f"pod/drycc-database-{ordinal}",
                    "--namespace",
                    namespace,
                    "--timeout=300s",
                ],
                timeout=360,
            )

    def _major_upgrade_job(self) -> str:
        jobs = self._kubectl_json(
            [
                "get",
                "jobs",
                "--namespace",
                self.config.source_namespace,
                "--selector",
                "job-role=major-upgrade",
            ]
        )
        items = jobs.get("items", [])
        if len(items) != 1:
            raise _NotReady("expected exactly one major-upgrade Job")
        name = items[0].get("metadata", {}).get("name")
        if not isinstance(name, str) or not name:
            raise _NotReady("major-upgrade Job name is missing")
        self.upgrade_job_name = name
        return name

    def _delete_dcs_and_replica_pvc(self) -> None:
        namespace = self.config.source_namespace
        self._run(
            [
                self._tools["kubectl"],
                "delete",
                "endpoints",
                "--namespace",
                namespace,
                "--selector",
                "app=drycc-database,cluster-name=drycc-database",
                "--ignore-not-found",
            ],
            timeout=COMMAND_TIMEOUT,
        )
        self._run(
            [
                self._tools["kubectl"],
                "delete",
                "pvc",
                "database-data-drycc-database-1",
                "--namespace",
                namespace,
                "--ignore-not-found",
            ],
            timeout=COMMAND_TIMEOUT,
        )

    def upgrade_major_version(self) -> None:
        """Upgrade the seeded source cluster to the target major and verify it."""

        if not self._source_seeded or not self._primary_pod:
            raise RuntimeError("A seeded source cluster is required before upgrade")
        self._switch_to_ordinal_zero()
        self._scale_to_zero()
        chart = self._prepare_chart()
        namespace = self.config.source_namespace
        common = [
            self._tools["helm"],
            "upgrade",
            "drycc-database",
            str(chart),
            "--namespace",
            namespace,
            "--reuse-values",
            "--set",
            f"imageTag={self.upgrade_image_tag}",
            "--set",
            "postgres.majorVersion=19",
            "--set",
            f"walG.prefix={self.upgrade_prefix}",
        ]

        self._run(
            [
                *common,
                "--set",
                "upgrade.enabled=true",
                "--set",
                "upgrade.sourceMinor=6",
                "--set",
                "upgrade.primaryPVC=database-data-drycc-database-0",
            ],
            timeout=COMMAND_TIMEOUT,
        )

        stateful_set = self._kubectl_json(
            ["get", "statefulset", "drycc-database", "--namespace", namespace]
        )
        if stateful_set.get("spec", {}).get("replicas") != 0:
            raise RuntimeError("upgrade mode did not scale the StatefulSet to zero")

        job_name = self._poll(
            "major-upgrade Job creation",
            self._major_upgrade_job,
            timeout=60,
            interval=POLL_INTERVAL,
        )
        self._wait_for_job(namespace, job_name, timeout=3600)
        logs = self._run(
            [
                self._tools["kubectl"],
                "logs",
                f"job/{job_name}",
                "--namespace",
                namespace,
                "--container",
                "upgrade",
            ],
            timeout=COMMAND_TIMEOUT,
        ).stdout
        if "major upgrade 18 -> 19 completed" not in logs:
            raise RuntimeError("upgrade Job did not report a completed major upgrade")

        self._delete_dcs_and_replica_pvc()

        self._run(
            [*common, "--set", "upgrade.enabled=false"],
            timeout=COMMAND_TIMEOUT,
        )

        self._source_image = self.upgrade_image
        self._expected_pg_major = 19
        self._source_prefix = self.upgrade_prefix
        self._primary_pod, self._replica_pod = self._poll(
            "upgraded Patroni primary and replica",
            self._patroni_topology_once,
            timeout=900,
            interval=POLL_INTERVAL,
        )
        self._poll(
            "upgraded archive and streaming health",
            self._primary_health_once,
            timeout=600,
            interval=POLL_INTERVAL,
        )

        version = self._sql(self._primary_pod, "SHOW server_version").strip()
        if not version.startswith("19"):
            raise RuntimeError(f"upgraded server version is not 19: {version!r}")
        if self._source_business_rows() != ["original"]:
            raise RuntimeError("business data did not survive the major upgrade")

        before = {backup["backup_name"] for backup in self._backup_list()}
        backup_job = f"{self.config.run_id}-upgrade-backup"
        self._run(
            [
                self._tools["kubectl"],
                "create",
                "job",
                backup_job,
                "--from=cronjob/drycc-database-cronjob-backup",
                "--namespace",
                namespace,
            ],
            timeout=COMMAND_TIMEOUT,
        )
        self._wait_for_job(namespace, backup_job, timeout=900)
        backup_name, _finish = self._select_new_backup(
            before, self._backup_list()
        )

        print(
            "kind PostgreSQL major-upgrade evidence: "
            + _sanitize(
                json.dumps(
                    {
                        "scenario_durations": {
                            name: round(duration, 3)
                            for name, duration in self.scenario_durations.items()
                        },
                        "source_image": self.config.image,
                        "target_image": self.upgrade_image,
                        "server_version": version,
                        "upgrade_job": job_name,
                        "new_backup": backup_name,
                        "resolved_versions": dict(sorted(self.resolved_versions.items())),
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                self.sensitive_values,
            ),
            flush=True,
        )

    def run(self) -> None:
        self._run_scenario("preflight", self.preflight)
        self._run_scenario("build_and_load_image", self.build_and_load_image)
        self._run_scenario(
            "build_and_load_upgrade_image", self.build_and_load_upgrade_image
        )
        self._run_scenario(
            "create_cluster_and_storage", self.create_cluster_and_storage
        )
        self._run_scenario("install_source_cluster", self.install_source_cluster)
        self._run_scenario("seed_and_verify_source", self.seed_and_verify_source)
        self._run_scenario("upgrade_major_version", self.upgrade_major_version)


def main() -> int:
    harness = None
    sensitive_values = tuple()
    failure_message = None
    diagnostic_details = ""
    exit_code = 0
    try:
        config = RunConfig.from_env(os.environ, Path.cwd(), os.getpid())
        harness = MajorUpgradeHarness(config)
        sensitive_values = harness.sensitive_values
        harness.run()
    except KeyboardInterrupt:
        failure_message = (
            "KeyboardInterrupt: interrupted; collecting bounded diagnostics "
            "and cleaning only owned resources"
        )
        exit_code = 130
        if harness is not None:
            diagnostic_details = harness.diagnostics()
    except Exception as error:
        failure_message = _exception_text(error, sensitive_values)
        exit_code = 1
        if harness is not None:
            diagnostic_details = harness.diagnostics()
    finally:
        cleanup_output = io.StringIO()
        if harness is not None:
            with redirect_stderr(cleanup_output):
                harness.cleanup()
        cleanup_details = cleanup_output.getvalue()
        if cleanup_details:
            exit_code = 1
        if failure_message is not None:
            if cleanup_details:
                failure_message += "\n" + cleanup_details
            if diagnostic_details:
                failure_message += "\n" + diagnostic_details
            sys.stderr.write(
                _diagnostic_section(
                    f"kind PostgreSQL major-upgrade E2E failed: {failure_message}\n",
                    sensitive_values,
                    DIAGNOSTIC_TOTAL_LIMIT,
                )
            )
        elif cleanup_details:
            sys.stderr.write(
                _diagnostic_section(
                    cleanup_details, sensitive_values, DIAGNOSTIC_TOTAL_LIMIT
                )
            )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())