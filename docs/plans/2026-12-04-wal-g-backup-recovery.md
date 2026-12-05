# WAL-G Backup and Recovery Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the pg_dump/rclone backup path with WAL-G physical base backups, continuous WAL archiving, safe retention, Patroni replica recovery, and explicit isolated-cluster restore/PITR workflows.

**Architecture:** A remote CronJob uses PostgreSQL BASE_BACKUP without mounting PGDATA, while database containers continuously archive WAL. All writers in one cluster share a namespace/scope/PG-major-specific S3 prefix. Patroni uses WAL-G then basebackup for replicas; full-cluster restore and PITR use custom bootstrap only in an explicitly configured isolated cluster with an empty DCS.

**Tech Stack:** WAL-G 3.0.11, PostgreSQL 18.6, Patroni 4.1.5, Bash, Helm, Kubernetes CronJob/StatefulSet, Python 3 `unittest`, Podman.

**Spec:** `docs/specs/2026-12-04-wal-g-backup-recovery-design.md` (sections 2–10 and 14–17).

**Dependency:** Complete `docs/plans/2026-12-04-security-initialization-fixes.md` first, particularly the Docker fail-fast fix, idempotent post_bootstrap initialization, and localhost Patroni liveness probe.

## Global Constraints

- WAL-G is fixed to `3.0.11`; Patroni to `4.1.5`; PostgreSQL remains `18.6`.
- Remote backup omits PGDATA and uses `wal-g backup-push --wait-for-archive` through `drycc-database:5432`.
- No rclone, pg_dump/pg_dumpall, or automatic bucket creation remains in the scheduled backup path.
- Any backup/list/verification failure returns nonzero and prevents retention deletion.
- `WALG_PREVENT_WAL_OVERWRITE=true`; lifecycle rules must preserve `backup_reservations/`.
- Full restore/PITR is explicit and isolated; never delete DCS/PVC/PGDATA automatically or restore merely because PGDATA is empty.
- Restore source and current target prefixes must differ. First version uses the same S3 endpoint/credentials for both and provides no separate source Secret.
- PITR requires a specific base backup name, not `LATEST`; target time must include a timezone.
- Do not change persistence defaults, Woodpecker configuration, canary/Always image policy, or unrelated review findings.
- Static/unit success is not production recoverability. Real restore and failure-injection tests are mandatory before production rollout.

## Review Focus

- CronJob Pod outside the database Pod's current `/16`: expect an explicit `walG.replicationCidr` to add only the required replication pg_hba rule; pinned by `test_charts.py::test_backup_replication_cidr_is_explicit` in Task 1.
- Object storage outage or a `wal-push` process that never exits: expect external timeout, nonzero status, WAL retention and later PostgreSQL retry; pinned by `test_walg_scripts.py::test_archive_propagates_timeout_and_failure` in Task 2.
- WAL-G `wal-fetch` file-not-found versus permission/network failure: expect exit 74 only for genuine absence and 126 for other failures/timeouts; pinned by `test_walg_scripts.py::test_fetch_preserves_74_and_maps_other_errors_to_126` in Task 2.
- Restore into a namespace whose DCS already has `initialize`: expect runbook/bootstrap preconditions to reject the operation rather than overwrite; pinned by `test_walg_scripts.py::test_bootstrap_requires_explicit_safe_restore_inputs` and Task 5's runbook assertions.
- PITR target inside/after the wrong base backup or without timezone: expect validation failure before download; pinned by `test_walg_scripts.py::test_pitr_rejects_latest_and_requires_timezone` and `test_pitr_requires_target_after_backup_finish_time` in Task 5.
- Source repository mutation during recovery: expect source wrappers to override `WALG_S3_PREFIX` and expose only read commands; pinned by `test_walg_scripts.py::test_source_restore_uses_source_prefix_without_changing_target` in Tasks 2 and 5.

---

### Task 1: Define WAL-G Values, Validation, and Environment Boundaries

**Files:**
- Modify: `charts/database/values.yaml`
- Modify: `charts/database/templates/_helper.tpl`
- Modify: `charts/database/templates/database-statefulset.yaml` (invoke validation only)
- Modify: `charts/database/templates/database-cronjob-backup.yaml` (invoke validation only)
- Modify: `tests/chart_helpers.py`
- Modify: `tests/test_charts.py`

**Interfaces:**
- Consumes: existing storage values/secrets and `database.envs` helper.
- Produces: values `walG.enabled`, `walG.prefix`, `walG.retainFullBackups`, `walG.walPushTimeout`, `walG.walFetchTimeout`, `walG.replicationCidr`, and `walG.restore.{enabled,sourcePrefix,backupName,targetTime}`; helpers `database.storageBucket`, `database.walgEnvs`, `database.backupEnvs`, `database.currentWalgPrefix`, and `database.validateWalg`.

`database.walgEnvs` supplies the shared database-side settings. `database.backupEnvs` supplies only replication credentials, backup connection, storage and retention settings needed by the CronJob. Do not include application user/password or unrelated Patroni credentials in the backup helper.

- [ ] **Step 1: Write failing values/rendering tests**

Add tests for:

```python
def test_default_walg_prefix_is_cluster_and_major_specific(self): ...
def test_backup_replication_cidr_is_explicit(self): ...
def test_backup_env_excludes_application_and_superuser_passwords(self): ...
def test_restore_requires_source_and_distinct_target_prefix(self): ...
def test_pitr_requires_specific_backup_and_target_time_timezone(self): ...
def test_walg_disabled_omits_walg_environment(self): ...
```

Use `s3://database/drycc/drycc-database/pg18` as the default example with namespace `drycc`. Assert `WALG_PREVENT_WAL_OVERWRITE=true` and that restore source/target separation is validated by Helm `fail`, not only documented.

- [ ] **Step 2: Run the tests and verify FAIL**

Run: `python3 -m unittest tests.test_charts -v`

Expected: FAIL because WAL-G values/helpers and validation do not exist.

- [ ] **Step 3: Implement values and helpers**

Add the exact values above with defaults from the spec. Add `startingDeadlineSeconds: 600`, `activeDeadlineSeconds: 21600`, and `backoffLimit: 1` under `cronjob`; keep `retainBackupsAge` temporarily so the unchanged CronJob remains renderable until Task 3 replaces it. Invoke `database.validateWalg` from both the StatefulSet and conditional CronJob templates so invalid combinations fail every relevant render.

`database.storageBucket` returns `.Values.storageBucket` for an external endpoint and the existing internal-service value `database` otherwise, preserving current behavior. `database.currentWalgPrefix` returns `walG.prefix` when nonempty, otherwise `s3://<database.storageBucket>/<Release.Namespace>/drycc-database/pg18`.

Map storage as follows in the generated environment:

```text
DRYCC_STORAGE_ACCESSKEY  -> AWS_ACCESS_KEY_ID
DRYCC_STORAGE_SECRETKEY  -> AWS_SECRET_ACCESS_KEY
DRYCC_STORAGE_ENDPOINT   -> AWS_ENDPOINT
DRYCC_STORAGE_PATH_STYLE -> AWS_S3_FORCE_PATH_STYLE
```

Also provide `WALG_ENABLED`, `WALG_S3_PREFIX`, `WALG_PREVENT_WAL_OVERWRITE=true`, `RETAIN_FULL_BACKUPS`, `WALG_WAL_PUSH_TIMEOUT`, `WALG_WAL_FETCH_TIMEOUT`, `WALG_REPLICATION_CIDR`, and restore variables `WALG_RESTORE_S3_PREFIX`, `WALG_RESTORE_BACKUP_NAME`, `WALG_RESTORE_TARGET_TIME` when applicable. Default `AWS_REGION` to `us-east-1` only when not otherwise supplied.

Validation must reject: restore without WAL-G; empty source prefix; identical source/current prefix; `targetTime` with `LATEST`; target time lacking `Z` or an explicit numeric offset; malformed/nonpositive retention and timeout values; and a replication CIDR containing whitespace or malformed syntax. Keep empty replicationCidr valid for backward-compatible single-CIDR clusters. Never default it to `/0`; an explicitly supplied `/0` is allowed only as a deliberate administrator override and must produce a warning in documentation/tests.

- [ ] **Step 4: Run rendering tests**

Run: `python3 -m unittest tests.test_charts -v`

Expected: all chart tests PASS, including the earlier NetworkPolicy/RBAC cases.

- [ ] **Step 5: Commit**

```bash
git add charts/database/values.yaml charts/database/templates/_helper.tpl charts/database/templates/database-statefulset.yaml charts/database/templates/database-cronjob-backup.yaml tests/chart_helpers.py tests/test_charts.py
git commit -m "feat: add WAL-G backup configuration"
```

### Task 2: Add Shared WAL-G Environment and Safe WAL Wrappers

**Files:**
- Create: `rootfs/usr/share/scripts/wal-g/env.sh`
- Create: `rootfs/usr/share/scripts/wal-g/archive.sh`
- Create: `rootfs/usr/share/scripts/wal-g/fetch.sh`
- Create: `rootfs/usr/share/scripts/wal-g/fetch-source.sh`
- Create: `tests/test_walg_scripts.py`
- Modify: `rootfs/entrypoint.sh`

**Interfaces:**
- Consumes: Task 1 environment variables and PostgreSQL `%p`/`%f` substitutions.
- Produces: `env.sh` validation; `archive.sh <wal-path>`; `fetch.sh <wal-name> <destination>`; `fetch-source.sh <wal-name> <destination>`.

- [ ] **Step 1: Write failing wrapper tests**

Use fake `wal-g` and `timeout` executables from `script_helpers.py`. Cover:

```python
def test_archive_uses_timeout_and_wal_push(self): ...
def test_archive_propagates_timeout_and_failure(self): ...
def test_fetch_preserves_74_and_maps_other_errors_to_126(self): ...
def test_fetch_uses_timeout_and_exact_arguments(self): ...
def test_source_restore_uses_source_prefix_without_changing_target(self): ...
def test_missing_storage_configuration_fails_before_walg(self): ...
```

Verify archive never turns failure into success. Verify fetch maps timeout and all nonzero statuses other than 74 to 126, while 0 and 74 pass through unchanged. Verify `fetch-source.sh` overrides `WALG_S3_PREFIX` only for its child and calls the same safe fetch logic.

- [ ] **Step 2: Run the wrapper tests and verify FAIL**

Run: `python3 -m unittest tests.test_walg_scripts -v`

Expected: FAIL because the scripts and actual archive command do not exist.

- [ ] **Step 3: Implement the wrappers and entrypoint archiving**

`env.sh` validates required storage variables and exports the mapped AWS/WAL-G environment; an already nonempty `WALG_S3_PREFIX` is preserved as an explicit override rather than overwritten. `archive.sh` invokes GNU `timeout` with `WALG_WAL_PUSH_TIMEOUT`, then `wal-g wal-push "$1"`. `fetch.sh` invokes timeout with `WALG_WAL_FETCH_TIMEOUT`, captures its status without `set -e` masking it, and applies the 0/74/126 contract. `fetch-source.sh` sources the shared environment, then sets `WALG_S3_PREFIX="$WALG_RESTORE_S3_PREFIX"` before delegating to fetch logic that does not reset the prefix.

In `entrypoint.sh`, when WAL-G is enabled set `archive_command` to `/usr/share/scripts/wal-g/archive.sh %p`; retain `archive_timeout: 300s`. Add normal replica recovery config using `/usr/share/scripts/wal-g/fetch.sh %f %p` and `recovery_target_timeline: latest`. When `WALG_REPLICATION_CIDR` is nonempty, validate it with Python 3 `ipaddress.ip_network()` and append exactly one additional `host replication <replicator> <CIDR> scram-sha-256` pg_hba line while preserving the existing database-member rule. When WAL-G is disabled, omit archive and WAL-G recovery settings rather than using `/bin/true`.

- [ ] **Step 4: Run tests and syntax checks**

Run:

```bash
python3 -m unittest tests.test_walg_scripts -v
bash -n rootfs/entrypoint.sh rootfs/usr/share/scripts/wal-g/*.sh
```

Expected: PASS and exit 0.

- [ ] **Step 5: Commit**

```bash
git add rootfs/entrypoint.sh rootfs/usr/share/scripts/wal-g tests/test_walg_scripts.py
git commit -m "feat: add WAL-G archive and fetch wrappers"
```

### Task 3: Replace the Scheduled Backup and Guard Retention

**Files:**
- Rewrite: `rootfs/usr/share/scripts/backup.sh`
- Modify: `charts/database/values.yaml`
- Modify: `charts/database/templates/_helper.tpl`
- Modify: `charts/database/templates/database-cronjob-backup.yaml`
- Delete: `rootfs/usr/share/scripts/create_bucket`
- Modify: `tests/test_walg_scripts.py`
- Modify: `tests/test_charts.py`

**Interfaces:**
- Consumes: `database.backupEnvs`, remote primary Service, and Task 2 `env.sh`.
- Produces: ordered pre-list/push/post-list/verify/retain/final-list control flow and CronJob lifecycle fields.

- [ ] **Step 1: Write failing backup and CronJob tests**

Use a fake `wal-g` that records invocations and can fail each subcommand independently. Tests:

```python
def test_backup_success_runs_push_list_verify_retain_in_order(self): ...
def test_backup_list_proves_new_completed_backup_name(self): ...
def test_backup_push_failure_prevents_retention(self): ...
def test_backup_list_failure_prevents_retention(self): ...
def test_wal_verify_failure_prevents_retention(self): ...
def test_retention_failure_returns_nonzero(self): ...
```

Assert remote push is exactly `backup-push --wait-for-archive` with no PGDATA, and retention is `delete retain FULL <N> --use-sentinel-time --confirm`. Capture backup names with `backup-list --detail --json` before push, then parse the post-push list with Python 3 standard-library `json` and require at least one previously unseen `backup_name` with a valid nonempty `finish_time` and `pg_version` of 18. This proves a new completed backup without depending on clock synchronization between CronJob and database/storage hosts. Assert no rclone/pg_dump/create_bucket invocation remains.

Chart tests assert `timeZone: Etc/UTC`, `concurrencyPolicy: Forbid`, values-driven starting deadline, Job `activeDeadlineSeconds`, `backoffLimit`, `restartPolicy: Never`, `automountServiceAccountToken: false`, and suspension while restore mode is enabled. Add `test_walg_disabled_removes_backup_cronjob`; verify `walG.enabled=false` renders no backup CronJob and that `retainBackupsAge`/`RETAIN_BACKUPS_AGE` are removed only in this task after their consumers are gone.

- [ ] **Step 2: Verify the tests fail**

Run:

```bash
python3 -m unittest tests.test_walg_scripts tests.test_charts -v
```

Expected: FAIL on the old backup pipeline and missing CronJob controls.

- [ ] **Step 3: Implement backup and scheduling changes**

Use `set -Eeuo pipefail`. Source `env.sh`; set `PGHOST=drycc-database`, `PGPORT=5432`, `PGUSER="$DRYCC_DATABASE_REPLICATOR"`, and `PGPASSWORD="$DRYCC_DATABASE_REPLICATOR_PASSWORD"`. Execute the pre-push name snapshot, push, post-push completion/new-name validation, WAL verification, retention, and final list sequentially with no `|| true`. Treat retention failure as Job failure while preserving evidence that the new base backup succeeded.

Delete `create_bucket`. Render the CronJob only when both `cronjob.enabled` and `walG.enabled` are true, using `database.backupEnvs`; suspend it when restore mode is active. Remove the now-unused `cronjob.retainBackupsAge` value and `RETAIN_BACKUPS_AGE` helper mapping in this task. Add the exact lifecycle fields tested above.

- [ ] **Step 4: Run focused tests**

Run:

```bash
python3 -m unittest tests.test_walg_scripts tests.test_charts -v
bash -n rootfs/usr/share/scripts/backup.sh
```

Expected: PASS and exit 0.

- [ ] **Step 5: Commit**

```bash
git add rootfs/usr/share/scripts/backup.sh rootfs/usr/share/scripts/create_bucket charts/database/values.yaml charts/database/templates/_helper.tpl charts/database/templates/database-cronjob-backup.yaml tests/test_walg_scripts.py tests/test_charts.py
git commit -m "feat: replace logical backups with WAL-G"
```

### Task 4: Restore Lost Replicas Through Patroni

**Files:**
- Create: `rootfs/usr/share/scripts/wal-g/replica.sh`
- Modify: `rootfs/entrypoint.sh`
- Modify: `tests/test_walg_scripts.py`

**Interfaces:**
- Consumes: Patroni arguments `--scope=<scope> --datadir=<PGDATA> --role=replica [--connstring=...]` and current-cluster WAL-G environment.
- Produces: `replica.sh` returning 0 only after `backup-fetch` and PG_VERSION validation; ordered `wal_g`, `basebackup` methods.

- [ ] **Step 1: Write failing replica tests**

Cover valid `--datadir=$PGDATA`; missing datadir; `/`, `/data`, another path, and a mismatched PGDATA; backup-fetch failure; missing PG_VERSION; and successful fetch. Assert the script never contains or invokes recursive deletion, never promotes PostgreSQL, and returns nonzero so Patroni can fall back to basebackup.

Add an entrypoint/chart assertion that `create_replica_methods` is exactly `wal_g` then `basebackup`, with no `keep_data` and no default `no_leader`.

- [ ] **Step 2: Verify the tests fail**

Run: `python3 -m unittest tests.test_walg_scripts -v`

Expected: FAIL because the method and script are absent.

- [ ] **Step 3: Implement the replica method**

Parse only the expected Patroni options, canonicalize/validate that datadir equals the nonempty `$PGDATA`, and reject any other destination. Run `wal-g backup-fetch "$datadir" LATEST` using the current prefix and require a nonempty `PG_VERSION` afterward. Do not delete preexisting data yourself; Patroni owns pre-call cleanup. Leave promotion, standby.signal, primary_conninfo and streaming handoff to Patroni.

- [ ] **Step 4: Verify**

Run:

```bash
python3 -m unittest tests.test_walg_scripts -v
bash -n rootfs/usr/share/scripts/wal-g/replica.sh rootfs/entrypoint.sh
```

Expected: PASS and exit 0.

- [ ] **Step 5: Commit**

```bash
git add rootfs/entrypoint.sh rootfs/usr/share/scripts/wal-g/replica.sh tests/test_walg_scripts.py
git commit -m "feat: restore Patroni replicas with WAL-G"
```

### Task 5: Add Isolated Full-Cluster Restore and PITR

**Files:**
- Create: `rootfs/usr/share/scripts/wal-g/bootstrap.sh`
- Modify: `rootfs/entrypoint.sh`
- Modify: `tests/test_walg_scripts.py`
- Modify: `tests/test_charts.py`

**Interfaces:**
- Consumes: Patroni `--scope`/`--datadir`; restore values and `fetch-source.sh` from Task 2.
- Produces: `bootstrap.sh` and conditional Patroni `bootstrap.method: wal-g` with static `recovery_target_action: promote` and optional `recovery_target_time`.

- [ ] **Step 1: Write failing bootstrap/PITR tests**

Tests must cover latest restore, named-backup restore, PITR with timezone, and rejection of: missing source prefix, source==target, missing datadir, unsafe datadir, PITR with LATEST, target without timezone, target earlier than or equal to the selected backup's `finish_time`, backup-fetch failure, and missing PG_VERSION. Add `test_pitr_requires_target_after_backup_finish_time` with a fake `backup-list --detail --json` document using the WAL-G `backup-list` fields `backup_name` and `finish_time`; assert invalid targets fail before backup-fetch. Assert bootstrap only downloads into PGDATA and does not start/promote PostgreSQL itself.

Assert the generated custom bootstrap uses `fetch-source.sh %f %p`, `recovery_target_timeline: latest`, and `recovery_target_action: promote`; normal bootstrap remains unchanged when restore is disabled. Assert restore configuration never falls back to initdb after a custom bootstrap failure.

- [ ] **Step 2: Run the tests and verify FAIL**

Run: `python3 -m unittest tests.test_walg_scripts tests.test_charts -v`

Expected: FAIL because restore/bootstrap support is absent.

- [ ] **Step 3: Implement bootstrap and recovery configuration**

Validate all inputs before download. For PITR, `bootstrap.sh` must first run `wal-g backup-list --detail --json` against the source prefix, parse it with Python 3 standard-library `json`/`datetime`, locate the exact `backup_name`, parse its RFC3339 `finish_time`, and require `targetTime > finish_time`; missing backups, missing/invalid fields and invalid targets fail before download. `bootstrap.sh` then sets `WALG_S3_PREFIX="$WALG_RESTORE_S3_PREFIX"` for `backup-fetch`, validates datadir and PG_VERSION, and leaves recovery/promotion to Patroni. Do not add automatic DCS deletion or a fallback to initdb.

When restore is enabled, generate Patroni custom bootstrap with the exact recovery settings above and `recovery_target_time` only when configured. Keep `post_bootstrap` pointing to the idempotent script from the dependency plan so restored roles/databases align with current Secrets.

- [ ] **Step 4: Verify**

Run:

```bash
python3 -m unittest tests.test_walg_scripts tests.test_charts -v
bash -n rootfs/entrypoint.sh rootfs/usr/share/scripts/wal-g/*.sh
```

Expected: PASS and exit 0.

- [ ] **Step 5: Commit**

```bash
git add rootfs/entrypoint.sh rootfs/usr/share/scripts/wal-g/bootstrap.sh tests/test_walg_scripts.py tests/test_charts.py
git commit -m "feat: add isolated WAL-G restore and PITR"
```

### Task 6: Package Fixed WAL-G/Patroni Versions

**Files:**
- Modify: `Dockerfile`
- Create or Modify: `tests/test_dockerfile.py`

**Interfaces:**
- Consumes: Drycc `install-stack wal-g` support and the already fail-fast RUN chain.
- Produces: WAL-G 3.0.11 and Patroni 4.1.5 in the common database/backup image.

- [ ] **Step 1: Extend the failing Dockerfile tests**

Assert `WALG_VERSION="3.0.11"`, `install-stack wal-g $WALG_VERSION`, `patroni[kubernetes]==4.1.5`, and no rclone version/install command. Preserve PostgreSQL 18.6 and the fail-fast chain from the dependency plan.

- [ ] **Step 2: Verify FAIL**

Run: `python3 -m unittest tests.test_dockerfile -v`

Expected: FAIL because WAL-G and Patroni are not fixed and rclone remains.

- [ ] **Step 3: Implement package changes**

Add the WAL-G build argument and install-stack call; remove rclone and its version variable. Pin `patroni[kubernetes]==4.1.5` while retaining the existing psycopg installation style unless integration compatibility requires a separately reviewed pin.

- [ ] **Step 4: Build and inspect the image when the registry/build environment is available**

Run:

```bash
podman build --build-arg CODENAME=<required-codename> -t database-walg-test .
podman run --rm --entrypoint wal-g database-walg-test --version
podman run --rm --entrypoint patroni database-walg-test --version
```

Expected: build exits 0; WAL-G reports 3.0.11 and Patroni 4.1.5. If credentials/CODENAME are unavailable, record the exact blocker and leave build verification unchecked rather than claiming success.

- [ ] **Step 5: Commit**

```bash
git add Dockerfile tests/test_dockerfile.py
git commit -m "build: pin WAL-G and Patroni versions"
```

### Task 7: Write the Operations Runbook and Migration Guide

**Files:**
- Create: `docs/wal-g-backup-restore.md`
- Modify: `README.md`

**Interfaces:**
- Consumes: all script/value interfaces above and the approved spec.
- Produces: operator-facing backup, inspection, recovery, outage, migration and acceptance procedures.

- [ ] **Step 1: Write the runbook and link it from README**

This is human-facing operational prose, so do not create source-text grep tests. The migration section must link to `docs/patroni-config-service-migration.md` and make its validated, backed-up config-Service adoption procedure a prerequisite for the first upgrade of each existing release to a chart containing `database-config-service.yaml`. Do not tell operators to run the WAL-G chart upgrade before that adoption succeeds. Include executable preflight commands and separate sections for single-replica disk/PVC loss, primary disk loss, total cluster loss, accidental-deletion PITR, object-storage outage, and empty-PGDATA diagnosis. Include verification of Patroni role, WAL replay, streaming, receive/replay LSN and replication slots.

Include concrete commands for:

```bash
wal-g backup-list --detail --json
wal-g wal-show --detailed-json
wal-g wal-verify integrity timeline --json
# SELECT pg_stat_archiver fields and inspect CronJob/Patroni state.
```

Document single-replica recovery with automatic methods or a carefully scoped `patronictl reinit`; primary failover only after candidate LSN/lag checks; isolated full restore/PITR with new namespace/empty DCS; outage handling without deleting pg_wal; and post-restore disabling of restore mode plus an immediate new-prefix base backup.

Explicitly document: no automatic DCS deletion, no restore based only on empty PGDATA, source/target prefix separation, PITR no-LATEST and target-after-`finish_time` rules, `backup_reservations/` lifecycle exclusion, old SQL dumps not being readable by WAL-G, and the need for real recovery drills before production.

Document migration from a healthy running cluster and the separate one-time manual SQL import required when only old `.sql.gz` files remain. State that WAL-G provides no scheduled logical export, cross-major restore, or single-table restore in this implementation.

- [ ] **Step 2: Validate consumer-visible references and command interfaces**

Run a Python standard-library Markdown local-link check that resolves every relative link in README and the runbook and fails if a referenced local file is absent. Compare every WAL-G/Patroni/script command against the actual script path or the corresponding pinned-version `--help`/official documentation; do not execute destructive examples. Run `bash -n` on the actual referenced scripts. Record any command whose runtime behavior remains unverified.

- [ ] **Step 3: Perform a scenario-by-scenario document review**

Read the final document against the spec's fault table. For each scenario, record the trigger, detection steps, exact recovery entry point, destructive-action safeguards, and completion criteria. The independent task reviewer must verify this mapping against the implementation diff; documentation text alone is not recovery evidence.

- [ ] **Step 4: Commit**

```bash
git add docs/wal-g-backup-restore.md README.md
git commit -m "docs: add WAL-G recovery runbook"
```

### Task 8: Full Verification and Production Validation Handoff

**Files:**
- Modify only for focused fixes within the approved scope.

- [ ] **Step 1: Run all automated checks**

Run:

```bash
python3 -m unittest discover -s tests -v
bash -n rootfs/entrypoint.sh rootfs/usr/share/scripts/backup.sh rootfs/usr/share/scripts/patroni/post_init.sh rootfs/usr/share/scripts/wal-g/*.sh
make test-style  # requires DEV_REGISTRY
```

Expected: all tests PASS and syntax checks exit 0. Record ShellCheck separately if its container cannot be obtained.

- [ ] **Step 2: Render the full values matrix**

Use `tests/chart_helpers.py` to render default, WAL-G disabled, external storage, latest restore, named-backup PITR, and every invalid restore combination. Run `helm lint --strict` only if the known chart SemVer warning is fixed separately; otherwise run normal `helm lint` and report the pre-existing warning without expanding scope.

- [ ] **Step 3: Perform real integration/failure-injection verification**

On a disposable PostgreSQL 18.6/Patroni 4.1.5/WAL-G 3.0.11 cluster with the target S3/MinIO service, execute and record results for:

1. Remote base backup, completed sentinel and data-bearing latest restore.
2. PITR to a timestamp before a known deletion, with business-data comparison.
3. Replica PVC loss, WAL-G recovery, forced WAL-G failure with basebackup fallback, and streaming/slot verification.
4. Primary disk loss and candidate-lag-checked failover.
5. Object-storage outage: archive timeout, pg_wal growth/alerting, failed backup and zero retention calls; then recovery and WAL catch-up.
6. Conditional writes, duplicate backup conflict and preservation of `backup_reservations/`.
7. Run `post_init.sh` twice against PostgreSQL 18.6 with password `o'reilly`, both database identifiers `customer orders` and `customer "orders"`, and extension `uuid-ossp`; both runs must succeed and preserve environment-only transport with no raw SQL interpolation. This remains a required integration gate; the fake-psql unit test is not a substitute.

Measure backup duration, restore download/WAL replay duration, resource usage and query impact. Adjust only the values exposed by this plan and document the chosen production settings.

- [ ] **Step 4: Review final scope and evidence**

Run: `git diff --check main...HEAD && git status --short`

Expected: no whitespace errors or unintended files. In the completion report, separate automated/static PASS results from integration results and explicitly list any unexecuted production gates.
