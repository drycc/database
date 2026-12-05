# kind WAL-G E2E design

Date: 2026-12-04

## Intent

Add a Woodpecker E2E gate that runs the actual database image and Helm chart in a disposable kind cluster. The existing unit tests and standalone PostgreSQL checks do not prove that the integrated PostgreSQL 18.6 / Patroni 4.1.5 / WAL-G 3.0.11 stack can back up and recover through S3-compatible storage. The E2E test closes the core backup/restore evidence gap before publication without publishing a test image first.

The user approved the recommended core scope: real base backup, isolated latest restore, PITR with business-data comparison, and replica PVC loss/rebuild. Broader destructive failure injection remains separate work.

## Goals

1. Build the current commit's image with the CI-provided `CODENAME`, load that exact image into kind, and never use a previously published `canary` image as E2E evidence.
2. Run on the existing Woodpecker exec runner with Podman, kubectl and Helm. Use kind with the Podman provider.
3. Deploy an ephemeral S3-compatible service and pre-create its bucket explicitly; the database backup path must not create buckets.
4. Deploy a real Patroni cluster through `charts/database`, with persistent PVCs and an explicit backup-Job replication CIDR.
5. Prove continuous WAL archiving and a completed remote base backup, including semantic `wal-verify` success and completion/retention behavior observable from the backup Job.
6. Prove isolated latest restore and named-backup PITR into separate new namespaces with empty DCS instances and distinct source/target prefixes.
7. Compare known business records at latest and PITR targets, not merely Pod readiness or downloaded files.
8. Delete and recreate one non-leader member's PVC and prove WAL-G replica recovery, streaming, receive/replay LSNs and replication slots.
9. Make publication depend on both the existing unit/style workflow and this E2E workflow.
10. Use unique names and reliable diagnostics/cleanup so overlapping exec workflows cannot delete each other's resources.

## Non-goals and anti-goals

- No primary-disk-loss injection, forced basebackup fallback, object-storage outage, conditional-write/duplicate-backup conflict, `backup_reservations/` lifecycle test, or performance tuning in this first E2E gate. These remain explicit production-validation gates.
- No modification of the default persistence value, default `canary`/`imagePullPolicy: Always` policy, chart metadata, release triggers, or multi-architecture publication policy.
- No application or superuser password added to the backup CronJob.
- No restore into the source namespace/DCS/PVC, no source-prefix writes by a restore target, and no deletion of production or pre-existing user resources.
- No test success based only on Helm rendering, container start, file existence, or fake WAL-G output.
- No Docker command or Docker-provider dependency.
- No fixed cluster/container names, orphaned test resources after completion, or secret-bearing CI logs.

## Constraints and existing environment

- `.woodpecker/test-linux.yml` currently runs `make test` on linux/amd64 and linux/arm64. `.woodpecker/build-linux.yml` publishes after `test-linux`.
- Exec workflows use host binaries; `image: bash` does not isolate or supply tools. Checked-in provisioning includes Podman, kubectl and Helm but does not prove kind installation.
- The user states that Woodpecker provides kind. A host-provided `kind` is authoritative and used as-is for any valid version; its parsed version is recorded. The test must still check `kind`, `kubectl`, `helm`, `podman`, and required inputs before creating resources. If kind is absent, download the latest kind release matching the storage E2E environment into the per-run temporary directory rather than modifying the host. The cluster uses kind's default node image; record the actual kind version and the node image of the owned control-plane container.
- `KIND_EXPERIMENTAL_PROVIDER=podman` selects the supported kind Podman provider. Rootless/cgroup prerequisites must produce a clear preflight failure.
- Build the image with the existing Make/Podman interface and a unique immutable E2E tag. Export with `podman save --format docker-archive`, then try `kind load image-archive` so no registry push is required. Only its specific ctr `no unpack platforms defined` unpacker failure may use the local-import fallback below; after either load path, `crictl images` on the owned node must show the exact repository:tag.
- The chart's production image defaults remain unchanged; only the E2E Helm values select the unique loaded image and `IfNotPresent` pull policy.
- MinIO (or a specifically justified S3-compatible equivalent selected during implementation) runs only inside the disposable kind cluster. Pin the server/client images and create the bucket with an explicit client Job. Do not restore the removed `create_bucket` script.
- After loading the database image and before creating storage resources, host Podman pulls each pinned S3 server/client `repository:tag@sha256:digest`, inspects the pulled host image's config image ID (`.Id`), explicitly tags that exact image as `repository:tag`, and saves a distinct run-owned docker archive by that tag before loading it through the same kind-load/narrow-ctr-fallback path. Docker archive import preserves the explicit tag but does **not** preserve the original upstream repoDigest; an imported repoDigest can instead be generated locally. The original manifest digest is therefore enforced at the host pull. After either load path, `crictl inspecti --output json repository:tag` must succeed, its `repoTags` must contain the exact tag, and its `status.id` must equal the host config image ID after removing only an optional `sha256:` prefix from each. RustFS and every AWS CLI Job use that exact `repository:tag` (never `latest`) with `imagePullPolicy: IfNotPresent`; the kind node never needs external registry access for these dependencies, although the host still needs access to pull them.
- Source, latest-restore and PITR namespaces share only the test bucket and source repository credentials. Their WAL-G prefixes differ by namespace and are explicitly checked.
- Real E2E execution requires the CI `CODENAME`. If run locally without it, the harness must fail before cluster creation and report that requirement. A successful implementation/unit test run without E2E execution is not E2E evidence.

## Approaches considered

### 1. Separate amd64 E2E workflow gating publication — selected

Add `.woodpecker/e2e-linux.yml` on linux/amd64 and make `build-linux` depend on both `test-linux` and `e2e-linux`.

Advantages: independent logs and ownership, no matrix-step ambiguity, existing unit/style jobs remain unchanged, and both architectures wait for the core E2E result before publication. Cost: one additional workflow and duplicate CI secret wiring.

### 2. Additional amd64-only step inside `test-linux`

This would preserve the existing publication dependency. It is smaller, but mixes unit/style and long cluster diagnostics in one workflow and relies on matrix step conditions. It was not selected because failure reporting and resource ownership are clearer in a separate workflow.

### 3. Publish first and test the published canary image

This simplifies image availability but publishes code before recovery evidence exists and can accidentally test a mutable image from another commit. It contradicts the purpose of a pre-publication gate and was rejected.

## Test architecture

### 1. Entry point and lifecycle

Add a standalone Python 3 standard-library harness, invoked by a dedicated `make test-e2e` target. Its filename must not match default unit-test discovery. The harness owns all external commands, polling, assertions, diagnostics and cleanup.

Use a per-run identifier derived from the commit and process ID. Derive unique kind cluster, archive, namespace, Job and temporary-path names. Refuse to use a pre-existing cluster with the same name.

An `EXIT`/exception cleanup path must, in order:

1. Collect sanitized cluster, Pod, Patroni, Job and recent log diagnostics on failure without printing Secret values or password markers.
2. Delete only the kind cluster created by this run.
3. Remove only this run's archive, values files, downloaded tools and temporary directories.

Never use a blanket `kind delete clusters`, broad `podman rm`, namespace prefix deletion, or cleanup by resources that predate the run.

### 2. Build and load the exact image

1. Verify `CODENAME`, `DEV_REGISTRY`, required tools and non-production environment.
2. Build with Podman through the existing Make interface, using a unique E2E version/tag.
3. Inspect the local image and record actual `postgres --version`, `patroni --version`, and `wal-g --version`; require 18.6, 4.1.5 and 3.0.11 respectively.
4. Save a single-platform docker-compatible archive and try `kind load image-archive` on the named kind cluster. If its captured error contains the ctr `no unpack platforms defined` unpacker failure, stream the same archive as stdin to `podman exec --interactive <owned-cluster>-control-plane ctr --namespace=k8s.io images import --digests --local --snapshotter=fuse-overlayfs -`; never use this fallback for unrelated load failures. After normal load or fallback, run `crictl images` on that same owned control-plane node and require the exact repository:tag.
5. Install with that exact registry/org/tag and `IfNotPresent`; assert every database/backup Pod uses the expected image.

### 3. Storage and source cluster

1. Create the kind cluster with kind's default node image and wait for readiness, then record the node image from the owned control-plane container.
2. On the host, pull the exact digest-pinned S3 server/client images, inspect their config image IDs, explicitly apply their exact `repository:tag` names, and save/load separate run-owned tag-based archives with the existing narrow fallback. Require exact-tag `crictl inspecti` evidence and CRI/host config-ID equality; do not require the original repoDigest after import because the archive format does not preserve it. Any failure stops before storage creation.
3. Deploy the exact-tag S3 server/client resources in a unique storage namespace with `IfNotPresent`. Use generated test-only credentials and an emptyDir-backed server because the whole cluster is disposable.
4. Wait for S3 readiness and explicitly create the test bucket. Verify an empty repository before the source deployment.
5. Discover the kind Pod CIDR from Kubernetes rather than assuming a fixed subnet; set `walG.replicationCidr` accordingly.
6. Install the source release in a new namespace with:
   - two database members;
   - `persistence.enabled=true` and a small PVC size;
   - external storage values pointing to the in-cluster S3 service;
   - `storage.enabled=false` so no platform storage deployment is assumed;
   - explicit test superuser/replicator/application credentials;
   - a small application database and `uuid-ossp` where useful;
   - default WAL-G enabled and CronJob restore mode disabled.
7. Wait for one primary and one streaming replica. Verify Patroni roles, `pg_is_in_recovery`, receive/replay LSNs, replication slots, archiver settings, the replicator's built-in privilege, and application SCRAM login.
8. Create a dedicated business table with known rows and commit timestamps. Do not use Catalog-only checks as business-data evidence.

### 4. Real base backup and WAL verification

1. Trigger one Job from `drycc-database-cronjob-backup`; prevent overlapping backup Jobs.
2. Wait for complete success within a bounded timeout and inspect logs without exposing credentials.
3. Verify from the source environment:
   - a newly completed named base backup with nonempty `finish_time` and numeric PostgreSQL 18 `pg_version`;
   - `wal-g wal-show --detailed-json` evidence;
   - `wal-g wal-verify integrity timeline --json` with both statuses exactly `OK`;
   - advancing `pg_stat_archiver` state after an explicit WAL switch.
4. Record the exact backup name and finish time for PITR. The backup Job must demonstrate the real remote SQL identity, HBA and S3 path; a manual `wal-g` invocation with extra privileges is not a substitute.

### 5. Latest isolated restore

After the base backup, insert a `pitr-kept` row and force/wait for its WAL archival. Record a timezone-aware database timestamp after that commit. Then delete that row as the simulated accident, insert a `latest-only` row, and force/wait for WAL archival again. This creates an unambiguous timeline:

```text
base backup -> pitr-kept commit -> PITR target -> accidental delete + latest-only -> latest backup state
```

Deploy the latest restore into a new namespace/empty DCS with `backupName=LATEST`, empty `targetTime`, the source prefix and a distinct target prefix.

Require:

- custom bootstrap succeeds without initdb fallback;
- latest data contains the original and `latest-only` rows and does not contain `pitr-kept`;
- Patroni role/recovery, replay, streaming and slot checks pass;
- source data and source backup metadata remain unchanged;
- target WAL archiving writes only to the target prefix.

Disable restore mode with the same target prefix, unsuspend the CronJob, and take an immediately verified new target-prefix base backup before accepting the scenario.

### 6. Named-backup PITR

Deploy another new namespace/empty DCS using the recorded source `backupName` (never `LATEST`) and the recorded timezone-aware `targetTime` strictly after that backup's `finish_time`.

Require:

- the original and `pitr-kept` rows exist;
- `latest-only` does not exist;
- the accidental delete is not visible at the target;
- recovery, replay, Patroni, streaming/slot and business checks pass;
- target archiving and post-restore backup use only the new target prefix;
- the source cluster and source repository remain intact.

Disable restore mode and create a verified new-prefix base backup before accepting PITR, using the same post-restore gate as latest restore.

Clean up each restore namespace only after its evidence has been collected, or let kind cluster deletion own the disposable resources.

### 7. Replica PVC loss and WAL-G rebuild

Use the source cluster after the restore scenarios:

1. Re-read Patroni topology and identify the highest-ordinal StatefulSet member. If it is the leader, perform a candidate-lag-checked Patroni failover to the other healthy member first; never remove the current leader for this scenario.
2. Scale the StatefulSet down by exactly that highest-ordinal member and wait for its Pod to disappear.
3. Delete only that member's `database-data-...` PVC after confirming the Pod is gone and the selected member is not the leader.
4. Scale back to two members and wait for the replacement Pod/PVC.
5. Require the new member to use WAL-G replica recovery; verify Patroni logs/method evidence, nonempty PG_VERSION, replica role, streaming, receive/replay LSN catch-up, slots and business data.
6. Confirm the surviving primary's data/PVC was untouched and source archiving still advances.

This scenario does not claim forced WAL-G failure/basebackup fallback or primary-disk-loss coverage.

## Woodpecker integration

- Run E2E only on linux/amd64; retain existing arm64 unit/style and image-build coverage.
- Use `CODENAME` and `DEV_REGISTRY` from existing secrets. Do not add registry publication credentials to the E2E workflow.
- Add `e2e-linux` to `build-linux.depends_on` alongside `test-linux`; publication must not run when E2E fails or is skipped unexpectedly.
- Keep existing push/tag/cron event policy. A local `make test-e2e` invocation uses the same harness and fails early if its required inputs/tools are absent.
- Set an explicit outer timeout sufficient for image build, cluster startup, three small backups/restores and replica rebuild. Inner waits must have shorter, scenario-specific deadlines and print useful sanitized diagnostics on timeout.

## Failure handling and evidence

- Any failed command, assertion, timeout, semantic WAL status or unexpected data result fails the workflow.
- Never convert backup/restore/PITR failure into success, and never run an E2E retention cleanup after a failed prerequisite merely to make output green.
- On failure, capture Pod descriptions, Patroni state, relevant Jobs and bounded logs with Secret/password redaction. Do not dump environment variables, Secret objects, full values containing credentials, or raw hostile password-test logs.
- Record image versions, backup names, target timestamps, key WAL/timeline/LSN evidence, scenario durations and data assertions. Durations from this small kind environment are diagnostic only, not production capacity measurements.

## Verification of the test change itself

Before implementation, add focused failing tests for the CI dependency/gating and harness behavior where practical. Test harness orchestration using fake external executables for argument/error/cleanup behavior, but label those as unit tests only.

After implementation:

1. Run the complete unit suite, ShellCheck, shell syntax and Helm lint/matrix.
2. Validate Woodpecker YAML and dependency references using available parser/lint tooling.
3. Exercise missing-tool/CODENAME preflight and cleanup with fakes; prove no pre-existing resource is deleted.
4. Execute the real E2E in Woodpecker, or locally only when a valid `CODENAME` and compatible kind/Podman host are supplied. Record the exact run/evidence.
5. Until that real run succeeds, report the E2E gate as implemented but not runtime-verified; do not mark production recovery validated.

## Builder decisions left open

The implementation may choose exact pinned S3 server/client image versions after checking compatibility and registry availability; kind and its node image follow the host/storage environment rather than a pinned pair. It may split the Python harness into focused helper modules if needed for readability, but it must preserve the standalone entry point, standard-library orchestration, unique resource ownership and all scenario assertions. Any scope expansion into the excluded failure-injection scenarios requires a separate approved design.
