# kind WAL-G E2E Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add an amd64 Woodpecker/kind/Podman E2E gate that builds the current image and proves real WAL-G base backup, isolated latest restore, named-backup PITR and non-leader PVC rebuild before publication.

**Architecture:** A standalone Python 3 standard-library harness owns external commands, unique resources, bounded polling, business-data assertions, sanitized diagnostics and cleanup. A new `e2e-linux` workflow runs that harness on the exec runner; publication depends on both `test-linux` and `e2e-linux`.

**Tech Stack:** Python 3 standard library, Podman, kind with `KIND_EXPERIMENTAL_PROVIDER=podman`, kubectl, Helm, Woodpecker exec workflows, PostgreSQL 18.6, Patroni 4.1.5, WAL-G 3.0.11, pinned in-cluster S3-compatible server/client images.

**Spec:** `docs/specs/2026-12-04-kind-wal-g-e2e-design.md`

## Global Constraints

- Use Podman only. Set `KIND_EXPERIMENTAL_PROVIDER=podman`; never invoke Docker.
- Build the current commit with the required CI `CODENAME`; use a unique immutable E2E tag, `podman save --format docker-archive`, and `kind load image-archive`. Only the specific ctr `no unpack platforms defined` unpacker failure may fall back to streaming that archive to local `ctr` import on the owned node, followed by exact-image `crictl images` verification. Never publish or test a pre-existing mutable `canary` image.
- Keep production defaults unchanged: persistence default, `canary`, `imagePullPolicy: Always`, chart metadata, release triggers and multi-architecture policy are not modified. E2E-only Helm values may select the loaded image and `IfNotPresent`.
- Run E2E only on linux/amd64. Keep existing arm64 unit/style/build coverage. Publication depends on both `test-linux` and `e2e-linux`.
- Preflight `kind`, `kubectl`, `helm`, `podman`, `CODENAME` and `DEV_REGISTRY` before creating resources. A host-provided kind is authoritative and used as-is for any valid version; if kind is absent, download the latest release matching the storage E2E environment into the run's temporary directory; never modify host tools. Use kind's default node image and record the actual kind version plus the node image of the owned control-plane container.
- Use unique commit/PID-derived names and ownership checks. Delete only the kind cluster and temporary files created by the current run. No blanket cluster/container/namespace cleanup.
- After the database image is loaded, host-pull the exact pinned S3 server/client `repository:tag@sha256:digest` references, inspect and record each host config image ID, explicitly tag that pulled image as `repository:tag`, and save/load distinct run-owned tag-based docker archives with the same kind-load/narrow-ctr fallback. Before storage creation, require `crictl inspecti --output json repository:tag` to contain the exact repoTag and a `status.id` equal to the host config image ID after normalizing only the optional `sha256:` prefix. The host pull enforces the original manifest digest; Docker archive import does not preserve that original repoDigest and can generate a different local one. Set RustFS and AWS CLI Jobs to the exact tag, never `latest`, with `IfNotPresent`; kind nodes must not need an external registry for these dependencies. Use generated test-only credentials and explicitly create the bucket. Do not restore `create_bucket` or add application/superuser credentials to the backup CronJob.
- Use separate new namespaces and empty DCS instances for source, latest restore and PITR. Source/target prefixes must differ and be canonical. Never restore into source DCS/PVC/PGDATA or write target archives to the source prefix.
- Real assertions require Patroni roles, business data, WAL replay/archiving, streaming, receive/replay LSNs and replication slots. Pod readiness or PG_VERSION alone is not recovery success.
- PITR uses the recorded specific source `backupName`, never `LATEST`, and a timezone-aware database timestamp strictly after that backup's `finish_time` and before the simulated deletion.
- After both restore scenarios, disable restore mode with the same target prefix, unsuspend the CronJob and create a verified new target-prefix base backup.
- PVC loss targets only a confirmed non-leader highest-ordinal member after its Pod is gone. If necessary, first fail over using a healthy candidate whose LSN/lag has been checked. Never delete the current leader or surviving member PVC.
- No primary-disk-loss, forced basebackup fallback, storage-outage, conditional-write/duplicate-conflict, `backup_reservations/` or production performance test is added in this plan.
- Any failed command/assertion/timeout/non-OK WAL result fails the run. Diagnostics must redact Secrets, environment values and password markers.
- Until the real harness runs successfully in Woodpecker or on a compatible local host with valid `CODENAME`, report it as implemented but not runtime-verified. Static/fake tests are not E2E evidence.

## Review Focus

- Missing tools or credentials must fail before cluster/image mutation — Task 1 `test_missing_required_input_has_no_side_effects`.
- Overlapping workflows and injected failures must clean only their own resources — Task 1 `test_unique_names_and_owned_cleanup` and `test_failure_cleanup_is_nonzero_and_sanitized`.
- A stale/mutable image must never satisfy the test — Task 2 `test_exact_image_build_load_and_chart_identity`.
- WAL timing or an incorrect restore target must produce the wrong business rows and fail — Task 3 `test_restore_timeline_and_named_pitr_contract` plus real latest/PITR comparisons.
- PVC selection must never delete a leader or a volume whose Pod still exists — Task 4 `test_replica_pvc_selection_guards` and the real rebuild scenario.
- Logs and diagnostics must not expose test credentials — Task 1 sanitizer unit tests and Task 4 real failure-diagnostics review.

---

### Task 1: Add the E2E Entry Point, CI Gate and Safe Lifecycle

**Files:**
- Create: `tests/kind_e2e.py`
- Create: `tests/test_kind_e2e.py`
- Create: `.woodpecker/e2e-linux.yml`
- Modify: `.woodpecker/build-linux.yml`
- Modify: `Makefile`
- Modify: `README.md`

**Interfaces:**
- Consumes: existing `make podman-build`, CI `CODENAME`/`DEV_REGISTRY`, existing push/tag/cron events.
- Produces: `CommandRunner.run(args: list[str], *, env: dict[str, str] | None = None, timeout: int) -> subprocess.CompletedProcess[str]`; `RunConfig.from_env(environ, cwd, pid) -> RunConfig`; `E2EHarness.preflight() -> None`; `E2EHarness.cleanup() -> None`; `main() -> int`; Make target `test-e2e`.

- [ ] **Step 1: Write failing CI and lifecycle tests**

In `tests/test_kind_e2e.py`, parse the Woodpecker YAML and assert:
- `e2e-linux` is linux/amd64 `type: exec`, runs `make test-e2e` on push/tag/cron, receives only `CODENAME` and `DEV_REGISTRY` secrets, and depends on `test-linux`;
- `build-linux` depends on both `test-linux` and `e2e-linux`;
- `Makefile` exposes `test-e2e` without adding it to the existing multi-architecture `test` target.

Add executable harness tests for missing `CODENAME`, missing `DEV_REGISTRY`, missing kubectl/Helm/Podman and absent kind. Assert all fail nonzero before `kind create`, `podman build` or `make podman-build`. Test latest kind installation is scoped to the run's temporary `bin/` when absent, and that a different valid host kind version is accepted and recorded.

Add tests that two configs with different commit/PID inputs produce different cluster/image/namespace/archive names; injected command failure returns nonzero, emits no configured secret marker, and cleanup deletes only the owned cluster and owned temporary directory. Include a pre-existing-cluster refusal case.

- [ ] **Step 2: Run tests to verify RED**

Run: `python3 -m unittest tests.test_kind_e2e -v`

Expected: FAIL because the module, workflow and Make target do not exist.

- [ ] **Step 3: Implement the lifecycle skeleton and CI contract**

Implement `CommandRunner` with text output, explicit environment, timeouts and nonzero exception propagation. Implement immutable `RunConfig` containing run ID, owned kind cluster name, unique image tag, source/latest/PITR/storage namespaces, work directory and required image coordinates. Validate required environment before constructing external resources.

Implement `E2EHarness.preflight()` with tool/version checks, latest-kind bootstrap only when host kind is absent, and rootless/Podman capability diagnostics. Implement `cleanup()` and sanitized bounded failure diagnostics. Implement `main()` with exception-to-nonzero behavior and unconditional owned-resource cleanup. Leave scenario methods as explicit later-task interfaces rather than fake successful stubs.

Add the workflow, publication dependency, Make target and README local invocation/prerequisites. Do not run publication or install host packages.

- [ ] **Step 4: Run focused tests to verify GREEN**

Run: `python3 -m unittest tests.test_kind_e2e -v`

Expected: all lifecycle/CI tests PASS; no real cluster is created by unit tests.

- [ ] **Step 5: Commit**

```bash
git add tests/kind_e2e.py tests/test_kind_e2e.py .woodpecker/e2e-linux.yml .woodpecker/build-linux.yml Makefile README.md
git commit -m "test: add kind E2E lifecycle and CI gate"
```

### Task 2: Build the Real Image and Prove Source Backup

**Files:**
- Modify: `tests/kind_e2e.py`
- Modify: `tests/test_kind_e2e.py`

**Interfaces:**
- Consumes: Task 1 `CommandRunner`, `RunConfig`, `E2EHarness.preflight()` and cleanup.
- Produces: `build_and_load_image() -> str` (exact image reference); `create_cluster_and_storage() -> None`; `install_source_cluster() -> None`; `seed_and_verify_source() -> None`; `run_source_backup() -> BackupEvidence`; `BackupEvidence(name: str, finish_time: datetime, wal_json: dict)`.

- [ ] **Step 1: Write failing command/data-contract tests**

Add fake-external-process tests for the exact unique build tag, Podman archive save, kind archive load and chart image override. Cover exact archive stdin bytes and the narrow `ctr --local` fallback, refusal for unrelated kind load failures, fatal fallback failures (including oversized byte stdout/stderr from `TimeoutExpired` with raw/escaped secret redaction and existing output bounds), and exact-image `crictl images` evidence after either load path. Cover ordered host pull/inspect/tag/save/load/CRI verification for both exact S3 references, tag-based unique archives, exact-tag `IfNotPresent` storage/server/client manifests, matching host/CRI config image IDs with only `sha256:` prefix normalization, and rejection of missing/mismatched IDs or tags before storage. Include a generated non-upstream import repoDigest in successful CRI fixtures to prove it is not treated as the original manifest digest. Assert chart values use `IfNotPresent` only for E2E, source replicas `2`, persistence enabled, external storage with `storage.enabled=false`, and an explicitly discovered Pod CIDR. Assert a stale `canary` reference fails.

Add tests for malformed image versions, S3 readiness failure, missing bucket, backup Job failure, wrong PostgreSQL numeric major, missing new backup, non-OK integrity/timeline JSON and archiver non-progress. Each must raise/nonzero and must not advance to restore.

- [ ] **Step 2: Run tests to verify RED**

Run: `python3 -m unittest tests.test_kind_e2e -v`

Expected: FAIL because build/cluster/storage/source/backup methods are unimplemented.

- [ ] **Step 3: Implement image, cluster, storage and source deployment**

Build via the existing Make/Podman interface after preflight, inspect actual PostgreSQL 18.6, Patroni 4.1.5 and WAL-G 3.0.11 versions, save the archive, and create a unique kind cluster using the host/installed kind and its default node image. Try `kind load image-archive` first; only for the captured ctr `no unpack platforms defined` unpacker failure, stream the archive to `podman exec --interactive <owned-cluster>-control-plane ctr --namespace=k8s.io images import --digests --local --snapshotter=fuse-overlayfs -`. Verify the exact repository:tag with `crictl images` on that owned node after either path. Record the resolved kind version and the node image read from the owned control-plane container.

Before storage creation, host-pull both exact S3 dependency references, inspect and record their host config image IDs, explicitly tag the pulled images with their exact `repository:tag` names, and save/load separate tag-based archives through the shared narrow-fallback loader. Require `crictl inspecti --output json repository:tag` to report each exact repoTag and a CRI `status.id` equal to the host config image ID after normalizing only the `sha256:` prefix. Keep the original manifest-digest check at host pull; never claim the Docker archive preserves the original repoDigest. Deploy the exact-tag S3 server/client resources with `IfNotPresent`, test-only generated credentials and explicit bucket creation. Discover the kind Pod CIDR from Kubernetes. Install the actual chart with the exact loaded image, two members, small PVCs, explicit test database/replicator/application credentials, external S3 values and default WAL-G enabled.

Implement bounded polling for one primary and one streaming replica. Verify SCRAM application login, replicator `pg_read_all_settings`, Patroni roles/recovery, receive/replay LSNs, replication slots and archive configuration. Never print generated credentials.

- [ ] **Step 4: Implement the real source backup oracle**

Create a dedicated business table and original committed row. Trigger one Job from `drycc-database-cronjob-backup`, wait for its actual success and reject overlapping Jobs. Parse real `backup-list --detail --json`, `wal-show --detailed-json` and `wal-verify integrity timeline --json`; require a previously unseen completed backup, numeric PostgreSQL major 18 and both semantic statuses `OK`. Force a WAL switch and require archiver progress. Return `BackupEvidence` for Task 3.

- [ ] **Step 5: Run focused tests to verify GREEN**

Run: `python3 -m unittest tests.test_kind_e2e -v`

Expected: all command-contract/failure tests PASS. Label them as orchestration tests, not real E2E.

- [ ] **Step 6: Commit**

```bash
git add tests/kind_e2e.py tests/test_kind_e2e.py
git commit -m "test: add kind WAL-G source backup scenario"
```

### Task 3: Add Isolated Latest Restore and Named-Backup PITR

**Files:**
- Modify: `tests/kind_e2e.py`
- Modify: `tests/test_kind_e2e.py`

**Interfaces:**
- Consumes: Task 2 source cluster, business table and `BackupEvidence`.
- Produces: `prepare_restore_timeline() -> datetime`; `restore_latest(target_time: datetime) -> None`; `restore_pitr(target_time: datetime) -> None`; `verify_restored_cluster(namespace, expected_rows, forbidden_rows, backup_name, target_time) -> None`; `complete_post_restore_backup(namespace) -> None`.

- [ ] **Step 1: Write failing timeline and restore-contract tests**

Test the exact sequence `base backup -> pitr-kept commit + archived WAL -> timezone-aware target -> accidental delete + latest-only + archived WAL`. Reject target times at/before `BackupEvidence.finish_time`, missing timezone, PITR `LATEST`, source==target, trailing-slash prefixes and non-empty/existing target DCS detection failures.

Test latest expected/forbidden rows (`original` and `latest-only` present; `pitr-kept` absent) versus PITR rows (`original` and `pitr-kept` present; `latest-only` absent). Test that restore-mode CronJob suspension, post-restore disable with unchanged target prefix, unsuspension and a fresh target-prefix backup are mandatory. Any failed data/replay/streaming/slot/source-preservation assertion fails before acceptance.

- [ ] **Step 2: Run tests to verify RED**

Run: `python3 -m unittest tests.test_kind_e2e -v`

Expected: FAIL because restore timeline/scenarios are unimplemented.

- [ ] **Step 3: Implement latest isolated restore**

Create and archive the `pitr-kept` transaction, record the database target timestamp, then commit/archive the deletion and `latest-only` transaction. Install into the unique latest namespace with `LATEST`, empty target time and distinct canonical source/target prefixes. Verify custom bootstrap without initdb fallback, business rows, Patroni/recovery/replay/streaming/slots, source preservation and target-only archive writes.

Run `complete_post_restore_backup`: disable restore using the same target prefix, verify CronJob unsuspension, trigger one new backup and require its completion plus semantic WAL `OK` evidence in the target repository.

- [ ] **Step 4: Implement named-backup PITR**

Install into a separate new PITR namespace/empty DCS using Task 2's exact backup name and Task 3's target time. Require target > selected finish_time and no `LATEST`. Verify the PITR-specific rows and all recovery/source/target safety checks, then run the same post-restore new-prefix backup gate.

- [ ] **Step 5: Run focused tests to verify GREEN**

Run: `python3 -m unittest tests.test_kind_e2e -v`

Expected: all timeline/restore contract tests PASS; real execution remains a separate final gate.

- [ ] **Step 6: Commit**

```bash
git add tests/kind_e2e.py tests/test_kind_e2e.py
git commit -m "test: add kind restore and PITR scenarios"
```

### Task 4: Add Replica PVC Rebuild and Final E2E Verification

**Files:**
- Modify: `tests/kind_e2e.py`
- Modify: `tests/test_kind_e2e.py`
- Modify: `README.md`
- Modify: `docs/wal-g-backup-restore.md`

**Interfaces:**
- Consumes: all previous scenario methods and live source topology.
- Produces: `rebuild_replica_pvc() -> None`; complete `E2EHarness.run()` sequence; documented `make test-e2e` evidence boundary.

- [ ] **Step 1: Write failing PVC-selection and full-sequence tests**

Test leader refusal, highest-ordinal selection, candidate LSN/lag check before any needed failover, waiting for Pod deletion before PVC deletion, exact single-PVC ownership and scale restoration. Inject WAL-G rebuild failure, missing PG_VERSION, non-streaming result, missing slots and unchanged receive/replay LSN; all must fail.

Test the complete run order: preflight → build/load → cluster/storage/source → source backup → latest restore + new-prefix backup → PITR + new-prefix backup → replica PVC rebuild → cleanup. Verify failure at every stage exits nonzero and executes only owned cleanup.

- [ ] **Step 2: Run tests to verify RED**

Run: `python3 -m unittest tests.test_kind_e2e -v`

Expected: FAIL because PVC rebuild and complete orchestration are unimplemented.

- [ ] **Step 3: Implement safe PVC rebuild and complete orchestration**

Re-read source topology. If the highest-ordinal member leads, check the other candidate's receive/replay LSN and lag before Patroni failover. Scale down exactly that non-leader member, wait for Pod absence, delete only its PVC, scale back to two, and require WAL-G method evidence plus nonempty PG_VERSION, replica role, streaming, LSN catch-up, slots and business data. Confirm the surviving primary/PVC and source archiving remain healthy.

Connect all scenario methods in `E2EHarness.run()` and record scenario durations/image versions/backup names/target timestamps without secrets. Update README/runbook with the exact E2E coverage, command and remaining unexecuted failure-injection/production-performance boundaries.

- [ ] **Step 4: Run all local automated checks**

Run:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
bash -n rootfs/entrypoint.sh rootfs/usr/share/scripts/backup.sh rootfs/usr/share/scripts/patroni/post_init.sh rootfs/usr/share/scripts/wal-g/*.sh
make test-style DEV_REGISTRY=registry.drycc.cc
PYTHONDONTWRITEBYTECODE=1 python3 tests/chart_helpers.py lint
```

Expected: all PASS; record pre-existing chart metadata notices separately. Parse/lint Woodpecker YAML and verify workflow dependency names with the focused tests.

- [ ] **Step 5: Execute the real kind E2E when prerequisites exist**

Run in Woodpecker through `e2e-linux`, or locally with valid inputs:

```bash
CODENAME=<valid-codename> DEV_REGISTRY=<registry> make test-e2e
```

Expected: the exact image versions, real source backup, latest restore, PITR business comparison, both post-restore backups and PVC rebuild all pass; kind and temporary resources are cleaned. If no valid CODENAME/compatible host or actual Woodpecker run is available, record the precise blocker and leave real E2E unchecked. Do not push solely to obtain evidence.

- [ ] **Step 6: Review final scope and commit**

Run: `git diff --check main...HEAD && git status --short`

Expected: no whitespace errors or unintended files. Separate orchestration/static evidence from real E2E evidence in the task report.

```bash
git add tests/kind_e2e.py tests/test_kind_e2e.py README.md docs/wal-g-backup-restore.md
git commit -m "test: add kind replica recovery and final verification"
```
