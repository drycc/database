#!/usr/bin/env python3
"""Safe lifecycle and recovery scenarios for the kind-based WAL-G E2E test."""

from contextlib import redirect_stderr
from dataclasses import dataclass
from datetime import datetime
import io
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Callable, Mapping, Sequence
import urllib.request


KIND_LATEST_DOWNLOAD = (
    "https://github.com/kubernetes-sigs/kind/releases/latest/download/"
    "kind-{platform}"
)
# MinIO's former public repositories no longer allow anonymous manifest reads.
# RustFS provides the required S3 core API; both images were checked by digest.
S3_SERVER_IMAGE = (
    "docker.io/rustfs/rustfs:1.0.7@sha256:"
    "69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
)
S3_CLIENT_IMAGE = (
    "docker.io/amazon/aws-cli:2.43.2@sha256:"
    "a78e90514d530c381797ce712a684c3213a0ef12b984837891041aa35766fd49"
)
IMAGE_BUILD_TIMEOUT = 3600
IMAGE_SAVE_TIMEOUT = 600
KIND_CREATE_TIMEOUT = 600
SOURCE_TIMEOUT = 600
BACKUP_TIMEOUT = 900
ARCHIVER_TIMEOUT = 180
POLL_INTERVAL = 2
S3_READINESS_RETRY_SECONDS = 2
S3_READINESS_TIMEOUT_SECONDS = 120
COMMAND_TIMEOUT = 30
CLEANUP_TIMEOUT = 120
MAX_FAILOVER_LAG_BYTES = 1048576
DIAGNOSTIC_COMMAND_LIMIT = 4000
DIAGNOSTIC_TOTAL_LIMIT = 24000
SENSITIVE_LINE = re.compile(
    r"password|passwd|secret|token|credential|access[_-]?key|private[_-]?key",
    re.IGNORECASE,
)


class PreflightError(RuntimeError):
    """A prerequisite or ownership check failed before scenario execution."""


class _NotReady(RuntimeError):
    """A bounded poll can retry this condition without hiding hard failures."""


@dataclass(frozen=True)
class BackupEvidence:
    """The exact source backup and semantic WAL evidence needed by PITR."""

    name: str
    finish_time: datetime
    wal_json: dict


class CommandRunner:
    """Run one external command without a shell or implicit output handling."""

    def __init__(self, cwd: Path | None = None):
        self.cwd = cwd

    def run(
        self,
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout: int,
        stdin_path: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        stdin = None
        try:
            if stdin_path is not None:
                stdin = stdin_path.open("rb")
            return subprocess.run(
                list(args),
                cwd=self.cwd,
                env=dict(os.environ if env is None else env),
                timeout=timeout,
                check=True,
                capture_output=True,
                text=True,
                stdin=stdin,
            )
        finally:
            if stdin is not None:
                stdin.close()


@dataclass(frozen=True)
class RunConfig:
    """Immutable names and coordinates owned by one commit/PID execution."""

    codename: str
    dev_registry: str
    cwd: Path
    commit: str
    pid: int
    run_id: str
    cluster_name: str
    image_tag: str
    image_repository: str
    image: str
    source_namespace: str
    latest_namespace: str
    pitr_namespace: str
    storage_namespace: str
    work_directory: Path
    bin_directory: Path
    archive_path: Path

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str], cwd: os.PathLike[str] | str, pid: int
    ) -> "RunConfig":
        missing = [
            name
            for name in ("CODENAME", "DEV_REGISTRY")
            if not environ.get(name, "").strip()
        ]
        if missing:
            raise ValueError(
                "Missing required environment variables: " + ", ".join(missing)
            )
        if not isinstance(pid, int) or pid <= 0:
            raise ValueError("pid must be a positive integer")

        source_directory = Path(cwd).resolve()
        commit = (
            environ.get("CI_COMMIT_SHA", "").strip()
            or environ.get("CI_COMMIT", "").strip()
        )
        if not commit:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=source_directory,
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
            commit = result.stdout.strip()
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit):
            raise ValueError("CI_COMMIT_SHA must be a hexadecimal Git commit")
        commit = commit.lower()[:12]

        run_id = f"walg-e2e-{commit}-{pid}"
        image_tag = f"e2e-{commit}-{pid}"
        registry = environ["DEV_REGISTRY"].strip().rstrip("/")
        image_prefix = environ.get("IMAGE_PREFIX", "drycc").strip().strip("/")
        if not image_prefix:
            raise ValueError("IMAGE_PREFIX must not be empty")
        repository = f"{registry}/{image_prefix}/database"
        temporary_root = Path(
            environ.get("TMPDIR") or tempfile.gettempdir()
        ).resolve()
        work_directory = temporary_root / f"{run_id}-work"
        return cls(
            codename=environ["CODENAME"].strip(),
            dev_registry=registry,
            cwd=source_directory,
            commit=commit,
            pid=pid,
            run_id=run_id,
            cluster_name=run_id,
            image_tag=image_tag,
            image_repository=repository,
            image=f"{repository}:{image_tag}",
            source_namespace=f"{run_id}-source",
            latest_namespace=f"{run_id}-latest",
            pitr_namespace=f"{run_id}-pitr",
            storage_namespace=f"{run_id}-storage",
            work_directory=work_directory,
            bin_directory=work_directory / "bin",
            archive_path=work_directory / f"{run_id}-image.tar",
        )


def _download(url: str, destination: Path) -> None:
    """Download one file without invoking a host package manager or installer."""

    with urllib.request.urlopen(url, timeout=60) as response:
        with destination.open("wb") as output:
            shutil.copyfileobj(response, output)


def _sensitive_environment_values(environ: Mapping[str, str]) -> tuple[str, ...]:
    values = []
    for name, value in environ.items():
        if value and (
            name in ("CODENAME", "DEV_REGISTRY")
            or re.search(
                r"PASSWORD|PASSWD|SECRET|TOKEN|CREDENTIAL|ACCESS.?KEY",
                name,
                re.IGNORECASE,
            )
        ):
            values.append(value)
    return tuple(sorted(set(values), key=len, reverse=True))


def _output_text(output: object) -> str:
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return str(output)


def _sanitize(text: object, sensitive_values: Sequence[str] = ()) -> str:
    sanitized = _output_text(text)
    for value in sensitive_values:
        if not value:
            continue
        encoded = value.encode("utf-8")
        forms = {
            value,
            repr(encoded)[2:-1],
            value.encode("unicode_escape").decode("ascii"),
        }
        for form in sorted(forms, key=len, reverse=True):
            if form:
                sanitized = sanitized.replace(form, "[REDACTED]")
    return "\n".join(
        "[REDACTED SENSITIVE DIAGNOSTIC]" if SENSITIVE_LINE.search(line) else line
        for line in sanitized.splitlines()
    )


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    marker = "\n...[truncated]..."
    if limit <= len(marker):
        return marker[:limit]
    return text[: limit - len(marker)] + marker


def _diagnostic_section(
    text: object,
    sensitive_values: Sequence[str] = (),
    limit: int = DIAGNOSTIC_COMMAND_LIMIT,
) -> str:
    return _truncate(_sanitize(text, sensitive_values), limit)


def _exception_text(
    error: BaseException, sensitive_values: Sequence[str] = ()
) -> str:
    parts = [_diagnostic_section(f"{type(error).__name__}: {error}", sensitive_values)]
    if isinstance(error, subprocess.CalledProcessError):
        if error.stdout:
            parts.append(
                _diagnostic_section(
                    f"stdout:\n{_output_text(error.stdout)}", sensitive_values
                )
            )
        if error.stderr:
            parts.append(
                _diagnostic_section(
                    f"stderr:\n{_output_text(error.stderr)}", sensitive_values
                )
            )
    elif isinstance(error, subprocess.TimeoutExpired):
        if error.stdout:
            parts.append(
                _diagnostic_section(
                    f"stdout:\n{_output_text(error.stdout)}", sensitive_values
                )
            )
        if error.stderr:
            parts.append(
                _diagnostic_section(
                    f"stderr:\n{_output_text(error.stderr)}", sensitive_values
                )
            )
    return "\n".join(parts)


class E2EHarness:
    """Own this run's prerequisites, diagnostics and disposable resources."""

    def __init__(
        self,
        config: RunConfig,
        *,
        runner: CommandRunner | None = None,
        environ: Mapping[str, str] | None = None,
        downloader: Callable[[str, Path], None] | None = None,
    ):
        self.config = config
        self.runner = runner or CommandRunner(cwd=config.cwd)
        self.environ = dict(os.environ if environ is None else environ)
        self.downloader = downloader or _download
        self.sensitive_values = _sensitive_environment_values(self.environ)
        self._command_env = dict(self.environ)
        self._command_env["KIND_EXPERIMENTAL_PROVIDER"] = "podman"
        self._tools: dict[str, str] = {}
        self._owns_work_directory = False
        self._cluster_created = False
        self._preflight_complete = False
        self._storage_ready = False
        self._source_installed = False
        self._source_seeded = False
        self._source_image: str | None = None
        self._expected_pg_major = 18
        self._source_prefix: str | None = None
        self._prepared_chart_path: Path | None = None
        self._primary_pod: str | None = None
        self._replica_pod: str | None = None
        self._source_backup: BackupEvidence | None = None
        self._wal_marker_sequence = 0
        self._source_restore_guard: dict[str, object] | None = None
        self._source_schedule_original: bool | None = None
        self._source_retained_backups: frozenset[str] | None = None
        self._restore_timeline_target: datetime | None = None
        self._restore_requests: dict[str, dict[str, object]] = {}
        self._restore_pods: dict[str, tuple[str, str]] = {}
        self._restore_verified: set[str] = set()
        self._restore_completed: set[str] = set()
        self._post_restore_backups: dict[str, BackupEvidence] = {}
        self._storage_credentials: dict[str, str] = {}
        self._database_credentials: dict[str, str] = {}
        self.pod_cidr = ""
        self.resolved_versions: dict[str, str] = {}
        self.image_versions: dict[str, str] = {}
        self.scenario_durations: dict[str, float] = {}
        self.replica_rebuild_evidence: dict[str, object] = {}
        self._replica_rebuild_complete = False

    def _run(
        self,
        args: list[str],
        *,
        timeout: int = COMMAND_TIMEOUT,
        stdin_path: Path | None = None,
    ):
        return self.runner.run(
            args,
            env=self._command_env,
            timeout=timeout,
            stdin_path=stdin_path,
        )

    def _create_owned_work_directory(self) -> None:
        try:
            self.config.work_directory.mkdir(mode=0o700)
        except FileExistsError as error:
            raise PreflightError(
                f"Owned work directory already exists; refusing to reuse it: "
                f"{self.config.work_directory}"
            ) from error
        self._owns_work_directory = True
        self.config.bin_directory.mkdir(mode=0o700)
        self._command_env["PATH"] = (
            str(self.config.bin_directory)
            + os.pathsep
            + self.environ.get("PATH", "")
        )

    def _bootstrap_kind(self) -> str:
        system = platform.system().lower()
        machine = platform.machine().lower()
        architecture = {
            "x86_64": "amd64",
            "amd64": "amd64",
            "aarch64": "arm64",
            "arm64": "arm64",
        }.get(machine, machine)
        release_platform = f"{system}-{architecture}"

        destination = self.config.bin_directory / "kind"
        url = KIND_LATEST_DOWNLOAD.format(platform=release_platform)
        try:
            self.downloader(url, destination)
            destination.chmod(0o700)
        except OSError as error:
            raise PreflightError(
                f"Unable to download kind from {url}: {error}"
            ) from error
        return str(destination)

    @staticmethod
    def _parse_kind_version(output: str) -> str:
        match = re.match(
            r"^kind (?:version )?(v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)(?:\s|$)",
            output.strip(),
        )
        if match is None:
            raise PreflightError(
                f"kind reported a malformed version: {output.strip()!r}"
            )
        return match.group(1)

    def preflight(self) -> None:
        """Validate every prerequisite before cluster creation or image build."""

        missing = [
            tool
            for tool in ("kubectl", "helm", "podman", "make")
            if shutil.which(tool, path=self.environ.get("PATH", "")) is None
        ]
        if missing:
            raise PreflightError(
                "Missing required host tools: " + ", ".join(missing)
            )

        self._tools = {
            tool: shutil.which(tool, path=self.environ.get("PATH", "")) or ""
            for tool in ("kubectl", "helm", "podman", "make")
        }
        host_kind = shutil.which("kind", path=self.environ.get("PATH", ""))
        self._create_owned_work_directory()
        self._tools["kind"] = host_kind or self._bootstrap_kind()

        self._run([self._tools["kubectl"], "version", "--client=true", "--output=yaml"])
        self._run([self._tools["helm"], "version", "--short"])
        self._run([self._tools["podman"], "version", "--format", "{{.Client.Version}}"])
        self._run([self._tools["make"], "--version"])
        kind_version = self._run([self._tools["kind"], "version"]).stdout.strip()
        self.resolved_versions["kind"] = self._parse_kind_version(kind_version)

        rootless = self._run(
            [
                self._tools["podman"],
                "info",
                "--format",
                "{{.Host.Security.Rootless}}",
            ]
        ).stdout.strip()
        cgroup = self._run(
            [self._tools["podman"], "info", "--format", "{{.Host.CgroupsVersion}}"]
        ).stdout.strip()
        if cgroup.lower() != "v2":
            raise PreflightError(
                f"Podman cgroup v2 is required for kind; detected {cgroup!r} "
                f"(rootless={rootless or 'unknown'})"
            )

        clusters = self._run([self._tools["kind"], "get", "clusters"]).stdout
        if self.config.cluster_name in clusters.splitlines():
            raise PreflightError(
                f"Owned kind cluster name already exists: {self.config.cluster_name}; "
                "refusing to adopt or delete a pre-existing cluster"
            )
        self._preflight_complete = True

    def _require_preflight(self) -> None:
        if not self._preflight_complete:
            raise RuntimeError("E2E preflight must complete before scenario mutation")

    def _register_sensitive(self, *values: str) -> None:
        self.sensitive_values = tuple(
            sorted(
                set(self.sensitive_values).union(value for value in values if value),
                key=len,
                reverse=True,
            )
        )

    def _write_private_json(self, path: Path, document: object) -> None:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(document, output, indent=2, sort_keys=True)
            output.write("\n")
        path.chmod(0o600)

    def _kubectl_json(self, args: list[str], *, timeout: int = COMMAND_TIMEOUT):
        result = self._run(
            [self._tools["kubectl"], *args, "--output", "json"], timeout=timeout
        )
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError("kubectl returned malformed JSON") from error

    def _poll(
        self,
        description: str,
        probe: Callable[[], object],
        *,
        timeout: int,
        interval: int = POLL_INTERVAL,
    ):
        deadline = time.monotonic() + timeout
        last_error = "condition was not met"
        while True:
            try:
                result = probe()
                if result:
                    return result
            except _NotReady as error:
                last_error = str(error)
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Timed out waiting for {description}: {last_error}")
            time.sleep(interval)

    def _create_kind_cluster(self) -> None:
        self._require_preflight()
        if self._cluster_created:
            return
        # The name was reserved by preflight. Mark it before create so a partial
        # creation failure still cleans only this run's exact, unique name.
        self._cluster_created = True
        self._run(
            [
                self._tools["kind"],
                "create",
                "cluster",
                "--name",
                self.config.cluster_name,
                "--wait",
                "5m",
            ],
            timeout=KIND_CREATE_TIMEOUT,
        )
        node = f"{self.config.cluster_name}-control-plane"
        node_image = self._run(
            [
                self._tools["podman"],
                "inspect",
                "--format",
                "{{.Config.Image}}",
                node,
            ]
        ).stdout.strip()
        if not node_image:
            raise RuntimeError(
                "Unable to record the node image selected for the owned "
                f"control-plane container {node}"
            )
        self.resolved_versions["node_image"] = node_image

    def _validated_e2e_image(self, image: str) -> str:
        expected_tag = f"e2e-{self.config.commit}-{self.config.pid}"
        expected = f"{self.config.image_repository}:{expected_tag}"
        if (
            self.config.image_tag != expected_tag
            or self.config.image != expected
            or image != expected
            or "canary" in image
        ):
            raise RuntimeError(
                "A unique immutable E2E image is required; canary/stale images are forbidden"
            )
        return image

    def _image_org(self) -> str:
        prefix = f"{self.config.dev_registry}/"
        repository = self.config.image_repository
        if not repository.startswith(prefix) or not repository.endswith("/database"):
            raise RuntimeError("Unexpected E2E image repository coordinates")
        return repository[len(prefix) : -len("/database")]

    @staticmethod
    def _is_kind_ctr_unpack_failure(error: subprocess.CalledProcessError) -> bool:
        return any(
            "no unpack platforms defined" in _output_text(output)
            for output in (error.stdout, error.stderr)
            if output
        )

    def _import_image_with_ctr(self, archive_path: Path) -> None:
        node = f"{self.config.cluster_name}-control-plane"
        try:
            self._run(
                [
                    self._tools["podman"],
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
                timeout=IMAGE_SAVE_TIMEOUT,
                stdin_path=archive_path,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            detail = _diagnostic_section(
                _exception_text(error, self.sensitive_values), self.sensitive_values
            )
            raise RuntimeError(f"ctr image import fallback failed:\n{detail}") from error

    @staticmethod
    def _normalized_config_image_id(value: object, source: str) -> str:
        if not isinstance(value, str):
            raise RuntimeError(f"{source} config image ID is missing or malformed")
        normalized = value.removeprefix("sha256:")
        if re.fullmatch(r"[0-9a-f]{64}", normalized) is None:
            raise RuntimeError(f"{source} config image ID is missing or malformed")
        return normalized

    def _host_image_config_id(self, image: str) -> str:
        result = self._run(
            [
                self._tools["podman"],
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                image,
            ]
        )
        return self._normalized_config_image_id(result.stdout.strip(), "Host")

    def _verify_loaded_dependency_image(self, image: str, host_config_id: str) -> None:
        expected_id = self._normalized_config_image_id(host_config_id, "Host")
        node = f"{self.config.cluster_name}-control-plane"
        result = self._run(
            [
                self._tools["podman"],
                "exec",
                node,
                "crictl",
                "inspecti",
                "--output",
                "json",
                image,
            ]
        )
        try:
            document = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError("crictl inspecti returned malformed JSON") from error
        status = document.get("status", {}) if isinstance(document, dict) else {}
        if not isinstance(status, dict):
            raise RuntimeError("crictl inspecti returned an invalid image status")
        repo_tags = status.get("repoTags", [])
        if not isinstance(repo_tags, list) or image not in repo_tags:
            evidence = _diagnostic_section(result.stdout, self.sensitive_values)
            raise RuntimeError(
                "Expected exact dependency image tag is not visible in the owned "
                f"kind node's crictl inspecti output:\n{evidence}"
            )
        cri_id = self._normalized_config_image_id(status.get("id"), "CRI")
        if cri_id != expected_id:
            evidence = _diagnostic_section(result.stdout, self.sensitive_values)
            raise RuntimeError(
                "Imported dependency config image ID does not match the host image "
                f"pulled by its pinned digest:\n{evidence}"
            )

    def _verify_loaded_image(
        self, image: str, *, host_config_id: str | None = None
    ) -> None:
        if host_config_id is not None:
            self._verify_loaded_dependency_image(image, host_config_id)
            return
        node = f"{self.config.cluster_name}-control-plane"
        result = self._run(
            [self._tools["podman"], "exec", node, "crictl", "images"]
        )
        for line in result.stdout.splitlines():
            columns = line.split()
            if len(columns) >= 2 and f"{columns[0]}:{columns[1]}" == image:
                return
        evidence = _diagnostic_section(result.stdout, self.sensitive_values)
        raise RuntimeError(
            "Expected exact E2E image is not visible in the owned kind node's "
            f"crictl images output:\n{evidence}"
        )

    def _save_image_archive(self, image: str, archive_path: Path) -> None:
        self._run(
            [
                self._tools["podman"],
                "save",
                "--format",
                "docker-archive",
                "--output",
                str(archive_path),
                image,
            ],
            timeout=IMAGE_SAVE_TIMEOUT,
        )
        if not archive_path.is_file() or archive_path.stat().st_size == 0:
            raise RuntimeError("Podman did not produce a nonempty Docker image archive")

    def _load_image_archive(
        self,
        image: str,
        archive_path: Path,
        *,
        host_config_id: str | None = None,
    ) -> None:
        # kind load needs its destination cluster. Only this owned cluster is used.
        self._create_kind_cluster()
        try:
            self._run(
                [
                    self._tools["kind"],
                    "load",
                    "image-archive",
                    str(archive_path),
                    "--name",
                    self.config.cluster_name,
                ],
                timeout=IMAGE_SAVE_TIMEOUT,
            )
        except subprocess.CalledProcessError as error:
            if not self._is_kind_ctr_unpack_failure(error):
                raise
            self._import_image_with_ctr(archive_path)
        self._verify_loaded_image(image, host_config_id=host_config_id)

    def _preload_s3_dependency_images(self) -> None:
        for name, image in (
            ("s3-server", S3_SERVER_IMAGE),
            ("s3-client", S3_CLIENT_IMAGE),
        ):
            archive_path = self.config.work_directory / (
                f"{self.config.run_id}-{name}-image.tar"
            )
            tagged = image.split("@", 1)[0]
            self._run(
                [self._tools["podman"], "pull", image],
                timeout=IMAGE_SAVE_TIMEOUT,
            )
            host_config_id = self._host_image_config_id(image)
            self._run([self._tools["podman"], "tag", image, tagged])
            self._save_image_archive(tagged, archive_path)
            self._load_image_archive(
                tagged, archive_path, host_config_id=host_config_id
            )

    def build_and_load_image(self) -> str:
        """Build this source, verify real binary versions, and load its archive."""

        self._require_preflight()
        image = self._validated_e2e_image(self.config.image)
        self._run(
            [
                self._tools["make"],
                "podman-build",
                f"VERSION={self.config.image_tag}",
                # Do not create or test the mutable canary tag from Make's default.
                f"MUTABLE_VERSION={self.config.image_tag}",
                f"CODENAME={self.config.codename}",
                f"DEV_REGISTRY={self.config.dev_registry}",
                # Command-line precedence prevents an inherited registry from
                # diverging the build from the probes, archive and Helm values.
                f"DRYCC_REGISTRY={self.config.dev_registry}",
                f"IMAGE_PREFIX={self._image_org()}",
            ],
            timeout=IMAGE_BUILD_TIMEOUT,
        )
        version_patterns = {
            "postgres": ("18.6", r"^postgres \(PostgreSQL\) 18\.6(?:\s|$)"),
            "patroni": ("4.1.5", r"^patroni(?:\s+version)?\s+4\.1\.5\s*$"),
            "wal-g": ("3.0.11", r"^wal-g version v?3\.0\.11(?:\s|$)"),
        }
        for tool, (expected, pattern) in version_patterns.items():
            output = self._run(
                [
                    self._tools["podman"],
                    "run",
                    "--rm",
                    "--entrypoint",
                    "init-stack",
                    image,
                    tool,
                    "--version",
                ],
                timeout=60,
            ).stdout.strip()
            if re.search(pattern, output) is None:
                raise RuntimeError(
                    f"Unexpected or malformed {tool} version; expected exactly {expected}"
                )
            self.image_versions[tool] = expected

        self._save_image_archive(image, self.config.archive_path)
        self._load_image_archive(image, self.config.archive_path)
        self._source_image = image
        return image

    def _storage_endpoint(self) -> str:
        return f"http://walg-e2e-s3.{self.config.storage_namespace}.svc:9000"

    def _wait_for_job(self, namespace: str, name: str, *, timeout: int) -> dict:
        def probe():
            job = self._kubectl_json(
                ["get", "job", name, "--namespace", namespace]
            )
            status = job.get("status", {})
            if status.get("failed", 0):
                raise RuntimeError(f"Job {name} failed in {namespace}")
            complete = any(
                condition.get("type") == "Complete"
                and condition.get("status") == "True"
                for condition in status.get("conditions", [])
            )
            if status.get("succeeded", 0) >= 1 and complete:
                return job
            raise _NotReady("Job has not completed successfully")

        return self._poll(f"Job {name}", probe, timeout=timeout)

    def _run_s3_client(self, phase: str, arguments: list[str]) -> str:
        name = f"{self.config.run_id}-s3-{phase}"
        path = self.config.work_directory / f"{name}.json"
        secret_name = "walg-e2e-s3-credentials"
        secret_environment = [
            {
                "name": variable,
                "valueFrom": {
                    "secretKeyRef": {"name": secret_name, "key": key}
                },
            }
            for variable, key in (
                ("AWS_ACCESS_KEY_ID", "accesskey"),
                ("AWS_SECRET_ACCESS_KEY", "secretkey"),
            )
        ]
        secret_environment.extend(
            [
                {"name": "AWS_DEFAULT_REGION", "value": "us-east-1"},
                {"name": "AWS_EC2_METADATA_DISABLED", "value": "true"},
            ]
        )
        container = {
            "name": "s3-client",
            "image": S3_CLIENT_IMAGE.split("@", 1)[0],
            "imagePullPolicy": "IfNotPresent",
        }
        if phase == "readiness":
            attempts = S3_READINESS_TIMEOUT_SECONDS // S3_READINESS_RETRY_SECONDS
            script = "\n".join(
                [
                    "set -eu",
                    "attempt=0",
                    f'while [ "$attempt" -lt {attempts} ]; do',
                    '  if aws --endpoint-url "$S3_ENDPOINT" s3api list-buckets '
                    ">/dev/null 2>&1; then",
                    "    exit 0",
                    "  fi",
                    "  attempt=$((attempt + 1))",
                    f"  sleep {S3_READINESS_RETRY_SECONDS}",
                    "done",
                    f'echo "S3 endpoint did not become ready within '
                    f'{S3_READINESS_TIMEOUT_SECONDS} seconds" >&2',
                    "exit 1",
                ]
            )
            secret_environment.append(
                {"name": "S3_ENDPOINT", "value": self._storage_endpoint()}
            )
            container["command"] = ["/bin/sh", "-c", script]
        else:
            container["args"] = [
                "--endpoint-url",
                self._storage_endpoint(),
                *arguments,
            ]
        container["env"] = secret_environment
        job = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": name, "namespace": self.config.storage_namespace},
            "spec": {
                "backoffLimit": 0,
                "template": {
                    "spec": {
                        "automountServiceAccountToken": False,
                        "restartPolicy": "Never",
                        "containers": [container],
                    }
                },
            },
        }
        self._write_private_json(path, job)
        self._run(
            [
                self._tools["kubectl"],
                "apply",
                "--filename",
                str(path),
            ],
            timeout=COMMAND_TIMEOUT,
        )
        self._wait_for_job(self.config.storage_namespace, name, timeout=SOURCE_TIMEOUT)
        if phase != "verify-empty":
            return ""
        return self._run(
            [
                self._tools["kubectl"],
                "logs",
                f"job/{name}",
                "--namespace",
                self.config.storage_namespace,
            ]
        ).stdout.strip()

    def _discover_pod_cidr(self) -> str:
        nodes = self._kubectl_json(["get", "nodes"])
        cidrs = {
            item.get("spec", {}).get("podCIDR", "")
            for item in nodes.get("items", [])
        }
        cidrs.discard("")
        if len(cidrs) != 1:
            raise RuntimeError("Expected exactly one discovered kind Pod CIDR")
        cidr = cidrs.pop()
        try:
            return str(ipaddress.ip_network(cidr))
        except ValueError as error:
            raise RuntimeError("Discovered kind Pod CIDR is invalid") from error

    def create_cluster_and_storage(self) -> None:
        """Create only the owned cluster and an empty, explicit S3 test bucket."""

        self._require_preflight()
        self._create_kind_cluster()
        if self._storage_ready:
            return
        self._preload_s3_dependency_images()
        if not self._storage_credentials:
            self._storage_credentials = {
                "accesskey": secrets.token_hex(16),
                "secretkey": secrets.token_hex(32),
            }
            self._register_sensitive(*self._storage_credentials.values())
        namespace = self.config.storage_namespace
        secret_name = "walg-e2e-s3-credentials"
        labels = {"app": "walg-e2e-s3", "run-id": self.config.run_id}
        documents = [
            {
                "apiVersion": "v1",
                "kind": "Namespace",
                "metadata": {"name": namespace},
            },
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": secret_name, "namespace": namespace},
                "stringData": self._storage_credentials,
            },
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {
                    "name": "walg-e2e-s3",
                    "namespace": namespace,
                    "labels": labels,
                },
                "spec": {
                    "replicas": 1,
                    "selector": {"matchLabels": {"app": "walg-e2e-s3"}},
                    "template": {
                        "metadata": {"labels": labels},
                        "spec": {
                            "automountServiceAccountToken": False,
                            "securityContext": {
                                "runAsUser": 10001,
                                "runAsGroup": 10001,
                                "fsGroup": 10001,
                            },
                            "containers": [
                                {
                                    "name": "s3",
                                    "image": S3_SERVER_IMAGE.split("@", 1)[0],
                                    "imagePullPolicy": "IfNotPresent",
                                    "ports": [{"containerPort": 9000}],
                                    "env": [
                                        {
                                            "name": "RUSTFS_ACCESS_KEY",
                                            "valueFrom": {
                                                "secretKeyRef": {
                                                    "name": secret_name,
                                                    "key": "accesskey",
                                                }
                                            },
                                        },
                                        {
                                            "name": "RUSTFS_SECRET_KEY",
                                            "valueFrom": {
                                                "secretKeyRef": {
                                                    "name": secret_name,
                                                    "key": "secretkey",
                                                }
                                            },
                                        },
                                        {"name": "RUSTFS_VOLUMES", "value": "/data"},
                                        {
                                            "name": "RUSTFS_OBS_LOG_DIRECTORY",
                                            "value": "",
                                        },
                                    ],
                                    "readinessProbe": {
                                        "httpGet": {
                                            "path": "/health/ready",
                                            "port": 9000,
                                        },
                                        "periodSeconds": 2,
                                        "timeoutSeconds": 2,
                                        "failureThreshold": 30,
                                    },
                                    "volumeMounts": [
                                        {"name": "data", "mountPath": "/data"}
                                    ],
                                }
                            ],
                            "volumes": [{"name": "data", "emptyDir": {}}],
                        },
                    },
                },
            },
            {
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": "walg-e2e-s3", "namespace": namespace},
                "spec": {
                    "selector": {"app": "walg-e2e-s3"},
                    "ports": [{"port": 9000, "targetPort": 9000}],
                },
            },
        ]
        manifest_path = self.config.work_directory / "storage.json"
        self._write_private_json(
            manifest_path, {"apiVersion": "v1", "kind": "List", "items": documents}
        )
        self._run(
            [self._tools["kubectl"], "apply", "--filename", str(manifest_path)]
        )
        self._run(
            [
                self._tools["kubectl"],
                "wait",
                "--for=condition=Available",
                "deployment/walg-e2e-s3",
                "--namespace",
                namespace,
                "--timeout=120s",
            ],
            timeout=150,
        )
        self._run_s3_client("readiness", ["s3api", "list-buckets"])
        self._run_s3_client(
            "create-bucket",
            ["s3api", "create-bucket", "--bucket", self.config.run_id],
        )
        self._run_s3_client(
            "head-bucket", ["s3api", "head-bucket", "--bucket", self.config.run_id]
        )
        empty_count = self._run_s3_client(
            "verify-empty",
            [
                "s3api",
                "list-objects-v2",
                "--bucket",
                self.config.run_id,
                "--query",
                "length(Contents || `[]`)",
                "--output",
                "text",
            ],
        )
        if empty_count != "0":
            raise RuntimeError("The explicitly created E2E S3 bucket is not empty")
        self.pod_cidr = self._discover_pod_cidr()
        self._storage_ready = True

    def _assert_container_images(self, containers: object, image: str) -> None:
        if not isinstance(containers, list) or not containers:
            raise RuntimeError("Database workload has no containers to inspect")
        for container in containers:
            if container.get("image") != image:
                raise RuntimeError("Database/backup workload does not use the exact E2E image")
            if container.get("imagePullPolicy") != "IfNotPresent":
                raise RuntimeError("E2E database/backup imagePullPolicy must be IfNotPresent")

    def _assert_source_workload_images(self) -> None:
        statefulset = self._kubectl_json(
            [
                "get",
                "statefulset",
                "drycc-database",
                "--namespace",
                self.config.source_namespace,
            ]
        )
        cronjob = self._kubectl_json(
            [
                "get",
                "cronjob",
                "drycc-database-cronjob-backup",
                "--namespace",
                self.config.source_namespace,
            ]
        )
        self._assert_container_images(
            statefulset.get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("containers"),
            self._source_image or "",
        )
        self._assert_container_images(
            cronjob.get("spec", {})
            .get("jobTemplate", {})
            .get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("containers"),
            self._source_image or "",
        )

    def _prepare_chart(self) -> Path:
        """Build dependencies in this run's private copy, never the source tree."""
        if self._prepared_chart_path is not None:
            return self._prepared_chart_path
        source_chart = self.config.cwd / "charts" / "database"
        prepared_chart = self.config.work_directory / "database-chart"
        shutil.copytree(source_chart, prepared_chart)
        self._run(
            [self._tools["helm"], "dependency", "build", str(prepared_chart)],
            timeout=SOURCE_TIMEOUT,
        )
        self._prepared_chart_path = prepared_chart
        return prepared_chart

    def install_source_cluster(self) -> None:
        """Install the real chart with isolated credentials and external S3."""

        self._require_preflight()
        if not self._storage_ready or not self.pod_cidr:
            raise RuntimeError("Owned storage and discovered Pod CIDR are required first")
        image = self._validated_e2e_image(self._source_image or "")
        if not self._database_credentials:
            self._database_credentials = {
                "superuserPassword": secrets.token_hex(24),
                "replicatorPassword": secrets.token_hex(24),
                "password": secrets.token_hex(24),
            }
            self._register_sensitive(*self._database_credentials.values())
        self._source_prefix = (
            f"s3://{self.config.run_id}/{self.config.source_namespace}/"
            "drycc-database/pg18"
        )
        values = {
            "imageRegistry": self.config.dev_registry,
            "imageOrg": self._image_org(),
            "imageTag": self.config.image_tag,
            "imagePullPolicy": "IfNotPresent",
            "replicas": 2,
            "postgres": {
                "majorVersion": 18,
                "minorVersion": 6,
            },
            "persistence": {
                "enabled": True,
                "size": "1Gi",
                "storageClass": "",
            },
            "storage": {"enabled": False},
            "storageBucket": self.config.run_id,
            "storageEndpoint": self._storage_endpoint(),
            "storageAccesskey": self._storage_credentials["accesskey"],
            "storageSecretkey": self._storage_credentials["secretkey"],
            "storagePathStyle": "true",
            "storageRegion": "us-east-1",
            "walG": {
                "enabled": True,
                "prefix": self._source_prefix,
                "retainFullBackups": 30,
                "walPushTimeout": "60s",
                "walFetchTimeout": "60s",
                "replicationCidr": self.pod_cidr,
                "restore": {
                    "enabled": False,
                    "sourcePrefix": "",
                    "backupName": "LATEST",
                    "targetTime": "",
                },
            },
            "cronjob": {
                "enabled": True,
                "scheduleCronJob": "0 3 * * *",
                "startingDeadlineSeconds": 600,
                "activeDeadlineSeconds": 1800,
                "backoffLimit": 0,
            },
            "superuser": "postgres",
            "replicator": "standby",
            "user": "e2e_app",
            **self._database_credentials,
            "initDatabases": "e2e",
            "databaseExtensions": "uuid-ossp",
        }
        values_path = self.config.work_directory / "source-values.json"
        self._write_private_json(values_path, values)
        prepared_chart = self._prepare_chart()
        self._run(
            [
                self._tools["helm"],
                "upgrade",
                "--install",
                "drycc-database",
                str(prepared_chart),
                "--namespace",
                self.config.source_namespace,
                "--create-namespace",
                "--values",
                str(values_path),
                "--wait",
                "--timeout",
                "10m",
            ],
            timeout=SOURCE_TIMEOUT,
        )
        self._assert_source_workload_images()
        self._source_installed = True

    def _exec(self, pod: str, command: list[str]) -> str:
        return self._run(
            [
                self._tools["kubectl"],
                "exec",
                pod,
                "--namespace",
                self.config.source_namespace,
                "--container",
                "drycc-database",
                "--",
                *command,
            ],
            timeout=60,
        ).stdout.strip()

    @staticmethod
    def _sql_command(database: str, sql: str) -> list[str]:
        script = """set -euo pipefail
export PGPASSWORD="$DRYCC_DATABASE_SUPERUSER_PASSWORD"
exec psql -X -w -A -t -q -v ON_ERROR_STOP=1 \
  --host=127.0.0.1 --username="$DRYCC_DATABASE_SUPERUSER" \
  --dbname="$1" --command="$2"
"""
        return ["init-stack", "bash", "-c", script, "psql", database, sql]

    def _sql(self, pod: str, sql: str, *, database: str = "postgres") -> str:
        return self._exec(pod, self._sql_command(database, sql))

    def _script(self, pod: str, script: str) -> str:
        # Scripts contain only environment variable names, never secret values.
        return self._exec(pod, ["init-stack", "bash", "-c", script])

    def _walg(self, arguments: list[str]) -> str:
        if not self._primary_pod:
            raise RuntimeError("A verified source primary is required for WAL-G inspection")
        # wal-verify asks PostgreSQL for its current WAL segment. Use the same
        # remote replicator identity as backup.sh without exposing its password.
        script = """set -euo pipefail
export PGHOST=drycc-database
export PGPORT=5432
export PGUSER="$DRYCC_DATABASE_REPLICATOR"
export PGPASSWORD="$DRYCC_DATABASE_REPLICATOR_PASSWORD"
export PGDATABASE=postgres
exec wal-g "$@"
"""
        return self._exec(
            self._primary_pod,
            ["init-stack", "bash", "-c", script, "wal-g", *arguments],
        )

    def _patroni_topology_once(self) -> tuple[str, str]:
        try:
            pods = self._kubectl_json(
                [
                    "get",
                    "pods",
                    "--namespace",
                    self.config.source_namespace,
                    "--selector",
                    "app=drycc-database,cluster-name=drycc-database",
                ]
            )
        except (subprocess.CalledProcessError, RuntimeError) as error:
            raise _NotReady("database Pods are not queryable") from error
        items = pods.get("items", [])
        if len(items) != 2:
            raise _NotReady("expected exactly two database Pods")
        names = {item.get("metadata", {}).get("name", "") for item in items}
        for item in items:
            status = item.get("status", {})
            if status.get("phase") != "Running" or not all(
                container.get("ready") is True
                for container in status.get("containerStatuses", [])
            ):
                raise _NotReady("database Pods are not all running and ready")
            self._assert_container_images(
                item.get("spec", {}).get("containers"), self._source_image or ""
            )
        try:
            output = self._exec(
                sorted(names)[0],
                [
                    "init-stack",
                    "patronictl",
                    "list",
                    "drycc-database",
                    "--format",
                    "json",
                ],
            )
            members = json.loads(output)
        except (subprocess.CalledProcessError, json.JSONDecodeError) as error:
            raise _NotReady("Patroni topology is not available") from error
        if not isinstance(members, list) or len(members) != 2:
            raise _NotReady("Patroni did not return two members")
        if {member.get("Member") for member in members} != names:
            raise _NotReady("Patroni members do not match the database Pods")
        leaders = [
            member
            for member in members
            if member.get("Role", "").lower() in {"leader", "master", "primary"}
        ]
        replicas = [
            member
            for member in members
            if member.get("Role", "").lower() == "replica"
        ]
        if len(leaders) != 1 or len(replicas) != 1:
            raise _NotReady("expected one Patroni leader and one replica")
        if leaders[0].get("State", "").lower() != "running":
            raise _NotReady("Patroni leader is not running")
        if replicas[0].get("State", "").lower() != "streaming":
            raise _NotReady("Patroni replica is not streaming")
        return leaders[0]["Member"], replicas[0]["Member"]

    @staticmethod
    def _parse_lsn(value: object) -> int:
        if not isinstance(value, str) or not re.fullmatch(r"[0-9A-Fa-f]+/[0-9A-Fa-f]+", value):
            raise RuntimeError("Invalid PostgreSQL LSN")
        high, low = value.split("/")
        result = (int(high, 16) << 32) + int(low, 16)
        if result <= 0:
            raise RuntimeError("PostgreSQL LSN must be nonzero")
        return result

    def _next_archive_wal_marker(self) -> str:
        self._wal_marker_sequence += 1
        return f"{self.config.run_id}-archive-{self._wal_marker_sequence}"

    def _primary_health_once(self) -> dict:
        if not self._primary_pod:
            raise _NotReady("primary is not selected")
        try:
            health = json.loads(
                self._sql(
                    self._primary_pod,
                    "SELECT json_build_object("
                    "'in_recovery', pg_is_in_recovery(), "
                    "'archive_mode', current_setting('archive_mode'), "
                    "'archive_command', current_setting('archive_command'), "
                    "'archive_timeout_seconds', EXTRACT(EPOCH FROM "
                    "current_setting('archive_timeout')::interval), "
                    "'streaming_replicas', (SELECT count(*) FROM pg_stat_replication "
                    "WHERE state = 'streaming'), "
                    "'active_physical_slots', (SELECT count(*) FROM pg_replication_slots "
                    "WHERE slot_type = 'physical' AND active))",
                )
            )
        except (subprocess.CalledProcessError, json.JSONDecodeError) as error:
            raise _NotReady("primary SQL health is not available") from error
        if (
            health.get("in_recovery") is not False
            or health.get("archive_mode") != "on"
            or "/usr/share/scripts/wal-g/archive.sh" not in health.get("archive_command", "")
            or not isinstance(health.get("archive_timeout_seconds"), (int, float))
            or isinstance(health.get("archive_timeout_seconds"), bool)
            or health.get("archive_timeout_seconds") != 300
            or health.get("streaming_replicas") != 1
            or health.get("active_physical_slots") != 1
        ):
            raise _NotReady(
                "primary recovery/archive/streaming/slot assertions are not satisfied"
            )
        return health

    def _replica_caught_up(self, target_lsn: int) -> bool:
        if not self._replica_pod:
            raise _NotReady("replica is not selected")
        try:
            health = json.loads(
                self._sql(
                    self._replica_pod,
                    "SELECT json_build_object("
                    "'in_recovery', pg_is_in_recovery(), "
                    "'receiver_status', (SELECT status FROM pg_stat_wal_receiver), "
                    "'receive_lsn', pg_last_wal_receive_lsn(), "
                    "'replay_lsn', pg_last_wal_replay_lsn())",
                )
            )
            received = self._parse_lsn(health.get("receive_lsn"))
            replayed = self._parse_lsn(health.get("replay_lsn"))
        except (subprocess.CalledProcessError, json.JSONDecodeError, RuntimeError) as error:
            raise _NotReady("replica recovery/LSN health is not available") from error
        if health.get("in_recovery") is not True:
            raise RuntimeError("The selected Patroni replica is not in PostgreSQL recovery")
        if health.get("receiver_status") != "streaming":
            raise _NotReady("replica WAL receiver is not streaming")
        if received < target_lsn or replayed < target_lsn:
            raise _NotReady("replica receive/replay LSN has not caught up")
        return True

    def seed_and_verify_source(self) -> None:
        """Verify real database identity/replication and seed one committed row."""

        self._require_preflight()
        if not self._source_installed:
            raise RuntimeError("The source chart must be installed before verification")
        self._primary_pod, self._replica_pod = self._poll(
            "one Patroni primary and one replica",
            self._patroni_topology_once,
            timeout=SOURCE_TIMEOUT,
        )
        self._poll(
            "source archive, streaming and replication slot health",
            self._primary_health_once,
            timeout=SOURCE_TIMEOUT,
        )
        scram = self._sql(
            self._primary_pod,
            "SELECT rolpassword LIKE 'SCRAM-SHA-256$%' "
            "FROM pg_authid WHERE rolname = 'e2e_app'",
        )
        if scram != "t":
            raise RuntimeError("Application password is not stored using SCRAM-SHA-256")
        replicator_output = self._script(
            self._primary_pod,
            """set -euo pipefail
export PGPASSWORD="$DRYCC_DATABASE_REPLICATOR_PASSWORD"
psql -X -w -A -t -q -v ON_ERROR_STOP=1 \
  --host=drycc-database --username="$DRYCC_DATABASE_REPLICATOR" \
  --dbname=postgres --command="SELECT json_build_object('username', current_user, 'read_all_settings', pg_has_role(current_user, 'pg_read_all_settings', 'MEMBER'), 'archive_mode', current_setting('archive_mode'));"
""",
        )
        failure_message = (
            "Replicator remote SCRAM login or pg_read_all_settings privilege failed"
        )
        try:
            replicator = json.loads(replicator_output)
        except json.JSONDecodeError as error:
            raise RuntimeError(failure_message) from error
        if (
            not isinstance(replicator, dict)
            or replicator.get("username") != "standby"
            or replicator.get("read_all_settings") is not True
            or replicator.get("archive_mode") != "on"
        ):
            raise RuntimeError(failure_message)
        application = self._script(
            self._primary_pod,
            """set -euo pipefail
export PGPASSWORD="$DRYCC_DATABASE_PASSWORD"
psql -X -w -A -t -q -v ON_ERROR_STOP=1 \
  --host=127.0.0.1 --username="$DRYCC_DATABASE_USER" --dbname=e2e <<'SQL'
CREATE TABLE walg_e2e_business (
    id text PRIMARY KEY,
    committed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO walg_e2e_business (id) VALUES ('original');
SELECT json_build_object('app', current_user, 'in_recovery', pg_is_in_recovery(), 'original_count', (SELECT count(*) FROM walg_e2e_business WHERE id = 'original'));
SQL
""",
        )
        failure_message = (
            "Application SCRAM login or original committed business row failed"
        )
        try:
            application_health = json.loads(application)
        except json.JSONDecodeError as error:
            raise RuntimeError(failure_message) from error
        if (
            not isinstance(application_health, dict)
            or application_health.get("app") != "e2e_app"
            or application_health.get("in_recovery") is not False
            or type(application_health.get("original_count")) is not int
            or application_health.get("original_count") != 1
        ):
            raise RuntimeError(failure_message)
        target_lsn = self._parse_lsn(
            self._sql(self._primary_pod, "SELECT pg_current_wal_lsn()")
        )
        self._poll(
            "replica receive/replay LSN catch-up",
            lambda: self._replica_caught_up(target_lsn),
            timeout=SOURCE_TIMEOUT,
        )
        self._source_seeded = True

    def _backup_list(self) -> list[dict]:
        try:
            backups = json.loads(self._walg(["backup-list", "--detail", "--json"]))
        except json.JSONDecodeError as error:
            raise RuntimeError("WAL-G backup-list returned malformed JSON") from error
        if not isinstance(backups, list) or not all(
            isinstance(backup, dict) for backup in backups
        ):
            raise RuntimeError("WAL-G backup-list must return a JSON object array")
        names = [backup.get("backup_name") for backup in backups]
        if any(not isinstance(name, str) or not name for name in names):
            raise RuntimeError("Every WAL-G backup must have a nonempty name")
        if len(set(names)) != len(names):
            raise RuntimeError("WAL-G backup-list returned duplicate backup names")
        return backups

    def _source_cronjob_suspension(self) -> bool:
        cronjob = self._kubectl_json(
            [
                "get",
                "cronjob",
                "drycc-database-cronjob-backup",
                "--namespace",
                self.config.source_namespace,
            ]
        )
        suspended = cronjob.get("spec", {}).get("suspend", False)
        if suspended is None:
            suspended = False
        if type(suspended) is not bool:
            raise RuntimeError("Source backup CronJob suspend state is not boolean")
        return suspended

    def _set_source_cronjob_suspension(self, suspended: bool) -> None:
        patch = json.dumps({"spec": {"suspend": suspended}}, separators=(",", ":"))
        self._run(
            [
                self._tools["kubectl"],
                "patch",
                "cronjob",
                "drycc-database-cronjob-backup",
                "--namespace",
                self.config.source_namespace,
                "--type",
                "merge",
                "--patch",
                patch,
            ],
            timeout=COMMAND_TIMEOUT,
        )
        if self._source_cronjob_suspension() is not suspended:
            raise RuntimeError(
                f"Source backup CronJob was not actually set to suspend={suspended}"
            )

    @staticmethod
    def _completed_source_backup_names(backups: list[dict]) -> frozenset[str]:
        completed = set()
        for backup in backups:
            finish = backup.get("finish_time")
            if finish is None or finish == "":
                continue
            if not isinstance(finish, str) or not finish.strip():
                raise RuntimeError("Source WAL-G backup has malformed finish_time")
            completed.add(backup["backup_name"])
        return frozenset(completed)

    def _restore_source_backup_schedule(self) -> None:
        original = self._source_schedule_original
        if original is None:
            return
        try:
            self._set_source_cronjob_suspension(original)
        except Exception as error:
            raise RuntimeError(
                "Failed to restore the original source backup CronJob suspend state "
                f"suspend={original}"
            ) from error
        self._source_schedule_original = None

    def _suspend_source_backup_schedule(self) -> None:
        if self._source_schedule_original is not None:
            if not self._source_cronjob_suspension():
                raise RuntimeError("Source backup CronJob did not remain suspended")
            return
        original = self._source_cronjob_suspension()
        self._source_schedule_original = original
        try:
            self._set_source_cronjob_suspension(True)
            backups = self._backup_list()
            completed = self._completed_source_backup_names(backups)
            evidence = self._source_backup
            if evidence is None or evidence.name not in completed:
                raise RuntimeError("Retained source backup is absent or incomplete")
        except Exception:
            try:
                self._restore_source_backup_schedule()
            except Exception as restore_error:
                raise RuntimeError(
                    "Source backup suspension failed and its original CronJob state "
                    "could not be restored"
                ) from restore_error
            raise

    def _assert_latest_matches_retained_backup(self) -> None:
        evidence = self._source_backup
        baseline = self._source_retained_backups
        if (
            evidence is None
            or self._source_schedule_original is None
            or baseline is None
        ):
            raise RuntimeError("LATEST requires the retained backup and source suspension")
        if not self._source_cronjob_suspension():
            raise RuntimeError("Source backup CronJob must remain suspended for LATEST")
        self._assert_source_backup_jobs_terminal()
        backups = self._backup_list()
        completed = self._completed_source_backup_names(backups)
        if evidence.name not in completed:
            raise RuntimeError("Retained source backup is absent immediately before LATEST")
        new_completed = completed - baseline
        if new_completed:
            raise RuntimeError(
                "New completed source backup prevents binding LATEST to retained evidence: "
                + ", ".join(sorted(new_completed))
            )

    def _backup_jobs(self) -> list[dict]:
        jobs = self._kubectl_json(
            ["get", "jobs", "--namespace", self.config.source_namespace]
        ).get("items", [])
        return [
            job
            for job in jobs
            if any(
                container.get("name") == "drycc-database-cronjob-backup"
                for container in job.get("spec", {})
                .get("template", {})
                .get("spec", {})
                .get("containers", [])
            )
        ]

    def _assert_no_backup_overlap(self, allowed_name: str | None = None) -> None:
        for job in self._backup_jobs():
            name = job.get("metadata", {}).get("name", "")
            status = job.get("status", {})
            if name != allowed_name and status.get("active", 0):
                raise RuntimeError(f"Overlapping database backup Job is active: {name}")

    def _assert_source_backup_jobs_terminal(self) -> None:
        for job in self._backup_jobs():
            name = job.get("metadata", {}).get("name", "")
            status = job.get("status")
            conditions = status.get("conditions") if isinstance(status, dict) else None
            if not isinstance(conditions, list) or any(
                not isinstance(condition, dict) for condition in conditions
            ):
                raise RuntimeError(f"Source backup Job has malformed status: {name}")
            complete = [
                condition
                for condition in conditions
                if condition.get("type") == "Complete"
            ]
            failed = [
                condition
                for condition in conditions
                if condition.get("type") == "Failed"
            ]
            if (
                status.get("active", 0)
                or any(condition.get("status") != "False" for condition in failed)
                or len(complete) != 1
                or complete[0].get("status") != "True"
            ):
                raise RuntimeError(
                    "Source backup Job is not conclusively terminal-successful; "
                    f"exactly one Complete=True condition is required: {name}"
                )

    def _select_new_backup(
        self, before_names: set[str], backups: list[dict]
    ) -> tuple[str, datetime]:
        new_backups = [
            backup for backup in backups if backup["backup_name"] not in before_names
        ]
        if not new_backups:
            raise RuntimeError("No previously unseen WAL-G backup was created")
        if len(new_backups) != 1:
            raise RuntimeError("Expected exactly one new WAL-G backup; overlap is forbidden")
        backup = new_backups[0]
        name = backup["backup_name"]
        if not name.startswith("base_"):
            raise RuntimeError("New WAL-G backup has an invalid base-backup name")
        pg_version = backup.get("pg_version")
        version_lower = self._expected_pg_major * 10000
        version_upper = version_lower + 10000
        if (
            not isinstance(pg_version, int)
            or isinstance(pg_version, bool)
            or not version_lower <= pg_version < version_upper
        ):
            raise RuntimeError(
                "New WAL-G backup must have numeric PostgreSQL major "
                f"{self._expected_pg_major} pg_version"
            )
        finish = backup.get("finish_time")
        if not isinstance(finish, str) or not finish.strip():
            raise RuntimeError("New WAL-G backup is not completed: finish_time is empty")
        try:
            finish_time = datetime.fromisoformat(
                finish[:-1] + "+00:00" if finish.endswith("Z") else finish
            )
        except ValueError as error:
            raise RuntimeError("New WAL-G backup has malformed finish_time") from error
        if finish_time.tzinfo is None or finish_time.utcoffset() is None:
            raise RuntimeError("New WAL-G backup finish_time must be timezone-aware")
        return name, finish_time

    def _archiver_state(self) -> dict:
        if not self._primary_pod:
            raise RuntimeError("Source primary is unavailable")
        try:
            state = json.loads(
                self._sql(
                    self._primary_pod,
                    "SELECT json_build_object("
                    "'archived_count', archived_count, "
                    "'failed_count', failed_count, "
                    "'last_archived_wal', COALESCE(last_archived_wal, '')) "
                    "FROM pg_stat_archiver",
                )
            )
        except json.JSONDecodeError as error:
            raise RuntimeError("pg_stat_archiver returned malformed evidence") from error
        if (
            not isinstance(state.get("archived_count"), int)
            or not isinstance(state.get("failed_count"), int)
            or not isinstance(state.get("last_archived_wal"), str)
        ):
            raise RuntimeError("pg_stat_archiver evidence has invalid fields")
        return state

    def _assert_archiver_progress(self, before: dict) -> bool:
        after = self._archiver_state()
        if after["failed_count"] != before["failed_count"]:
            raise RuntimeError("PostgreSQL archiver recorded a new failure")
        if (
            after["archived_count"] <= before["archived_count"]
            or not after["last_archived_wal"]
            or after["last_archived_wal"] == before["last_archived_wal"]
        ):
            raise _NotReady("archived_count/last_archived_wal have not advanced")
        return True

    @staticmethod
    def _walfile_order(value: object) -> tuple[int, int]:
        if (
            not isinstance(value, str)
            or re.fullmatch(r"[0-9A-Fa-f]{24}", value) is None
        ):
            raise RuntimeError(
                "WAL filename must contain exactly 24 hexadecimal characters"
            )
        timeline = int(value[:8], 16)
        if timeline == 0:
            raise RuntimeError("WAL filename has invalid timeline zero")
        return timeline, int(value[8:], 16)

    def _assert_transaction_wal_archived(self, before: dict, target: str) -> bool:
        target_timeline, target_order = self._walfile_order(target)
        after = self._archiver_state()
        if after["failed_count"] != before["failed_count"]:
            raise RuntimeError("PostgreSQL archiver recorded a new failure")
        archived = after["last_archived_wal"]
        if not archived:
            raise _NotReady(f"WAL segment {target} has not been archived")
        timeline, order = self._walfile_order(archived)
        if timeline != target_timeline:
            raise RuntimeError(
                f"Archived WAL {archived} is on a different timeline than {target}"
            )
        if order < target_order:
            raise _NotReady(
                f"Archived WAL {archived} precedes required transaction segment {target}"
            )
        return True

    def _assert_backup_job_pods(self, job_name: str) -> None:
        pods = self._kubectl_json(
            [
                "get",
                "pods",
                "--namespace",
                self.config.source_namespace,
                "--selector",
                f"job-name={job_name}",
            ]
        ).get("items", [])
        if not pods:
            raise RuntimeError("Completed backup Job has no Pod to inspect")
        for pod in pods:
            self._assert_container_images(
                pod.get("spec", {}).get("containers"), self._source_image or ""
            )

    def run_source_backup(self) -> BackupEvidence:
        """Run the chart's backup CronJob once and prove remote/WAL semantics."""

        self._require_preflight()
        if not self._source_seeded or not self._primary_pod:
            raise RuntimeError("Seeded and verified source database is required first")
        before_names = {
            backup["backup_name"] for backup in self._backup_list()
        }
        self._assert_no_backup_overlap()
        job_name = f"{self.config.run_id}-source-backup"
        self._run(
            [
                self._tools["kubectl"],
                "create",
                "job",
                job_name,
                "--from=cronjob/drycc-database-cronjob-backup",
                "--namespace",
                self.config.source_namespace,
            ],
            timeout=COMMAND_TIMEOUT,
        )
        self._assert_no_backup_overlap(job_name)
        job = self._wait_for_job(
            self.config.source_namespace, job_name, timeout=BACKUP_TIMEOUT
        )
        self._assert_no_backup_overlap(job_name)
        self._assert_container_images(
            job.get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("containers"),
            self._source_image or "",
        )
        self._assert_backup_job_pods(job_name)
        backups = self._backup_list()
        name, finish_time = self._select_new_backup(before_names, backups)
        try:
            wal_show = json.loads(self._walg(["wal-show", "--detailed-json"]))
        except json.JSONDecodeError as error:
            raise RuntimeError("WAL-G wal-show returned malformed JSON") from error
        if (
            not isinstance(wal_show, list)
            or not wal_show
            or not all(isinstance(timeline, dict) for timeline in wal_show)
            or not any(
                (
                    timeline.get("segments_count", timeline.get("SegmentsCount", 0))
                    > 0
                )
                for timeline in wal_show
            )
        ):
            raise RuntimeError("WAL-G wal-show has no nonempty timeline segment evidence")
        try:
            wal_verify = json.loads(
                self._walg(["wal-verify", "integrity", "timeline", "--json"])
            )
        except json.JSONDecodeError as error:
            raise RuntimeError("WAL-G wal-verify returned malformed JSON") from error
        if not isinstance(wal_verify, dict):
            raise RuntimeError("WAL-G wal-verify must return a JSON object")
        for check in ("integrity", "timeline"):
            result = wal_verify.get(check)
            if not isinstance(result, dict) or result.get("status") != "OK":
                raise RuntimeError(f"WAL-G wal-verify {check} status must be exactly OK")
        marker = self._next_archive_wal_marker()
        self._parse_lsn(
            self._sql(
                self._primary_pod,
                f"SELECT pg_create_restore_point('{marker}')",
            )
        )
        before_archiver = self._archiver_state()
        self._parse_lsn(self._sql(self._primary_pod, "SELECT pg_switch_wal()"))
        self._poll(
            "PostgreSQL archiver progress after explicit WAL switch",
            lambda: self._assert_archiver_progress(before_archiver),
            timeout=ARCHIVER_TIMEOUT,
        )
        evidence = BackupEvidence(
            name=name,
            finish_time=finish_time,
            wal_json={"wal_show": wal_show, "wal_verify": wal_verify},
        )
        self._source_retained_backups = self._completed_source_backup_names(backups)
        self._source_backup = evidence
        return evidence

    def _validated_restore_target(self, target_time: datetime) -> BackupEvidence:
        evidence = self._source_backup
        if evidence is None:
            raise RuntimeError("A verified source BackupEvidence is required before restore")
        if not isinstance(target_time, datetime):
            raise ValueError("Restore target time is required and must be a datetime")
        if target_time.tzinfo is None or target_time.utcoffset() is None:
            raise ValueError("Restore target time must include a timezone")
        if evidence.finish_time.tzinfo is None or evidence.finish_time.utcoffset() is None:
            raise ValueError("Selected backup finish_time must include a timezone")
        if target_time <= evidence.finish_time:
            raise ValueError(
                "Restore target time must be strictly later than backup finish_time"
            )
        return evidence

    def _target_prefix(self, namespace: str) -> str:
        return f"s3://{self.config.run_id}/{namespace}/drycc-database/pg18"

    def _validate_restore_coordinates(
        self, namespace: str, source_prefix: str, target_prefix: str
    ) -> None:
        targets = {self.config.latest_namespace, self.config.pitr_namespace}
        if namespace not in targets or namespace in {
            self.config.source_namespace,
            self.config.storage_namespace,
        }:
            raise ValueError("Restore must use a distinct owned target namespace")
        if len(targets) != 2:
            raise ValueError("Latest and PITR namespaces must be distinct")
        for label, prefix in (
            ("source", source_prefix),
            ("target", target_prefix),
        ):
            if not isinstance(prefix, str) or not prefix:
                raise ValueError(f"Restore {label} prefix must be nonempty")
            if prefix != prefix.strip() or prefix.endswith("/"):
                raise ValueError(
                    f"Restore {label} prefix must be canonical without a trailing slash"
                )
            if not prefix.startswith(f"s3://{self.config.run_id}/"):
                raise ValueError(f"Restore {label} prefix must use the owned E2E bucket")
        if source_prefix == target_prefix:
            raise ValueError("Restore source and target prefixes must differ")
        expected_source = self._target_prefix(self.config.source_namespace)
        expected_target = self._target_prefix(namespace)
        if source_prefix != expected_source:
            raise ValueError("Restore source prefix is not the canonical source prefix")
        if target_prefix != expected_target:
            raise ValueError("Restore target prefix is not canonical for its namespace")
        for other_namespace, request in self._restore_requests.items():
            if other_namespace != namespace and request["target_prefix"] == target_prefix:
                raise ValueError("Restore target prefixes must be unique per scenario")

    def _assert_new_target_namespace(self, namespace: str) -> None:
        """A nonexistent unique namespace proves there is no reusable Patroni DCS."""

        try:
            self._run(
                [
                    self._tools["kubectl"],
                    "get",
                    "namespace",
                    namespace,
                    "--output",
                    "json",
                ]
            )
        except subprocess.CalledProcessError as error:
            detail = (_output_text(error.stderr) + _output_text(error.stdout)).lower()
            compact = re.sub(r"[^a-z]", "", detail)
            if "notfound" not in compact:
                raise RuntimeError(
                    f"Could not prove empty target DCS/namespace {namespace}"
                ) from error
            return
        except Exception as error:
            raise RuntimeError(
                f"Could not detect target DCS/namespace {namespace}"
            ) from error
        raise RuntimeError(
            f"Target namespace/DCS already exists; an empty isolated DCS is required: "
            f"{namespace}"
        )

    def _restore_values(
        self,
        namespace: str,
        target_prefix: str,
        *,
        restore_enabled: bool,
        source_prefix: str,
        backup_name: str,
        target_time: str,
    ) -> dict:
        if not self._database_credentials:
            self._database_credentials = {
                "superuserPassword": secrets.token_hex(24),
                "replicatorPassword": secrets.token_hex(24),
                "password": secrets.token_hex(24),
            }
            self._register_sensitive(*self._database_credentials.values())
        return {
            "imageRegistry": self.config.dev_registry,
            "imageOrg": self._image_org(),
            "imageTag": self.config.image_tag,
            "imagePullPolicy": "IfNotPresent",
            "replicas": 2,
            "persistence": {
                "enabled": True,
                "size": "1Gi",
                "storageClass": "",
            },
            "storage": {"enabled": False},
            "storageBucket": self.config.run_id,
            "storageEndpoint": self._storage_endpoint(),
            "storageAccesskey": self._storage_credentials["accesskey"],
            "storageSecretkey": self._storage_credentials["secretkey"],
            "storagePathStyle": "true",
            "storageRegion": "us-east-1",
            "walG": {
                "enabled": True,
                "prefix": target_prefix,
                "retainFullBackups": 30,
                "walPushTimeout": "60s",
                "walFetchTimeout": "60s",
                "replicationCidr": self.pod_cidr,
                "restore": {
                    "enabled": restore_enabled,
                    "sourcePrefix": source_prefix if restore_enabled else "",
                    "backupName": backup_name,
                    "targetTime": target_time,
                },
            },
            "cronjob": {
                "enabled": True,
                "scheduleCronJob": "0 3 * * *",
                "startingDeadlineSeconds": 600,
                "activeDeadlineSeconds": 1800,
                "backoffLimit": 0,
            },
            "superuser": "postgres",
            "replicator": "standby",
            "user": "e2e_app",
            **self._database_credentials,
            "initDatabases": "e2e",
            "databaseExtensions": "uuid-ossp",
        }

    def _helm_restore(
        self,
        namespace: str,
        values_path: Path,
        values: dict,
        *,
        create_namespace: bool,
    ) -> None:
        prepared_chart = self._prepare_chart()
        self._write_private_json(values_path, values)
        command = [
            self._tools["helm"],
            "upgrade",
            "--install",
            "drycc-database",
            str(prepared_chart),
            "--namespace",
            namespace,
        ]
        if create_namespace:
            command.append("--create-namespace")
        command.extend(
            [
                "--values",
                str(values_path),
                "--wait",
                "--timeout",
                "10m",
            ]
        )
        self._run(command, timeout=SOURCE_TIMEOUT)

    def _assert_restore_workloads(self, namespace: str, restore_enabled: bool) -> None:
        statefulset = self._kubectl_json(
            ["get", "statefulset", "drycc-database", "--namespace", namespace]
        )
        cronjob = self._kubectl_json(
            [
                "get",
                "cronjob",
                "drycc-database-cronjob-backup",
                "--namespace",
                namespace,
            ]
        )
        database_containers = (
            statefulset.get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("containers")
        )
        backup_containers = (
            cronjob.get("spec", {})
            .get("jobTemplate", {})
            .get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("containers")
        )
        self._assert_container_images(database_containers, self._source_image or "")
        self._assert_container_images(backup_containers, self._source_image or "")
        request = self._restore_requests[namespace]
        expected_environment = {
            "WALG_ENABLED": "true",
            "WALG_S3_PREFIX": request["target_prefix"],
            "WALG_PREVENT_WAL_OVERWRITE": "true",
        }
        restore_names = {
            "WALG_RESTORE_S3_PREFIX",
            "WALG_RESTORE_BACKUP_NAME",
            "WALG_RESTORE_TARGET_TIME",
        }
        if restore_enabled:
            expected_environment.update(
                {
                    "WALG_RESTORE_S3_PREFIX": request["source_prefix"],
                    "WALG_RESTORE_BACKUP_NAME": request["backup_name"],
                    "WALG_RESTORE_TARGET_TIME": request["restore_target_time"],
                }
            )
        selected_containers = []
        for containers, name in (
            (database_containers, "drycc-database"),
            (backup_containers, "drycc-database-cronjob-backup"),
        ):
            matches = [
                container for container in containers if container.get("name") == name
            ]
            if len(matches) != 1:
                raise RuntimeError(f"Target workload must contain exactly one {name}")
            selected_containers.append(matches[0])
        for container in selected_containers:
            entries = container.get("env", [])
            names = [entry.get("name") for entry in entries]
            if len(names) != len(set(names)):
                raise RuntimeError("Target workload contains duplicate environment names")
            environment = {
                entry.get("name"): entry.get("value", "")
                for entry in entries
                if "valueFrom" not in entry
            }
            for name, expected in expected_environment.items():
                if environment.get(name) != expected:
                    raise RuntimeError(
                        f"Target workload {name} does not match the isolated restore contract"
                    )
            if not restore_enabled and restore_names.intersection(names):
                raise RuntimeError(
                    "Post-restore workloads must not retain restore source/target settings"
                )

    def _assert_cronjob_suspension(self, namespace: str, expected: bool) -> None:
        cronjob = self._kubectl_json(
            [
                "get",
                "cronjob",
                "drycc-database-cronjob-backup",
                "--namespace",
                namespace,
            ]
        )
        if cronjob.get("spec", {}).get("suspend") is not expected:
            state = "suspended" if expected else "unsuspended"
            raise RuntimeError(f"Target backup CronJob must be {state} in {namespace}")

    def _set_target_cronjob_suspension(
        self, namespace: str, suspended: bool
    ) -> None:
        patch = json.dumps({"spec": {"suspend": suspended}}, separators=(",", ":"))
        self._run(
            [
                self._tools["kubectl"],
                "patch",
                "cronjob",
                "drycc-database-cronjob-backup",
                "--namespace",
                namespace,
                "--type",
                "merge",
                "--patch",
                patch,
            ],
            timeout=COMMAND_TIMEOUT,
        )
        self._assert_cronjob_suspension(namespace, suspended)

    def _exec_target(self, namespace: str, pod: str, command: list[str]) -> str:
        return self._run(
            [
                self._tools["kubectl"],
                "exec",
                pod,
                "--namespace",
                namespace,
                "--container",
                "drycc-database",
                "--",
                *command,
            ],
            timeout=60,
        ).stdout.strip()

    def _sql_target(
        self, namespace: str, pod: str, sql: str, *, database: str = "postgres"
    ) -> str:
        return self._exec_target(
            namespace, pod, self._sql_command(database, sql)
        )

    def _walg_target(self, namespace: str, pod: str, arguments: list[str]) -> str:
        script = """set -euo pipefail
export PGHOST=drycc-database
export PGPORT=5432
export PGUSER="$DRYCC_DATABASE_REPLICATOR"
export PGPASSWORD="$DRYCC_DATABASE_REPLICATOR_PASSWORD"
export PGDATABASE=postgres
exec wal-g "$@"
"""
        return self._exec_target(
            namespace,
            pod,
            ["init-stack", "bash", "-c", script, "wal-g", *arguments],
        )

    def _target_topology_once(self, namespace: str) -> tuple[str, str]:
        try:
            pods = self._kubectl_json(
                [
                    "get",
                    "pods",
                    "--namespace",
                    namespace,
                    "--selector",
                    "app=drycc-database,cluster-name=drycc-database",
                ]
            )
        except (subprocess.CalledProcessError, RuntimeError) as error:
            raise _NotReady("target database Pods are not queryable") from error
        items = pods.get("items", [])
        if len(items) != 2:
            raise _NotReady("expected exactly two target database Pods")
        names = {item.get("metadata", {}).get("name", "") for item in items}
        for item in items:
            status = item.get("status", {})
            if status.get("phase") != "Running" or not all(
                container.get("ready") is True
                for container in status.get("containerStatuses", [])
            ):
                raise _NotReady("target database Pods are not all running and ready")
            self._assert_container_images(
                item.get("spec", {}).get("containers"), self._source_image or ""
            )
        try:
            output = self._exec_target(
                namespace,
                sorted(names)[0],
                [
                    "init-stack",
                    "patronictl",
                    "list",
                    "drycc-database",
                    "--format",
                    "json",
                ],
            )
            members = json.loads(output)
        except (subprocess.CalledProcessError, json.JSONDecodeError) as error:
            raise _NotReady("target Patroni topology is not available") from error
        if not isinstance(members, list) or len(members) != 2:
            raise _NotReady("target Patroni did not return two members")
        if {member.get("Member") for member in members} != names:
            raise _NotReady("target Patroni members do not match target Pods")
        leaders = [
            member
            for member in members
            if member.get("Role", "").lower() in {"leader", "master", "primary"}
        ]
        replicas = [
            member
            for member in members
            if member.get("Role", "").lower() == "replica"
        ]
        if len(leaders) != 1 or len(replicas) != 1:
            raise _NotReady("expected one target Patroni leader and one replica")
        if leaders[0].get("State", "").lower() != "running":
            raise _NotReady("target Patroni leader is not running")
        if replicas[0].get("State", "").lower() != "streaming":
            raise _NotReady("target Patroni replica is not streaming")
        return leaders[0]["Member"], replicas[0]["Member"]

    def _target_primary_health_once(self, namespace: str) -> dict:
        pods = self._restore_pods.get(namespace)
        if pods is None:
            raise _NotReady("target primary is not selected")
        try:
            health = json.loads(
                self._sql_target(
                    namespace,
                    pods[0],
                    "SELECT json_build_object("
                    "'in_recovery', pg_is_in_recovery(), "
                    "'replay_lsn', pg_last_wal_replay_lsn(), "
                    "'archive_mode', current_setting('archive_mode'), "
                    "'archive_command', current_setting('archive_command'), "
                    "'archive_timeout_seconds', EXTRACT(EPOCH FROM "
                    "current_setting('archive_timeout')::interval), "
                    "'streaming_replicas', (SELECT count(*) FROM pg_stat_replication "
                    "WHERE state = 'streaming'), "
                    "'active_physical_slots', (SELECT count(*) FROM pg_replication_slots "
                    "WHERE slot_type = 'physical' AND active))",
                )
            )
            replayed = self._parse_lsn(health.get("replay_lsn"))
        except (
            subprocess.CalledProcessError,
            json.JSONDecodeError,
            RuntimeError,
        ) as error:
            raise _NotReady("target primary recovery/replay health is unavailable") from error
        if replayed <= 0:
            raise _NotReady("target primary has no replayed WAL LSN")
        if (
            health.get("in_recovery") is not False
            or health.get("archive_mode") != "on"
            or "/usr/share/scripts/wal-g/archive.sh"
            not in health.get("archive_command", "")
            or not isinstance(health.get("archive_timeout_seconds"), (int, float))
            or isinstance(health.get("archive_timeout_seconds"), bool)
            or health.get("archive_timeout_seconds") != 300
            or health.get("streaming_replicas") != 1
            or health.get("active_physical_slots") != 1
        ):
            raise _NotReady(
                "target recovery/archive/replay/streaming/slot assertions failed"
            )
        return health

    def _target_replica_caught_up(self, namespace: str, target_lsn: int) -> bool:
        pods = self._restore_pods.get(namespace)
        if pods is None:
            raise _NotReady("target replica is not selected")
        try:
            health = json.loads(
                self._sql_target(
                    namespace,
                    pods[1],
                    "SELECT json_build_object("
                    "'in_recovery', pg_is_in_recovery(), "
                    "'receiver_status', (SELECT status FROM pg_stat_wal_receiver), "
                    "'receive_lsn', pg_last_wal_receive_lsn(), "
                    "'replay_lsn', pg_last_wal_replay_lsn())",
                )
            )
            received = self._parse_lsn(health.get("receive_lsn"))
            replayed = self._parse_lsn(health.get("replay_lsn"))
        except (
            subprocess.CalledProcessError,
            json.JSONDecodeError,
            RuntimeError,
        ) as error:
            raise _NotReady("target replica recovery/LSN health is unavailable") from error
        if health.get("in_recovery") is not True:
            raise RuntimeError("The target Patroni replica is not in PostgreSQL recovery")
        if health.get("receiver_status") != "streaming":
            raise _NotReady("target replica WAL receiver is not streaming")
        if received < target_lsn or replayed < target_lsn:
            raise _NotReady("target replica receive/replay LSN has not caught up")
        return True

    def _source_business_rows(self) -> list[str]:
        if not self._primary_pod:
            raise RuntimeError("Source primary is unavailable")
        return self._sql(
            self._primary_pod,
            "SELECT id FROM walg_e2e_business ORDER BY id",
            database="e2e",
        ).splitlines()

    def _target_business_rows(self, namespace: str) -> list[str]:
        pods = self._restore_pods.get(namespace)
        if pods is None:
            raise RuntimeError("Target primary is unavailable")
        return self._sql_target(
            namespace,
            pods[0],
            "SELECT id FROM walg_e2e_business ORDER BY id",
            database="e2e",
        ).splitlines()

    def _source_guard_state(self) -> dict[str, object]:
        namespace = self.config.source_namespace
        statefulset = self._kubectl_json(
            ["get", "statefulset", "drycc-database", "--namespace", namespace]
        )
        stateful_uid = statefulset.get("metadata", {}).get("uid")
        if not isinstance(stateful_uid, str) or not stateful_uid:
            raise RuntimeError("Source StatefulSet identity could not be detected")
        resources = {}
        for kind, minimum in (("pvc", 2), ("endpoints", 1)):
            command = ["get", kind, "--namespace", namespace]
            if kind == "endpoints":
                command.extend(
                    [
                        "--selector",
                        "app=drycc-database,cluster-name=drycc-database",
                    ]
                )
            document = self._kubectl_json(command)
            identities = []
            for item in document.get("items", []):
                metadata = item.get("metadata", {})
                name = metadata.get("name")
                uid = metadata.get("uid")
                if not isinstance(name, str) or not name or not isinstance(uid, str) or not uid:
                    raise RuntimeError(f"Source {kind} identity is incomplete")
                identities.append((name, uid))
            if len(identities) < minimum or len(set(identities)) != len(identities):
                raise RuntimeError(f"Source {kind} identities are missing or ambiguous")
            if kind == "pvc" and {name for name, _ in identities} != {
                "database-data-drycc-database-0",
                "database-data-drycc-database-1",
            }:
                raise RuntimeError("Source PVC names do not match the owned database Pods")
            resources[kind] = tuple(sorted(identities))
        identity = self._sql(
            self._primary_pod or "",
            "SELECT system_identifier || '|' || current_setting('data_directory') "
            "FROM pg_control_system()",
        )
        fields = identity.split("|")
        if (
            len(fields) != 2
            or not fields[0].isdigit()
            or int(fields[0]) <= 0
            or not fields[1]
            or fields[1] in {"/", "/data"}
        ):
            raise RuntimeError("Source PGDATA/system identifier evidence is invalid")
        return {
            "statefulset_uid": stateful_uid,
            "pvc": resources["pvc"],
            "dcs": resources["endpoints"],
            "pgdata": (fields[0], fields[1]),
        }

    def _assert_source_preserved(self) -> None:
        if self._source_restore_guard is None:
            raise RuntimeError("Source preservation guard was not captured")
        if self._source_guard_state() != self._source_restore_guard:
            raise RuntimeError(
                "Source DCS/PVC/StatefulSet/PGDATA identity changed during restore"
            )
        topology = self._patroni_topology_once()
        if topology != (self._primary_pod, self._replica_pod):
            raise RuntimeError("Source Patroni primary/replica identity was not preserved")
        self._primary_health_once()
        if set(self._source_business_rows()) != {"original", "latest-only"}:
            raise RuntimeError("Source business rows were not preserved")

    def _archive_source_wal(self) -> None:
        before = self._archiver_state()
        target = self._sql(
            self._primary_pod or "", "SELECT pg_walfile_name(pg_switch_wal())"
        )
        self._walfile_order(target)
        self._poll(
            f"source archiver to reach transaction WAL {target}",
            lambda: self._assert_transaction_wal_archived(before, target),
            timeout=ARCHIVER_TIMEOUT,
        )

    def prepare_restore_timeline(self) -> datetime:
        """Commit/archive kept rows, record DB time, then commit/archive deletion."""

        self._require_preflight()
        evidence = self._source_backup
        if not self._source_seeded or not self._primary_pod or evidence is None:
            raise RuntimeError("A seeded source and completed base backup are required")
        if self._restore_timeline_target is not None:
            raise RuntimeError("Restore timeline has already been prepared")
        if set(self._source_business_rows()) != {"original"}:
            raise RuntimeError("Restore timeline must start with only the original row")
        self._suspend_source_backup_schedule()
        try:
            self._source_restore_guard = self._source_guard_state()
            self._sql(
                self._primary_pod,
                "INSERT INTO walg_e2e_business (id) VALUES ('pitr-kept')",
                database="e2e",
            )
            self._archive_source_wal()
            raw_target = self._sql(self._primary_pod, "SELECT clock_timestamp()")
            try:
                target_time = datetime.fromisoformat(raw_target)
            except ValueError as error:
                raise RuntimeError("Database restore target timestamp is malformed") from error
            self._validated_restore_target(target_time)
            self._sql(
                self._primary_pod,
                "BEGIN; "
                "DELETE FROM walg_e2e_business WHERE id = 'pitr-kept'; "
                "INSERT INTO walg_e2e_business (id) VALUES ('latest-only'); "
                "COMMIT",
                database="e2e",
            )
            self._archive_source_wal()
            if set(self._source_business_rows()) != {"original", "latest-only"}:
                raise RuntimeError("Latest-only source timeline was not committed exactly")
        except Exception:
            try:
                self._restore_source_backup_schedule()
            except Exception as restore_error:
                raise RuntimeError(
                    "Restore timeline failed and the original source backup CronJob "
                    "suspend state could not be restored"
                ) from restore_error
            raise
        self._restore_timeline_target = target_time
        return target_time

    def _prepare_restore_request(
        self,
        namespace: str,
        backup_name: str,
        target_time: datetime,
        restore_target_time: str,
        expected_rows: tuple[str, ...],
        forbidden_rows: tuple[str, ...],
    ) -> dict[str, object]:
        evidence = self._validated_restore_target(target_time)
        if self._restore_timeline_target != target_time:
            raise RuntimeError("Restore must use the exact recorded database timeline target")
        if namespace == self.config.latest_namespace:
            if backup_name != "LATEST" or restore_target_time:
                raise ValueError(
                    "Latest restore requires LATEST and an empty restore target time"
                )
        else:
            if (
                not backup_name
                or backup_name == "LATEST"
                or backup_name != evidence.name
            ):
                raise ValueError(
                    "PITR must use the exact selected source backup, never LATEST"
                )
            if not restore_target_time:
                raise ValueError("PITR requires a nonempty timezone-aware target time")
        source_prefix = self._source_prefix or ""
        target_prefix = self._target_prefix(namespace)
        self._validate_restore_coordinates(namespace, source_prefix, target_prefix)
        if namespace in self._restore_requests:
            raise RuntimeError("Restore namespace has already been used")
        request = {
            "namespace": namespace,
            "source_prefix": source_prefix,
            "target_prefix": target_prefix,
            "backup_name": backup_name,
            "database_target": target_time,
            "restore_target_time": restore_target_time,
            "expected_rows": expected_rows,
            "forbidden_rows": forbidden_rows,
        }
        self._assert_new_target_namespace(namespace)
        self._restore_requests[namespace] = request
        return request

    def verify_restored_cluster(
        self,
        namespace: str,
        expected_rows: Sequence[str],
        forbidden_rows: Sequence[str],
        backup_name: str,
        target_time: datetime,
    ) -> None:
        """Prove custom WAL-G recovery, exact rows, replication and source safety."""

        request = self._restore_requests.get(namespace)
        if request is None:
            raise RuntimeError("Restore request was not installed and recorded")
        if backup_name != request["backup_name"] or target_time != request["database_target"]:
            raise RuntimeError("Restore verification coordinates do not match the request")
        expected = tuple(expected_rows)
        forbidden = tuple(forbidden_rows)
        if expected != request["expected_rows"] or forbidden != request["forbidden_rows"]:
            raise RuntimeError("Restore row oracle cannot be weakened")
        if set(expected).intersection(forbidden):
            raise ValueError("Expected and forbidden restored rows must be disjoint")
        self._restore_pods[namespace] = self._poll(
            f"target Patroni roles in {namespace}",
            lambda: self._target_topology_once(namespace),
            timeout=SOURCE_TIMEOUT,
        )
        primary, _ = self._restore_pods[namespace]
        patroni_config = self._exec_target(
            namespace,
            primary,
            ["init-stack", "bash", "-c", "cat /data/patroni.yaml"],
        )
        if (
            re.search(r"(?m)^\s*method:\s*wal-g\s*$", patroni_config) is None
            or "/usr/share/scripts/wal-g/bootstrap.sh" not in patroni_config
            or "/usr/share/scripts/wal-g/fetch-source.sh" not in patroni_config
            or "recovery_target_action: promote" not in patroni_config
            or re.search(r"(?m)^\s*initdb\s*:", patroni_config) is not None
        ):
            raise RuntimeError("Target did not use custom WAL-G bootstrap without initdb")
        recovery_targets = [
            line.strip()
            for line in patroni_config.splitlines()
            if re.match(r"^\s*recovery_target_time\s*:", line)
        ]
        if namespace == self.config.pitr_namespace:
            target = str(request["restore_target_time"])
            accepted = {
                f"recovery_target_time: {target}",
                f"recovery_target_time: '{target}'",
                f'recovery_target_time: "{target}"',
            }
            if len(recovery_targets) != 1 or recovery_targets[0] not in accepted:
                raise RuntimeError(
                    "PITR bootstrap must contain exactly the requested "
                    "recovery_target_time"
                )
        elif recovery_targets:
            raise RuntimeError(
                "Latest bootstrap must not contain recovery_target_time"
            )
        restore_environment = self._exec_target(
            namespace,
            primary,
            [
                "init-stack",
                "bash",
                "-c",
                "printf '%s\\n' \"$WALG_S3_PREFIX\" "
                "\"$WALG_RESTORE_S3_PREFIX\" \"$WALG_RESTORE_BACKUP_NAME\" "
                "\"$WALG_RESTORE_TARGET_TIME\" \"$PGDATA\"",
            ],
        ).splitlines()
        expected_environment = [
            request["target_prefix"],
            request["source_prefix"],
            backup_name,
            request["restore_target_time"],
        ]
        if restore_environment[:4] != expected_environment or len(restore_environment) != 5:
            raise RuntimeError("Target restore/archive WAL-G prefixes or settings differ")
        if not restore_environment[4] or restore_environment[4] in {"/", "/data"}:
            raise RuntimeError("Target PGDATA is empty or unsafe")
        self._poll(
            f"target primary replay/streaming/slots in {namespace}",
            lambda: self._target_primary_health_once(namespace),
            timeout=SOURCE_TIMEOUT,
        )
        rows = self._target_business_rows(namespace)
        if set(rows) != set(expected) or len(rows) != len(expected):
            raise RuntimeError(
                f"Restored business rows differ; forbidden rows must be absent: {forbidden}"
            )
        if set(rows).intersection(forbidden):
            raise RuntimeError("Forbidden restored business rows are present")
        current_lsn = self._parse_lsn(
            self._sql_target(namespace, primary, "SELECT pg_current_wal_lsn()")
        )
        self._poll(
            f"target replica receive/replay LSN in {namespace}",
            lambda: self._target_replica_caught_up(namespace, current_lsn),
            timeout=SOURCE_TIMEOUT,
        )
        self._assert_source_preserved()
        self._restore_verified.add(namespace)

    def _restore_scenario(
        self,
        namespace: str,
        backup_name: str,
        target_time: datetime,
        restore_target_time: str,
        expected_rows: tuple[str, ...],
        forbidden_rows: tuple[str, ...],
    ) -> None:
        self._require_preflight()
        request = self._prepare_restore_request(
            namespace,
            backup_name,
            target_time,
            restore_target_time,
            expected_rows,
            forbidden_rows,
        )
        mode = "latest" if namespace == self.config.latest_namespace else "pitr"
        values = self._restore_values(
            namespace,
            str(request["target_prefix"]),
            restore_enabled=True,
            source_prefix=str(request["source_prefix"]),
            backup_name=backup_name,
            target_time=restore_target_time,
        )
        if mode == "latest":
            self._assert_latest_matches_retained_backup()
        else:
            self._restore_source_backup_schedule()
        self._helm_restore(
            namespace,
            self.config.work_directory / f"{mode}-restore-values.json",
            values,
            create_namespace=True,
        )
        self._assert_restore_workloads(namespace, True)
        self._assert_cronjob_suspension(namespace, True)
        self.verify_restored_cluster(
            namespace,
            expected_rows,
            forbidden_rows,
            backup_name,
            target_time,
        )
        if mode == "latest":
            # Full target verification proves that bootstrap has resolved LATEST.
            self._restore_source_backup_schedule()
        self.complete_post_restore_backup(namespace)

    def restore_latest(self, target_time: datetime) -> None:
        """Restore LATEST into a new namespace/DCS and a distinct archive prefix."""

        try:
            self._restore_scenario(
                self.config.latest_namespace,
                "LATEST",
                target_time,
                "",
                ("latest-only", "original"),
                ("pitr-kept",),
            )
        finally:
            self._restore_source_backup_schedule()

    def restore_pitr(self, target_time: datetime) -> None:
        """Restore the exact named base backup to the recorded aware DB time."""

        evidence = self._source_backup
        backup_name = evidence.name if evidence is not None else "LATEST"
        try:
            self._restore_scenario(
                self.config.pitr_namespace,
                backup_name,
                target_time,
                target_time.isoformat() if isinstance(target_time, datetime) else "",
                ("original", "pitr-kept"),
                ("latest-only",),
            )
        finally:
            self._restore_source_backup_schedule()

    def _verify_post_restore_health(self, namespace: str) -> None:
        request = self._restore_requests[namespace]
        self._restore_pods[namespace] = self._poll(
            f"post-disable target Patroni roles in {namespace}",
            lambda: self._target_topology_once(namespace),
            timeout=SOURCE_TIMEOUT,
        )
        primary, _ = self._restore_pods[namespace]
        self._poll(
            f"post-disable target replay/streaming/slots in {namespace}",
            lambda: self._target_primary_health_once(namespace),
            timeout=SOURCE_TIMEOUT,
        )
        expected = tuple(request["expected_rows"])
        rows = self._target_business_rows(namespace)
        if set(rows) != set(expected) or len(rows) != len(expected):
            raise RuntimeError("Post-disable target business rows changed")
        current_lsn = self._parse_lsn(
            self._sql_target(namespace, primary, "SELECT pg_current_wal_lsn()")
        )
        self._poll(
            f"post-disable target replica receive/replay LSN in {namespace}",
            lambda: self._target_replica_caught_up(namespace, current_lsn),
            timeout=SOURCE_TIMEOUT,
        )

    def _target_backup_list(self, namespace: str) -> list[dict]:
        pods = self._restore_pods.get(namespace)
        if pods is None:
            raise RuntimeError("Target primary is required for backup inspection")
        try:
            backups = json.loads(
                self._walg_target(
                    namespace, pods[0], ["backup-list", "--detail", "--json"]
                )
            )
        except json.JSONDecodeError as error:
            raise RuntimeError("Target WAL-G backup-list returned malformed JSON") from error
        if not isinstance(backups, list) or not all(
            isinstance(backup, dict) for backup in backups
        ):
            raise RuntimeError("Target WAL-G backup-list must return an object array")
        names = [backup.get("backup_name") for backup in backups]
        if any(not isinstance(name, str) or not name for name in names):
            raise RuntimeError("Every target WAL-G backup must have a nonempty name")
        if len(set(names)) != len(names):
            raise RuntimeError("Target WAL-G backup-list returned duplicate names")
        return backups

    def _target_backup_jobs(self, namespace: str) -> list[dict]:
        jobs = self._kubectl_json(
            ["get", "jobs", "--namespace", namespace]
        ).get("items", [])
        return [
            job
            for job in jobs
            if any(
                container.get("name") == "drycc-database-cronjob-backup"
                for container in job.get("spec", {})
                .get("template", {})
                .get("spec", {})
                .get("containers", [])
            )
        ]

    def _assert_target_backup_overlap(
        self, namespace: str, allowed_name: str | None = None
    ) -> None:
        for job in self._target_backup_jobs(namespace):
            name = job.get("metadata", {}).get("name", "")
            if name == allowed_name:
                continue
            status = job.get("status")
            conditions = status.get("conditions") if isinstance(status, dict) else None
            if not isinstance(conditions, list) or any(
                not isinstance(condition, dict) for condition in conditions
            ):
                raise RuntimeError(f"Target backup Job has malformed status: {name}")
            complete = [
                condition
                for condition in conditions
                if condition.get("type") == "Complete"
            ]
            failed = [
                condition
                for condition in conditions
                if condition.get("type") == "Failed"
            ]
            succeeded = status.get("succeeded")
            if (
                status.get("active", 0)
                or status.get("failed", 0)
                or any(condition.get("status") != "False" for condition in failed)
                or not isinstance(succeeded, int)
                or isinstance(succeeded, bool)
                or succeeded < 1
                or len(complete) != 1
                or complete[0].get("status") != "True"
            ):
                raise RuntimeError(
                    "Target backup Job is not conclusively terminal-successful; "
                    f"success and exactly one Complete=True condition are required: {name}"
                )

    def _assert_target_backup_job_pods(self, namespace: str, job_name: str) -> None:
        pods = self._kubectl_json(
            [
                "get",
                "pods",
                "--namespace",
                namespace,
                "--selector",
                f"job-name={job_name}",
            ]
        ).get("items", [])
        if not pods:
            raise RuntimeError("Completed target backup Job has no Pod to inspect")
        for pod in pods:
            self._assert_container_images(
                pod.get("spec", {}).get("containers"), self._source_image or ""
            )

    def _target_wal_evidence(self, namespace: str) -> dict:
        pods = self._restore_pods.get(namespace)
        if pods is None:
            raise RuntimeError("Target primary is required for WAL verification")
        try:
            wal_show = json.loads(
                self._walg_target(namespace, pods[0], ["wal-show", "--detailed-json"])
            )
        except json.JSONDecodeError as error:
            raise RuntimeError("Target WAL-G wal-show returned malformed JSON") from error
        if (
            not isinstance(wal_show, list)
            or not wal_show
            or not all(isinstance(timeline, dict) for timeline in wal_show)
            or not any(
                timeline.get("segments_count", timeline.get("SegmentsCount", 0)) > 0
                for timeline in wal_show
            )
        ):
            raise RuntimeError("Target WAL-G wal-show has no segment evidence")
        try:
            wal_verify = json.loads(
                self._walg_target(
                    namespace,
                    pods[0],
                    ["wal-verify", "integrity", "timeline", "--json"],
                )
            )
        except json.JSONDecodeError as error:
            raise RuntimeError("Target WAL-G wal-verify returned malformed JSON") from error
        if not isinstance(wal_verify, dict):
            raise RuntimeError("Target WAL-G wal-verify must return an object")
        for check in ("integrity", "timeline"):
            result = wal_verify.get(check)
            if not isinstance(result, dict) or result.get("status") != "OK":
                raise RuntimeError(f"Target WAL-G wal-verify {check} must be exactly OK")
        return {"wal_show": wal_show, "wal_verify": wal_verify}

    def _target_archiver_state(self, namespace: str) -> dict:
        pods = self._restore_pods.get(namespace)
        if pods is None:
            raise RuntimeError("Target primary is unavailable")
        try:
            state = json.loads(
                self._sql_target(
                    namespace,
                    pods[0],
                    "SELECT json_build_object("
                    "'archived_count', archived_count, "
                    "'failed_count', failed_count, "
                    "'last_archived_wal', COALESCE(last_archived_wal, '')) "
                    "FROM pg_stat_archiver",
                )
            )
        except json.JSONDecodeError as error:
            raise RuntimeError("Target pg_stat_archiver returned malformed JSON") from error
        if (
            not isinstance(state.get("archived_count"), int)
            or not isinstance(state.get("failed_count"), int)
            or not isinstance(state.get("last_archived_wal"), str)
        ):
            raise RuntimeError("Target pg_stat_archiver evidence has invalid fields")
        return state

    def _target_archiver_progress(self, namespace: str, before: dict) -> bool:
        after = self._target_archiver_state(namespace)
        if after["failed_count"] != before["failed_count"]:
            raise RuntimeError("Target PostgreSQL archiver recorded a new failure")
        if (
            after["archived_count"] <= before["archived_count"]
            or not after["last_archived_wal"]
            or after["last_archived_wal"] == before["last_archived_wal"]
        ):
            raise _NotReady("target archived_count/last_archived_wal have not advanced")
        return True

    def complete_post_restore_backup(self, namespace: str) -> None:
        """Disable restore on the same prefix and require a fresh valid backup."""

        request = self._restore_requests.get(namespace)
        if request is None or namespace not in self._restore_verified:
            raise RuntimeError("A fully verified restored cluster is required first")
        if namespace in self._restore_completed:
            raise RuntimeError("Post-restore backup has already completed")
        target_prefix = str(request["target_prefix"])
        if target_prefix != self._target_prefix(namespace):
            raise RuntimeError("Post-restore target prefix must remain unchanged")
        self._validate_restore_coordinates(
            namespace, str(request["source_prefix"]), target_prefix
        )
        mode = "latest" if namespace == self.config.latest_namespace else "pitr"
        disabled = self._restore_values(
            namespace,
            target_prefix,
            restore_enabled=False,
            source_prefix="",
            backup_name="LATEST",
            target_time="",
        )
        self._helm_restore(
            namespace,
            self.config.work_directory / f"{mode}-post-restore-values.json",
            disabled,
            create_namespace=False,
        )
        self._assert_restore_workloads(namespace, False)
        self._assert_cronjob_suspension(namespace, False)
        try:
            # Helm has verifiably unsuspended the schedule. Immediately fence it
            # before inspecting or creating the one permitted manual backup Job.
            self._set_target_cronjob_suspension(namespace, True)
            self._verify_post_restore_health(namespace)
            pods = self._restore_pods[namespace]
            before_names = {
                backup["backup_name"] for backup in self._target_backup_list(namespace)
            }
            self._assert_target_backup_overlap(namespace)
            job_name = f"{self.config.run_id}-{mode}-post-restore-backup"
            self._run(
                [
                    self._tools["kubectl"],
                    "create",
                    "job",
                    job_name,
                    "--from=cronjob/drycc-database-cronjob-backup",
                    "--namespace",
                    namespace,
                ]
            )
            self._assert_target_backup_overlap(namespace, job_name)
            job = self._wait_for_job(namespace, job_name, timeout=BACKUP_TIMEOUT)
            self._assert_target_backup_overlap(namespace, job_name)
            self._assert_container_images(
                job.get("spec", {})
                .get("template", {})
                .get("spec", {})
                .get("containers"),
                self._source_image or "",
            )
            self._assert_target_backup_job_pods(namespace, job_name)
            name, finish_time = self._select_new_backup(
                before_names, self._target_backup_list(namespace)
            )
            wal_json = self._target_wal_evidence(namespace)
            marker = self._next_archive_wal_marker()
            self._parse_lsn(
                self._sql_target(
                    namespace,
                    pods[0],
                    f"SELECT pg_create_restore_point('{marker}')",
                )
            )
            before_archiver = self._target_archiver_state(namespace)
            self._parse_lsn(
                self._sql_target(namespace, pods[0], "SELECT pg_switch_wal()")
            )
            self._poll(
                "target archiver progress after post-restore backup",
                lambda: self._target_archiver_progress(namespace, before_archiver),
                timeout=ARCHIVER_TIMEOUT,
            )
            self._assert_source_preserved()
            evidence = BackupEvidence(
                name=name,
                finish_time=finish_time,
                wal_json=wal_json,
            )
        finally:
            original_error = sys.exc_info()[1]
            try:
                self._set_target_cronjob_suspension(namespace, False)
            except Exception as restore_error:
                message = (
                    "Failed to restore and read back the unsuspended target backup "
                    f"CronJob state in {namespace}"
                )
                if original_error is None:
                    raise RuntimeError(message) from restore_error
                original_error.add_note(f"{message}: {restore_error}")
        self._post_restore_backups[namespace] = evidence
        self._restore_completed.add(namespace)

    def _failover_candidate_health(self, primary: str, candidate: str) -> dict:
        """Require a streaming candidate within Patroni's configured byte lag."""

        try:
            health = json.loads(
                self._sql(
                    candidate,
                    "SELECT json_build_object("
                    "'in_recovery', pg_is_in_recovery(), "
                    "'receiver_status', (SELECT status FROM pg_stat_wal_receiver), "
                    "'receive_lsn', pg_last_wal_receive_lsn(), "
                    "'replay_lsn', pg_last_wal_replay_lsn(), "
                    "'replay_pause_state', pg_get_wal_replay_pause_state(), "
                    "'replay_lag_bytes', pg_wal_lsn_diff("
                    "pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn()))",
                )
            )
            received = self._parse_lsn(health.get("receive_lsn"))
            replayed = self._parse_lsn(health.get("replay_lsn"))
            # The later primary position conservatively bounds advancement while
            # the candidate's health and LSN evidence was being read.
            primary_lsn = self._parse_lsn(
                self._sql(primary, "SELECT pg_current_wal_lsn()")
            )
        except (
            subprocess.CalledProcessError,
            json.JSONDecodeError,
            RuntimeError,
        ) as error:
            raise _NotReady("failover candidate LSN/lag health is unavailable") from error
        if not isinstance(health, dict):
            raise RuntimeError("Failover candidate health must be a JSON object")
        if health.get("in_recovery") is not True:
            raise RuntimeError("Failover candidate is not in PostgreSQL recovery")
        if (
            health.get("receiver_status") != "streaming"
            or health.get("replay_pause_state") != "not paused"
        ):
            raise _NotReady("failover candidate is not streaming and unpaused")
        if replayed > received:
            raise RuntimeError("Failover candidate replay LSN exceeds its receive LSN")
        declared_replay_lag = health.get("replay_lag_bytes")
        if (
            not isinstance(declared_replay_lag, int)
            or isinstance(declared_replay_lag, bool)
            or declared_replay_lag != received - replayed
        ):
            raise RuntimeError("Failover candidate replay lag evidence is invalid")
        receive_lag = max(0, primary_lsn - received)
        replay_lag = max(0, primary_lsn - replayed)
        if max(receive_lag, replay_lag, declared_replay_lag) > MAX_FAILOVER_LAG_BYTES:
            raise _NotReady("failover candidate exceeds maximum_lag_on_failover")
        evidence = {
            "candidate": candidate,
            "receive_lsn": health["receive_lsn"],
            "replay_lsn": health["replay_lsn"],
            "receive_lag_bytes": receive_lag,
            "replay_lag_bytes": replay_lag,
        }
        self.replica_rebuild_evidence["failover_candidate"] = evidence
        return evidence

    def _failover_to_replica(self, primary: str, candidate: str) -> None:
        self._poll(
            "healthy in-sync Patroni failover candidate",
            lambda: self._failover_candidate_health(primary, candidate),
            timeout=SOURCE_TIMEOUT,
        )
        if self._patroni_topology_once() != (primary, candidate):
            raise RuntimeError("Source topology changed before the requested failover")
        self._exec(
            primary,
            [
                "init-stack",
                "patronictl",
                "failover",
                "drycc-database",
                "--candidate",
                candidate,
                "--force",
            ],
        )

        def promoted():
            topology = self._patroni_topology_once()
            if topology != (candidate, primary):
                raise _NotReady("Patroni failover has not produced the requested roles")
            return topology

        self._primary_pod, self._replica_pod = self._poll(
            "Patroni failover to the checked candidate",
            promoted,
            timeout=SOURCE_TIMEOUT,
        )
        self._poll(
            "new source primary archive/streaming/slot health",
            self._primary_health_once,
            timeout=SOURCE_TIMEOUT,
        )

    @staticmethod
    def _is_not_found(error: subprocess.CalledProcessError) -> bool:
        detail = (_output_text(error.stderr) + _output_text(error.stdout)).lower()
        return "notfound" in re.sub(r"[^a-z]", "", detail)

    def _source_pod_absent(self, member: str) -> bool:
        try:
            pod = self._kubectl_json(
                [
                    "get",
                    "pod",
                    member,
                    "--namespace",
                    self.config.source_namespace,
                ]
            )
        except subprocess.CalledProcessError as error:
            if self._is_not_found(error):
                return True
            raise RuntimeError("Could not prove the selected source Pod is absent") from error
        if pod.get("metadata", {}).get("name") != member:
            raise RuntimeError("Source Pod absence probe returned the wrong identity")
        raise _NotReady("selected source Pod still exists")

    def _source_pvc_absent(self, claim: str) -> bool:
        try:
            pvc = self._kubectl_json(
                [
                    "get",
                    "pvc",
                    claim,
                    "--namespace",
                    self.config.source_namespace,
                ]
            )
        except subprocess.CalledProcessError as error:
            if self._is_not_found(error):
                return True
            raise RuntimeError("Could not prove the selected source PVC is absent") from error
        if pvc.get("metadata", {}).get("name") != claim:
            raise RuntimeError("Source PVC absence probe returned the wrong identity")
        raise _NotReady("selected source PVC still exists")

    def _source_member_volume_identity(
        self, member: str, statefulset_uid: str
    ) -> tuple[str, str]:
        """Bind exactly one StatefulSet Pod volume to its exact owned PVC."""

        namespace = self.config.source_namespace
        pod = self._kubectl_json(
            ["get", "pod", member, "--namespace", namespace]
        )
        metadata = pod.get("metadata", {})
        pod_uid = metadata.get("uid")
        if (
            metadata.get("name") != member
            or metadata.get("namespace") != namespace
            or not isinstance(pod_uid, str)
            or not pod_uid
        ):
            raise RuntimeError("Selected source Pod identity is invalid")
        controllers = [
            owner
            for owner in metadata.get("ownerReferences", [])
            if owner.get("controller") is True
        ]
        if (
            len(controllers) != 1
            or controllers[0].get("apiVersion") != "apps/v1"
            or controllers[0].get("kind") != "StatefulSet"
            or controllers[0].get("name") != "drycc-database"
            or controllers[0].get("uid") != statefulset_uid
        ):
            raise RuntimeError("Selected Pod is not owned by the exact source StatefulSet")
        volumes = pod.get("spec", {}).get("volumes", [])
        claims = [
            volume.get("persistentVolumeClaim", {}).get("claimName")
            for volume in volumes
            if "persistentVolumeClaim" in volume
        ]
        expected_claim = f"database-data-{member}"
        if claims != [expected_claim]:
            raise RuntimeError(
                "Selected Pod must have exactly one owned database-data PVC claim"
            )
        pvc = self._kubectl_json(
            ["get", "pvc", expected_claim, "--namespace", namespace]
        )
        pvc_metadata = pvc.get("metadata", {})
        pvc_uid = pvc_metadata.get("uid")
        if (
            pvc_metadata.get("name") != expected_claim
            or pvc_metadata.get("namespace") != namespace
            or not isinstance(pvc_uid, str)
            or not pvc_uid
            or pvc.get("status", {}).get("phase") != "Bound"
        ):
            raise RuntimeError("Selected source PVC identity or binding is invalid")
        return pod_uid, pvc_uid

    def _set_source_pause(self, pod: str, paused: bool) -> None:
        action = "pause" if paused else "resume"
        output = self._exec(
            pod,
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
        # Patroni 4.1.5 --wait reports when every member recognized the
        # requested state. Its timeout path can still exit zero, so require the
        # actual all-member success acknowledgement rather than exit status alone.
        expected = (
            "Success: cluster management is "
            + ("paused" if paused else "resumed")
        )
        if expected not in {line.strip() for line in output.splitlines()}:
            raise RuntimeError(
                f"Patroni {action} was not acknowledged by every source member"
            )

    def _verify_final_source_roles(self, survivor: str, target: str) -> None:
        current = self._patroni_topology_once()
        if current[0] == target:
            raise RuntimeError("Refusing to scale or delete the current leader PVC")
        if current != (survivor, target):
            raise RuntimeError("Source topology changed after Patroni pause")
        for member, expected, role in (
            (target, True, "target replica"),
            (survivor, False, "survivor primary"),
        ):
            try:
                response = self._sql(member, "SELECT pg_is_in_recovery()").strip()
            except subprocess.CalledProcessError as error:
                raise RuntimeError(f"Final {role} role read-back failed") from error
            if response not in {"t", "f"}:
                raise RuntimeError(f"Final {role} role read-back was invalid")
            if (response == "t") is not expected:
                raise RuntimeError(
                    f"Final PostgreSQL role verification failed for {role} {member}"
                )

    def rebuild_replica_pvc(self) -> None:
        """Rebuild only the highest-ordinal confirmed non-leader source PVC."""

        self._require_preflight()
        expected_restores = {
            self.config.latest_namespace,
            self.config.pitr_namespace,
        }
        if (
            not self._source_seeded
            or self._source_backup is None
            or self._restore_completed != expected_restores
        ):
            raise RuntimeError("Both completed restores and the source backup are required first")
        if self._replica_rebuild_complete:
            raise RuntimeError("Replica PVC rebuild has already completed")

        primary, replica = self._poll(
            "fresh source Patroni topology before PVC selection",
            self._patroni_topology_once,
            timeout=SOURCE_TIMEOUT,
        )
        self._primary_pod, self._replica_pod = primary, replica
        ordinals = {}
        for member in (primary, replica):
            match = re.fullmatch(r"drycc-database-(\d+)", member)
            if match is None:
                raise RuntimeError("Source member is not a StatefulSet ordinal")
            ordinals[member] = int(match.group(1))
        if set(ordinals) != {"drycc-database-0", "drycc-database-1"}:
            raise RuntimeError("PVC rebuild requires exactly source StatefulSet ordinals 0 and 1")
        target = max(ordinals, key=ordinals.get)
        if primary == target:
            survivor = replica
            self._failover_to_replica(primary, survivor)
            primary, replica = self._primary_pod, self._replica_pod
        else:
            survivor = primary
        if (primary, replica) != (survivor, target) or replica != target:
            raise RuntimeError("Highest-ordinal source member is not a confirmed non-leader")

        self._poll(
            "source primary health before replica PVC rebuild",
            self._primary_health_once,
            timeout=SOURCE_TIMEOUT,
        )
        initial_lsn = self._parse_lsn(
            self._sql(primary, "SELECT pg_current_wal_lsn()")
        )
        self._poll(
            "source replica health before PVC rebuild",
            lambda: self._replica_caught_up(initial_lsn),
            timeout=SOURCE_TIMEOUT,
        )
        before = self._source_guard_state()

        # Selection is useless if roles changed while health/identity was captured.
        current = self._patroni_topology_once()
        if current[0] == target:
            raise RuntimeError("Refusing to scale or delete the current leader PVC")
        if current != (survivor, target):
            raise RuntimeError("Source topology changed before replica PVC selection")

        statefulset = self._kubectl_json(
            [
                "get",
                "statefulset",
                "drycc-database",
                "--namespace",
                self.config.source_namespace,
            ]
        )
        if statefulset.get("metadata", {}).get("uid") != before["statefulset_uid"]:
            raise RuntimeError("Source StatefulSet identity changed before scale-down")
        spec = statefulset.get("spec", {})
        if spec.get("replicas") != 2 or type(spec.get("replicas")) is not int:
            raise RuntimeError("Source StatefulSet must have exactly two replicas")
        if spec.get("selector", {}).get("matchLabels") != {
            "app": "drycc-database",
            "cluster-name": "drycc-database",
        }:
            raise RuntimeError("Source StatefulSet selector is not the owned database selector")
        claim_templates = spec.get("volumeClaimTemplates", [])
        if [
            template.get("metadata", {}).get("name")
            for template in claim_templates
        ] != ["database-data"]:
            raise RuntimeError("Source StatefulSet must own exactly one database-data template")

        target_claim = f"database-data-{target}"
        survivor_claim = f"database-data-{survivor}"
        before_pvcs = dict(before["pvc"])
        old_pod_uid, old_pvc_uid = self._source_member_volume_identity(
            target, str(before["statefulset_uid"])
        )
        if old_pvc_uid != before_pvcs.get(target_claim):
            raise RuntimeError("Selected PVC does not match the captured owned identity")
        self.replica_rebuild_evidence.update(
            target=target,
            survivor=survivor,
            target_pvc=target_claim,
            survivor_pvc=survivor_claim,
        )

        pause_attempted = False
        try:
            pause_attempted = True
            self._set_source_pause(survivor, True)
            self._verify_final_source_roles(survivor, target)
            self._run(
                [
                    self._tools["kubectl"],
                    "scale",
                    "statefulset",
                    "drycc-database",
                    "--namespace",
                    self.config.source_namespace,
                    "--replicas=1",
                ]
            )
            self._poll(
                f"absence of selected non-leader Pod {target}",
                lambda: self._source_pod_absent(target),
                timeout=SOURCE_TIMEOUT,
            )
            self._run(
                [
                    self._tools["kubectl"],
                    "delete",
                    "pvc",
                    target_claim,
                    "--namespace",
                    self.config.source_namespace,
                    "--wait=true",
                ]
            )
            self._poll(
                f"deletion of only selected PVC {target_claim}",
                lambda: self._source_pvc_absent(target_claim),
                timeout=SOURCE_TIMEOUT,
            )
            self._run(
                [
                    self._tools["kubectl"],
                    "scale",
                    "statefulset",
                    "drycc-database",
                    "--namespace",
                    self.config.source_namespace,
                    "--replicas=2",
                ]
            )
            self._set_source_pause(survivor, False)
            pause_attempted = False
        finally:
            if pause_attempted:
                original_error = sys.exc_info()[1]
                try:
                    self._set_source_pause(survivor, False)
                except Exception as resume_error:
                    if original_error is None:
                        raise
                    original_error.add_note(
                        f"Failure-safe Patroni resume also failed: {resume_error}"
                    )

        def replacement_ready():
            roles = self._patroni_topology_once()
            if roles[0] != survivor:
                raise RuntimeError("The surviving source primary changed during PVC rebuild")
            if roles != (survivor, target):
                raise _NotReady("replacement member does not have the expected replica role")
            pod_uid, pvc_uid = self._source_member_volume_identity(
                target, str(before["statefulset_uid"])
            )
            if pod_uid == old_pod_uid:
                raise _NotReady("replacement source Pod identity has not changed")
            if pvc_uid == old_pvc_uid:
                raise RuntimeError("Replacement member reused the old target PVC")
            return pod_uid, pvc_uid

        new_pod_uid, new_pvc_uid = self._poll(
            "replacement Pod, new PVC, survivor primary and replica role",
            replacement_ready,
            timeout=SOURCE_TIMEOUT,
        )
        self._primary_pod, self._replica_pod = survivor, target
        logs = self._run(
            [
                self._tools["kubectl"],
                "logs",
                target,
                "--namespace",
                self.config.source_namespace,
                "--container",
                "drycc-database",
            ],
            timeout=COMMAND_TIMEOUT,
        ).stdout
        if re.search(r"replica has been created using wal_g", logs, re.IGNORECASE) is None:
            raise RuntimeError("Replacement member lacks successful WAL-G wal_g method evidence")
        if re.search(r"replica has been created using basebackup", logs, re.IGNORECASE):
            raise RuntimeError("Replacement member used basebackup instead of WAL-G")
        pg_version = self._script(
            target,
            'set -euo pipefail\ntest -s "$PGDATA/PG_VERSION"\ncat "$PGDATA/PG_VERSION"',
        )
        if pg_version.strip() != "18":
            raise RuntimeError("Replacement member PG_VERSION is empty or not PostgreSQL 18")
        self._poll(
            "survivor streaming and active physical slot after PVC rebuild",
            self._primary_health_once,
            timeout=SOURCE_TIMEOUT,
        )
        if set(self._source_business_rows()) != {"original", "latest-only"}:
            raise RuntimeError("Source business rows changed before rebuild validation")

        # A new committed row forces fresh receive/replay progress and also proves
        # that the survivor still archives after the replacement member joins.
        self._sql(
            survivor,
            "INSERT INTO walg_e2e_business (id) VALUES ('pvc-rebuilt')",
            database="e2e",
        )
        self._archive_source_wal()
        current_lsn_text = self._sql(survivor, "SELECT pg_current_wal_lsn()")
        current_lsn = self._parse_lsn(current_lsn_text)
        self._poll(
            "rebuilt replica receive/replay LSN catch-up after a new commit",
            lambda: self._replica_caught_up(current_lsn),
            timeout=SOURCE_TIMEOUT,
        )
        expected_rows = {"original", "latest-only", "pvc-rebuilt"}
        for pod in (survivor, target):
            rows = self._sql(
                pod,
                "SELECT id FROM walg_e2e_business ORDER BY id",
                database="e2e",
            ).splitlines()
            if len(rows) != len(expected_rows) or set(rows) != expected_rows:
                raise RuntimeError("Rebuilt replica or survivor business data is incomplete")

        after = self._source_guard_state()
        for key in ("statefulset_uid", "dcs", "pgdata"):
            if after[key] != before[key]:
                raise RuntimeError(f"Surviving source {key} identity changed during PVC rebuild")
        after_pvcs = dict(after["pvc"])
        if after_pvcs.get(survivor_claim) != before_pvcs.get(survivor_claim):
            raise RuntimeError("Surviving primary PVC identity changed during replica rebuild")
        if after_pvcs.get(target_claim) != new_pvc_uid:
            raise RuntimeError("Replacement PVC identity does not match the new owned claim")
        self._poll(
            "final source archive, streaming and slot health",
            self._primary_health_once,
            timeout=SOURCE_TIMEOUT,
        )
        self.replica_rebuild_evidence.update(
            new_pod_uid=new_pod_uid,
            new_pvc_uid=new_pvc_uid,
            pg_version=pg_version.strip(),
            catch_up_lsn=current_lsn_text,
            business_rows=sorted(expected_rows),
        )
        self._replica_rebuild_complete = True

    def _run_scenario(self, name: str, method: Callable, *args):
        if name in self.scenario_durations:
            raise RuntimeError(f"E2E scenario was already attempted: {name}")
        started = time.monotonic()
        try:
            result = method(*args)
        except Exception:
            self.scenario_durations[name] = time.monotonic() - started
            raise
        self.scenario_durations[name] = time.monotonic() - started
        return result

    def _evidence_document(self) -> dict[str, object]:
        latest = self._post_restore_backups.get(self.config.latest_namespace)
        pitr = self._post_restore_backups.get(self.config.pitr_namespace)
        if (
            self._source_backup is None
            or latest is None
            or pitr is None
            or self._restore_timeline_target is None
            or not self._replica_rebuild_complete
        ):
            raise RuntimeError("Complete backup, restore, PITR and PVC evidence is required")
        return {
            "scenario_durations": {
                name: round(duration, 3)
                for name, duration in self.scenario_durations.items()
            },
            "resolved_versions": dict(sorted(self.resolved_versions.items())),
            "image_versions": dict(sorted(self.image_versions.items())),
            "backup_names": {
                "source": self._source_backup.name,
                "latest": latest.name,
                "pitr": pitr.name,
            },
            "pitr_target_time": self._restore_timeline_target.isoformat(),
            "replica_rebuild": self.replica_rebuild_evidence,
        }

    def run(self) -> None:
        """Run every recovery scenario in order; main owns diagnostics/cleanup."""

        self._run_scenario("preflight", self.preflight)
        self._run_scenario("build_and_load_image", self.build_and_load_image)
        self._run_scenario("create_cluster_and_storage", self.create_cluster_and_storage)
        self._run_scenario("install_source_cluster", self.install_source_cluster)
        self._run_scenario("seed_and_verify_source", self.seed_and_verify_source)
        source_backup = self._run_scenario("run_source_backup", self.run_source_backup)
        if not isinstance(source_backup, BackupEvidence):
            raise RuntimeError("Source backup scenario did not return BackupEvidence")
        self._source_backup = source_backup
        target = self._run_scenario(
            "prepare_restore_timeline", self.prepare_restore_timeline
        )
        if not isinstance(target, datetime):
            raise RuntimeError("Restore timeline did not return a database target timestamp")
        self._restore_timeline_target = target
        self._run_scenario("restore_latest", self.restore_latest, target)
        self._run_scenario("restore_pitr", self.restore_pitr, target)
        self._run_scenario("rebuild_replica_pvc", self.rebuild_replica_pvc)
        evidence = _sanitize(
            json.dumps(self._evidence_document(), sort_keys=True, separators=(",", ":")),
            self.sensitive_values,
        )
        print(f"kind WAL-G E2E evidence: {evidence}", flush=True)

    def diagnostics(self) -> str:
        """Return bounded, redacted diagnostics for owned disposable resources only."""

        if not self._cluster_created or "kubectl" not in self._tools:
            return ""
        commands: list[tuple[str, list[str]]] = [
            (
                "kind nodes",
                [
                    self._tools["kind"],
                    "get",
                    "nodes",
                    "--name",
                    self.config.cluster_name,
                ],
            )
        ]
        namespaces = (
            self.config.source_namespace,
            self.config.latest_namespace,
            self.config.pitr_namespace,
            self.config.storage_namespace,
        )
        for namespace in namespaces:
            commands.extend(
                [
                    (
                        f"pods and jobs in {namespace}",
                        [
                            self._tools["kubectl"],
                            "get",
                            "pods,jobs",
                            "--namespace",
                            namespace,
                            "--output",
                            "wide",
                        ],
                    ),
                    (
                        f"events in {namespace}",
                        [
                            self._tools["kubectl"],
                            "get",
                            "events",
                            "--namespace",
                            namespace,
                            "--sort-by=.lastTimestamp",
                        ],
                    ),
                ]
            )
            try:
                pods = self._run(
                    [
                        self._tools["kubectl"],
                        "get",
                        "pods",
                        "--namespace",
                        namespace,
                        "--output",
                        'jsonpath={range .items[*]}{.metadata.name}{"\\n"}{end}',
                    ]
                ).stdout.splitlines()
            except Exception as error:  # Diagnostics must not hide the test failure.
                pods = []
                commands.append((f"pod listing failed in {namespace}", []))
                commands.append((str(error), []))
            patroni_probe_added = False
            for pod in pods[:4]:
                if re.fullmatch(r"[a-z0-9][a-z0-9.-]*", pod):
                    commands.append(
                        (
                            f"describe owned Pod {pod} in {namespace}",
                            [
                                self._tools["kubectl"],
                                "describe",
                                "pod",
                                pod,
                                "--namespace",
                                namespace,
                            ],
                        )
                    )
                    if (
                        not patroni_probe_added
                        and re.fullmatch(r"drycc-database-\d+", pod)
                    ):
                        commands.append(
                            (
                                f"Patroni JSON topology from {pod} in {namespace}",
                                [
                                    self._tools["kubectl"],
                                    "exec",
                                    pod,
                                    "--namespace",
                                    namespace,
                                    "--container",
                                    "drycc-database",
                                    "--",
                                    "init-stack",
                                    "patronictl",
                                    "list",
                                    "drycc-database",
                                    "--format",
                                    "json",
                                ],
                            )
                        )
                        patroni_probe_added = True
                    commands.append(
                        (
                            f"recent logs for {pod} in {namespace}",
                            [
                                self._tools["kubectl"],
                                "logs",
                                pod,
                                "--namespace",
                                namespace,
                                "--all-containers=true",
                                "--tail=80",
                                "--since=15m",
                            ],
                        )
                    )
                    if "pg-upgrade" in pod:
                        for container in ("prepare-old", "upgrade"):
                            commands.append(
                                (
                                    f"{container} logs for {pod} in {namespace}",
                                    [
                                        self._tools["kubectl"],
                                        "logs",
                                        pod,
                                        "--namespace",
                                        namespace,
                                        "--container",
                                        container,
                                        "--tail=200",
                                    ],
                                )
                            )

        sections: list[str] = []
        remaining = DIAGNOSTIC_TOTAL_LIMIT
        for title, command in commands:
            if remaining <= 0:
                break
            if not command:
                output = title
                title = "diagnostic command error"
            else:
                try:
                    completed = self._run(command)
                    output = completed.stdout + completed.stderr
                except Exception as error:  # Keep collecting other bounded evidence.
                    output = _exception_text(error, self.sensitive_values)
            section = _diagnostic_section(
                f"--- {title} ---\n{output}",
                self.sensitive_values,
                min(DIAGNOSTIC_COMMAND_LIMIT, remaining),
            )
            sections.append(section)
            remaining -= len(section)
        return _truncate("\n".join(sections), DIAGNOSTIC_TOTAL_LIMIT)

    def cleanup(self) -> None:
        """Best-effort deletion of only resources created by this exact run."""

        if self._cluster_created and "kind" in self._tools:
            try:
                self._run(
                    [
                        self._tools["kind"],
                        "delete",
                        "cluster",
                        "--name",
                        self.config.cluster_name,
                    ],
                    timeout=CLEANUP_TIMEOUT,
                )
                self._cluster_created = False
            except Exception as error:
                print(
                    _diagnostic_section(
                        "Owned kind cluster cleanup failed: "
                        + _exception_text(error, self.sensitive_values),
                        self.sensitive_values,
                    ),
                    file=sys.stderr,
                )

        if self._owns_work_directory:
            try:
                path = self.config.work_directory
                if path.is_symlink():
                    path.unlink()
                elif path.exists():
                    shutil.rmtree(path)
                self._owns_work_directory = False
            except OSError as error:
                print(
                    _diagnostic_section(
                        f"Owned temporary cleanup failed: {error}",
                        self.sensitive_values,
                    ),
                    file=sys.stderr,
                )


def main() -> int:
    harness: E2EHarness | None = None
    sensitive_values = _sensitive_environment_values(os.environ)
    failure_message: str | None = None
    diagnostic_details = ""
    exit_code = 0
    try:
        config = RunConfig.from_env(os.environ, Path.cwd(), os.getpid())
        harness = E2EHarness(config)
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
            output = _diagnostic_section(
                f"kind WAL-G E2E failed: {failure_message}\n",
                sensitive_values,
                DIAGNOSTIC_TOTAL_LIMIT,
            )
            sys.stderr.write(output)
        elif cleanup_details:
            sys.stderr.write(
                _diagnostic_section(
                    cleanup_details, sensitive_values, DIAGNOSTIC_TOTAL_LIMIT
                )
            )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
