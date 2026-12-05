# WAL-G backup, restore, and migration runbook

## Scope and verification boundary

This runbook covers the chart's PostgreSQL 18.6, Patroni 4.1.5, and WAL-G 3.0.11 implementation. The approved behavior and failure policy are in the [design specification](specs/2026-12-04-wal-g-backup-recovery-design.md).

**Documentation is not recovery evidence.** The command interfaces and script paths in this document were checked against the implementation and available upstream documentation. Shell syntax was checked without running the scripts. No command in this runbook was executed against a Kubernetes cluster, database, or object store during the documentation task. In particular, no backup, reinitialization, failover, retention deletion, full restore, or PITR drill was performed. Runtime behavior, timing, data completeness, and recoverability remain unverified until the drills in [Production acceptance](#production-acceptance) pass in the target environment.

The procedures below deliberately do **not** provide commands to delete DCS keys, an entire Patroni cluster, PGDATA, `pg_wal`, or unrelated PVCs. An empty PGDATA directory alone never authorizes a whole-cluster restore.

### Automated kind E2E evidence boundary

The repository implements a standalone kind/Podman harness at [`tests/kind_e2e.py`](../tests/kind_e2e.py), invoked with valid inputs through:

```console
CODENAME=<valid-codename> DEV_REGISTRY=<registry> make test-e2e
```

GNU `timeout` (coreutils) is a required host prerequisite and is checked before the harness starts. The Make target applies an aggregate `E2E_TIMEOUT=45m` by default, sends SIGINT on expiration, and allows `E2E_KILL_AFTER=5m` for bounded diagnostics and owned-resource cleanup before a forced kill. Both Make variables are configurable; safe overrides must preserve cleanup grace. KeyboardInterrupt follows the nonzero, sanitized diagnostics/cleanup path. The harness also forces `DRYCC_REGISTRY` to the configured `DEV_REGISTRY` on Make's command line, preventing an inherited registry from diverging build, probe, archive, and Helm image identity.

For the Woodpecker `e2e-linux` gate, an administrator must verify that the repository's database-backed pipeline timeout is **at least 60 minutes** and that the server maximum permits it. Woodpecker does not provide a portable workflow YAML timeout field for this purpose. Do not claim the external gate until the actual setting and a successful real run with cleanup are recorded.

Its complete implemented sequence builds and loads the unique current-commit image; verifies the PostgreSQL/Patroni/WAL-G binary versions; host-pulls the exact digest-pinned RustFS and AWS CLI images, inspects their host config image IDs, explicitly tags each pulled image as its exact `repository:tag`, and saves separate run-owned tag-based archives before loading them with the same narrow fallback; requires `crictl inspecti --output json repository:tag` to show the exact repoTag and a `status.id` matching the host config image ID (apart from an optional `sha256:` prefix) before storage creation; creates an empty run-owned S3 bucket with exact-tag, non-`latest`, `IfNotPresent` server/client workloads; verifies the two-member source, application data, archiving, streaming, LSNs, and slots; runs a real source backup with semantic WAL checks; performs isolated latest and named-backup PITR scenarios with different exact business-row oracles and a new-prefix backup after each restore; then rebuilds only the highest-ordinal confirmed non-leader source PVC through the successful WAL-G `wal_g` replica path. The original manifest digest is enforced by the host pull; Docker archive import does not preserve the original upstream repoDigest and can generate a local import digest, so imported content is bound by the host/CRI config-ID comparison instead. The host needs registry access for dependency pulls, but kind nodes do not need external registry access for the database, RustFS, or AWS CLI images. Any dependency pull/inspect/tag/save/load/verification failure prevents storage, source, and restore deployment. The PVC scenario re-reads topology, checks the other candidate's LSN/lag before any required failover, waits for Pod absence before deleting the one exact owned PVC, requires replacement Pod/PVC identities, and rechecks `PG_VERSION`, roles, streaming, fresh receive/replay catch-up, slots, business rows, survivor identity/PVC, and source archive progress.

The harness records scenario durations, resolved versions, backup names, the PITR target timestamp, and rebuild evidence without credentials. For each post-restore manual backup it observes the Helm-unsuspended CronJob, suspends and reads it back, rejects empty-status/pending/active/failed/unknown target Jobs, creates and waits for exactly one manual Job, then restores and reads back the unsuspended state before acceptance. Failure diagnostics include bounded/redacted owned-Pod describe and Patroni JSON topology probes without dumping Secrets, environments, or values files. The harness exits nonzero on any interrupt, scenario, or cleanup failure and deletes only its exact owned kind cluster and work directory. Durations from this disposable environment are not production performance results.

**The implemented harness, shell/static checks, and fake-process unit tests are orchestration evidence only.** They do not constitute a real backup, restore, failover, or PVC-loss drill. Real E2E evidence exists only when the command above or Woodpecker `e2e-linux` actually runs successfully with valid inputs and records its evidence and cleanup. If those prerequisites are unavailable, the real gate remains explicitly unchecked; do not infer recovery success from this documentation or unit tests.

The automated gate does not cover primary disk loss, forced WAL-G failure/`basebackup` fallback, object-storage interruption, conditional-write/duplicate-backup conflicts, `backup_reservations/` lifecycle behavior, or production performance/capacity. Those exclusions remain in [Production acceptance](#production-acceptance) even after the kind gate passes.

## Implemented architecture and limits

When `walG.enabled=true`:

- The database primary archives WAL through [`archive.sh`](../rootfs/usr/share/scripts/wal-g/archive.sh), using `archive_timeout: 300s` and the configured `walG.walPushTimeout`.
- `drycc-database-cronjob-backup` runs [`backup.sh`](../rootfs/usr/share/scripts/backup.sh). It makes a remote full backup through the replication protocol; it does not mount PGDATA. Its ordinary SQL identity is the existing replicator with `PGDATABASE=postgres`, not an application or superuser identity. The implemented sequence is an initial backup listing, `backup-push --wait-for-archive`, a second listing that checks for a newly completed backup, `wal-verify integrity timeline --json`, retention, and a final backup listing. Any failure stops the script before later steps. Retention requires a valid JSON object whose `integrity.status` and `timeline.status` are both exactly `OK`; process errors, malformed/missing results, `WARNING`, and `FAILURE` all prevent deletion.
- Retention is implemented as `wal-g delete retain FULL "${RETAIN_FULL_BACKUPS}" --use-sentinel-time --confirm` inside that script. This deletes old backup material; do not copy it into an ad hoc recovery shell. `walG.retainFullBackups: 30` means approximately 30 successful daily full backups, not a guaranteed 30-day window.
- Replica creation tries [`replica.sh`](../rootfs/usr/share/scripts/wal-g/replica.sh), which fetches `LATEST` from the current prefix, and then Patroni's `basebackup` method. The wrapper does not clear `/data`, promote a member, or enable `keep_data`/`no_leader`.
- [`fetch.sh`](../rootfs/usr/share/scripts/wal-g/fetch.sh) preserves WAL-G status 0 and missing-WAL status 74. It maps other errors and timeouts to 126 so PostgreSQL does not mistake a storage failure for the normal end of the archive.
- Whole-cluster restore uses [`bootstrap.sh`](../rootfs/usr/share/scripts/wal-g/bootstrap.sh) and [`fetch-source.sh`](../rootfs/usr/share/scripts/wal-g/fetch-source.sh). Custom bootstrap has no `initdb` fallback: a failed download or recovery must fail visibly rather than create an empty database.
- Restore mode sets `recovery_target_action: promote` and suspends the backup CronJob. Patroni runs the configured post-bootstrap initialization to reconcile application roles, database ownership, extensions, and the current Secret. The hook also grants only `pg_read_all_settings` to the configured replicator so WAL-G can execute `SHOW data_directory`; on a fresh bootstrap it creates that configured role if Patroni has not created it yet, without setting an additional password, and Patroni subsequently aligns the role password and replication attributes. Existing initialized releases do not rerun this hook and must perform the explicit migration grant below.
- Application password changes use psql environment interpolation, then disable session statement, duration, error-statement, and `pg_stat_statements` utility collection immediately before the password `ALTER`. Settings are reset after success; `ON_ERROR_STOP=1` ends the session on failure. This protection must be checked against real server logs when changing the hook.

This implementation does not provide scheduled logical exports, cross-major physical restore, or single-table/single-database restore. Remote base backups do not support WAL-G delta or partial restore. Old `.sql.gz` files are not WAL-G base backups, cannot supply WAL replay, and are neither read nor cleaned by WAL-G. Experimental WAL-G failover storages are not a default recovery guarantee.

## Configuration and repository safety

The operative defaults are in [`values.yaml`](../charts/database/values.yaml). Review the release's complete approved values, not only these keys:

| Key | Default | Operational meaning |
| --- | --- | --- |
| `storageRegion` | `""` | Optional `AWS_REGION` for database and backup containers. Empty omits the chart variable so `wal-g/env.sh` preserves an operator-provided region or defaults to `us-east-1`; set the bucket's actual signing region for AWS or an S3-compatible service that requires it. |
| `walG.enabled` | `true` | Enables archiving, WAL-G replica creation, and the backup CronJob when `cronjob.enabled=true`. |
| `walG.prefix` | `""` | Current cluster's read/write repository. Empty derives `s3://<bucket>/<namespace>/drycc-database/pg18`. |
| `walG.retainFullBackups` | `30` | Number of full backups retained after a completely successful backup and verification sequence. |
| `walG.walPushTimeout` / `walG.walFetchTimeout` | `60s` / `60s` | GNU `timeout` durations for WAL upload/download wrappers. |
| `walG.replicationCidr` | `""` | Empty retains the database Pod IP/16 replication rule. Set the actual backup-Job client CIDR when it differs; do not use `0.0.0.0/0` or `::/0` for convenience. The complete rules, including at most one optional CIDR entry, are managed in both `bootstrap.pg_hba` and running `postgresql.pg_hba`. |
| `walG.restore.enabled` | `false` | Enables custom bootstrap when a source prefix is configured. It also suspends the CronJob. |
| `walG.restore.sourcePrefix` | `""` | Source repository for an isolated restore; required in restore mode. |
| `walG.restore.backupName` | `LATEST` | Base backup to fetch. PITR requires a specific name, never `LATEST`. |
| `walG.restore.targetTime` | `""` | Recovery target with `Z` or a numeric timezone offset. Empty replays all available WAL. |
| `cronjob.scheduleCronJob` | `0 3 * * *` | UTC schedule (`timeZone: Etc/UTC`). |
| `cronjob.startingDeadlineSeconds` | `600` | Missed-schedule starting deadline. |
| `cronjob.activeDeadlineSeconds` | `21600` | Job-level six-hour initial limit; tune from measured backup and archive-wait duration. |
| `cronjob.backoffLimit` | `1` | Job retry limit. |

The chart uses `concurrencyPolicy: Forbid`, so an overrun can cause a later schedule to be skipped rather than queued. Monitor the age of the last **successful** backup, not just CronJob existence. `persistence.enabled=false` uses `emptyDir` and is suitable only for testing; production recovery planning requires durable, deliberately managed storage.

Repository invariants:

1. The bucket must already exist. The S3-compatible service must support conditional writes (`If-None-Match: *`), and `WALG_PREVENT_WAL_OVERWRITE=true` must remain enabled.
2. The database's archive command and backup Job must use the same current `WALG_S3_PREFIX`; otherwise `--wait-for-archive` cannot be trusted to complete.
3. Use a separate prefix per cluster and PostgreSQL major version. The restore source and the target's current prefix must differ exactly. Both must be canonical: no surrounding whitespace and no trailing `/`. Helm and `bootstrap.sh` reject noncanonical values before any repository read; remove trailing slashes rather than relying on aliases such as `s3://bucket/cluster` versus `s3://bucket/cluster/`. Do not point a restored cluster's archive or retention at its source prefix.
4. The source and target currently share one endpoint and credentials. Source read-only behavior is a property of the restore scripts and procedure, **not** an IAM-enforced guarantee. Cross-account, cross-endpoint, and separate read-only source credentials are not implemented.
5. Exclude `backup_reservations/` from object-store lifecycle expiration and every generic cleanup process. Reserved backup names must not be reused, including after failed backups or deletion. Never delete backup chains or intermediate WAL outside WAL-G.
6. Keep legacy logical dumps in a separate read-only archive. Do not place them under a WAL-G prefix for processing.

## Common preflight and inspection

Select the context and namespace explicitly. Use a running database container as the Patroni observation point; if its health is in question, select another healthy member. Do not assume Pod 0 is primary.

```console
CONTEXT="explicit-context"
NAMESPACE="release-namespace"
OBSERVER_POD="drycc-database-0"
DB_USER="postgres"  # Set to this release's configured superuser.
kubectl config get-contexts
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" get pods \
  -l app=drycc-database,cluster-name=drycc-database -o wide
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$OBSERVER_POD" \
  -c drycc-database -- init-stack patronictl -c /data/patroni.yaml list drycc-database
```

After reading the Patroni output, set `PRIMARY_POD` to the actual leader for commands that need the primary. For a replica check, set `REPLICA_POD` to the exact intended member. Record the current prefix and inspect non-secret CronJob/Patroni state:

```console
PRIMARY_POD="member-identified-as-leader"
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$PRIMARY_POD" \
  -c drycc-database -- bash -c 'printf "%s\n" "$WALG_S3_PREFIX"'
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" get cronjob \
  drycc-database-cronjob-backup -o yaml
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" get statefulset \
  drycc-database -o yaml
```

Before a backup or restore change, render the **complete** approved values and confirm that validation accepts them. This is a render check, not proof that storage credentials, networking, or recovery work:

```console
RELEASE="actual-release-name"
VALUES_FILE="/path/to/complete-approved-values.yaml"
helm dependency build charts/database
helm template "$RELEASE" charts/database --namespace "$NAMESPACE" \
  --kube-context "$CONTEXT" -f "$VALUES_FILE" >/dev/null
```

### Read-only WAL-G and archiver inspection

Run these read-only repository commands in a database container whose environment names the **intended** prefix. They can still consume storage and database resources; a zero exit status alone does not replace reviewing JSON statuses and timestamps.

```console
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$PRIMARY_POD" \
  -c drycc-database -- init-stack wal-g backup-list --detail --json
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$PRIMARY_POD" \
  -c drycc-database -- init-stack wal-g wal-show --detailed-json
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$PRIMARY_POD" \
  -c drycc-database -- init-stack wal-g wal-verify integrity timeline --json
```

The essential command forms, also used by the implementation, are:

```bash
wal-g backup-list --detail --json
wal-g wal-show --detailed-json
wal-g wal-verify integrity timeline --json
```

Check that `backup-list` contains the expected completed PostgreSQL 18 backup and a valid `finish_time`. For PITR, retain the selected record. `wal-show` should not report `LOST_SEGMENTS`. `wal-verify` must return a JSON object with `integrity.status=OK` and `timeline.status=OK`. Process success alone is insufficient when WAL-G serializes `WARNING` or `FAILURE`; both statuses block this implementation's retention and require investigation, as do malformed or missing results. Timeline verification assumes a new repository or one without incompatible old timelines, which is another reason to use a fresh target prefix.

Inspect PostgreSQL's archiver on the primary. The `failed_count` and timestamps are cumulative/diagnostic state, not a counter that must become zero after recovery; use `stats_reset` and successive observations to interpret them.

```console
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$PRIMARY_POD" \
  -c drycc-database -- init-stack psql -X -w -v ON_ERROR_STOP=1 \
  -U "$DB_USER" -d postgres -c \
  "SELECT archived_count, last_archived_wal, last_archived_time, failed_count, last_failed_wal, last_failed_time, stats_reset FROM pg_stat_archiver;"
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$PRIMARY_POD" \
  -c drycc-database -- init-stack psql -X -w -v ON_ERROR_STOP=1 \
  -U "$DB_USER" -d postgres -c "SHOW archive_mode; SHOW archive_timeout; SHOW archive_command;"
```

### Run one on-demand backup

Prefer the normal schedule. If an immediate backup is required, first confirm that restore mode is off, the CronJob is not suspended, and `.status.active` contains no running scheduled Job. `Forbid` does not provide mutual exclusion for an independently created manual Job. An on-demand Job performs a real backup **and the script's normal retention step after successful verification**.

```console
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" get cronjob \
  drycc-database-cronjob-backup \
  -o jsonpath='{.spec.suspend}{"\n"}{.status.active}{"\n"}{.status.lastScheduleTime}{"\n"}{.status.lastSuccessfulTime}{"\n"}'
BACKUP_JOB="drycc-database-backup-$(date +%Y%m%d%H%M%S)"
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" create job "$BACKUP_JOB" \
  --from=cronjob/drycc-database-cronjob-backup
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" get job "$BACKUP_JOB" -w
kubectl --context "$CONTEXT" --namespace "$NAMESPACE" logs "job/$BACKUP_JOB" \
  -c drycc-database-cronjob-backup
```

Stop the watch when the Job reports `Complete` or `Failed`, then inspect its logs. A timeout, failed Job, missing newly completed backup, or failed WAL check is not success. Preserve Job/repository evidence, and do not launch overlapping retries or manually run retention. The Job must finish within the release's configured `activeDeadlineSeconds`; tune that setting from measured runtime rather than extending it blindly.

## Recovery acceptance checks

A successful `backup-fetch`, a ready Pod, or a successful `patronictl reinit` request is not sufficient. Apply all applicable checks below and save their output with the recovery record.

1. **Patroni topology and role:** exactly one intended leader; recovered replicas have role `Replica`, a running state, and the expected timeline/system identifier.

   ```console
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$OBSERVER_POD" \
     -c drycc-database -- init-stack patronictl -c /data/patroni.yaml list drycc-database
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$REPLICA_POD" \
     -c drycc-database -- init-stack psql -X -w -v ON_ERROR_STOP=1 \
     -U "$DB_USER" -d postgres -c "SELECT pg_is_in_recovery() AS in_recovery;"
   ```

   The replica query must return true. Run the same query on the intended primary and require false.

2. **WAL receive/replay and streaming:** on every recovered replica, require non-NULL LSNs, replay not paused, and receive/replay catching up over successive samples.

   ```console
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$REPLICA_POD" \
     -c drycc-database -- init-stack psql -X -w -v ON_ERROR_STOP=1 \
     -U "$DB_USER" -d postgres -c \
     "SELECT pg_last_wal_receive_lsn() AS receive_lsn, pg_last_wal_replay_lsn() AS replay_lsn, pg_wal_lsn_diff(pg_last_wal_receive_lsn(), pg_last_wal_replay_lsn()) AS pending_replay_bytes, pg_get_wal_replay_pause_state() AS replay_pause_state, pg_last_xact_replay_timestamp() AS last_replay_time;"
   ```

   `pending_replay_bytes=0` is meaningful only when both LSNs are non-NULL and is only a point-in-time observation. On the primary, record `pg_current_wal_lsn()` and compare it with replica receive/replay positions on the same timeline:

   ```console
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$PRIMARY_POD" \
     -c drycc-database -- init-stack psql -X -w -v ON_ERROR_STOP=1 \
     -U "$DB_USER" -d postgres -c \
     "SELECT pg_current_wal_lsn() AS primary_wal_lsn; SELECT application_name, client_addr, state, sync_state, sent_lsn, write_lsn, flush_lsn, replay_lsn, write_lag, flush_lag, replay_lag FROM pg_stat_replication;"
   ```

   Require each expected replica to have a `streaming` row. Investigate archive recovery that cannot transition to streaming rather than declaring completion.

3. **Replication slots:** compare slots with the expected Patroni members and investigate missing, invalid, or unexpectedly inactive slots.

   ```console
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$PRIMARY_POD" \
     -c drycc-database -- init-stack psql -X -w -v ON_ERROR_STOP=1 \
     -U "$DB_USER" -d postgres -c \
     "SELECT slot_name, slot_type, active, temporary, restart_lsn, confirmed_flush_lsn FROM pg_replication_slots ORDER BY slot_name;"
   ```

   `confirmed_flush_lsn` is normally NULL for physical slots. Do not drop a slot merely to make this view look healthy.

4. **Repository and business validation:** verify archive progress and WAL continuity with the inspection commands above. Check expected databases, roles/owners, extensions, representative row counts, critical objects, and application reads/writes using application-owned queries. Record RPO (last recovered transaction/target), elapsed download and replay time, resource use, and query impact.

## Fault scenario 1: single-replica disk or PVC loss, primary healthy

**Trigger:** one non-leader member has a failed/lost disk or PVC, corrupted/empty PGDATA, or repeated replica creation failure while the primary and DCS remain healthy.

**Detection and recovery entry point:**

1. Set `MEMBER` only after Patroni output identifies the affected Pod as a `Replica`. Inspect the member, its events, and its claim. For the standard StatefulSet claim name, the PVC is `database-data-<member>`.

   ```console
   MEMBER="drycc-database-1"
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" get pod "$MEMBER" -o wide
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" describe pod "$MEMBER"
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" get pvc "database-data-$MEMBER" -o yaml
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" logs "$MEMBER" \
     -c drycc-database --since=1h
   ```

2. Preserve DCS and every healthy member. After the storage administrator has restored a usable, empty volume for that same member, Patroni's normal replica loop is the preferred entry point. With an existing DCS `initialize` key it tries `wal_g` (`backup-fetch` of `LATEST` from the current prefix) and then `basebackup`. Review logs to learn which path ran and why any path failed.
3. If the member remains registered but needs an explicit rebuild, use a carefully scoped reinitialization from a healthy observer. **This discards and rebuilds that member's PGDATA.** Re-read the topology immediately before running it; never name a leader and never list multiple members.

   ```console
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$OBSERVER_POD" \
     -c drycc-database -- init-stack patronictl -c /data/patroni.yaml \
     reinit drycc-database "$MEMBER" --wait --force
   ```

   Do not add `--from-leader` when the WAL-G method is intended. If both automatic methods or reinitialization fail, stop and diagnose storage, object-store, WAL, and primary connectivity; repeated reinitialization is not a repair.

**Destructive-action safeguards:** no custom bootstrap, DCS deletion, source-prefix change, or deletion of another member's PVC. The replica wrapper rejects `/`, `/data`, an empty datadir, and a Patroni datadir different from PGDATA; those checks do not replace confirming the member identity.

**Completion criteria:** set `REPLICA_POD="$MEMBER"`, complete every [Recovery acceptance check](#recovery-acceptance-checks), require `pg_is_in_recovery=true` and `streaming`, and confirm receive/replay LSNs and slots converge with the healthy primary.

## Fault scenario 2: primary disk loss with a healthy replica

**Trigger:** the primary's PGDATA/PVC is lost or unwritable and at least one replica remains intact. WAL-G is not a leader-election or failover component.

**Detection and recovery entry point:**

1. Isolate the failed primary so it cannot return as a writer. Set `OBSERVER_POD` to a surviving healthy member, not the failed primary, and read Patroni topology first. If Patroni has already promoted a healthy replica, do not force another failover: verify the new primary and rebuild the old primary using [Fault scenario 1](#fault-scenario-1-single-replica-disk-or-pvc-loss-primary-healthy).
2. If there is no leader, enumerate intact candidates and compare them before promotion. Run this query on each candidate separately and record timeline, receive LSN, replay LSN, replay state, and age. Use the Patroni table to confirm cluster identity and candidate names.

   ```console
   CANDIDATE="drycc-database-1"
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$CANDIDATE" \
     -c drycc-database -- init-stack psql -X -w -v ON_ERROR_STOP=1 \
     -U "$DB_USER" -d postgres -c \
     "SELECT pg_is_in_recovery() AS in_recovery, pg_last_wal_receive_lsn() AS receive_lsn, pg_last_wal_replay_lsn() AS replay_lsn, pg_get_wal_replay_pause_state() AS replay_pause_state, now() - pg_last_xact_replay_timestamp() AS replay_delay;"
   ```

   Require `in_recovery=true`, non-NULL receive/replay LSNs, and `replay_pause_state='not paused'`. Compare all healthy candidates on the same cluster/timeline and select the most complete recoverable candidate, accounting for both received and replayed positions. Patroni's configured `maximum_lag_on_failover` is 1048576 bytes, but when the old leader is unavailable its unreplicated tail cannot be measured from that leader. Candidate checks therefore do **not** prove zero data loss; record the possible RPO loss and obtain incident approval.
3. Only when there is no current leader and the selected candidate has passed those checks, request failover to that one candidate:

   ```console
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$OBSERVER_POD" \
     -c drycc-database -- init-stack patronictl -c /data/patroni.yaml \
     failover drycc-database --candidate "$CANDIDATE" --force
   ```

4. Set `PRIMARY_POD="$CANDIDATE"` only after Patroni reports it as leader and SQL returns `pg_is_in_recovery=false`. Rebuild the former primary as a replica through scenario 1 after its storage is replaced.

**Destructive-action safeguards:** do not promote a candidate solely because its Pod is ready, do not run failover while a healthy leader remains, and do not assume promotion is lossless. Never restore an old base backup over the surviving candidate. Do not delete DCS state to force election.

**Completion criteria:** one approved leader, all surviving members streaming with expected receive/replay LSNs and replication slots, archived WAL advancing on the new primary, business validation complete, and the failed member rebuilt or explicitly removed from the expected-member inventory by a separate reviewed change.

## Fault scenario 3: total cluster or storage loss

**Trigger:** no usable database member remains, but the source WAL-G repository is readable. Restore only to a new isolated namespace or another new cluster whose DCS is confirmed empty. Patroni runs custom bootstrap only when no DCS `initialize` key exists; an existing initialized cluster will not perform whole-cluster recovery just because PGDATA is empty.

**Detection and recovery entry point:**

1. Confirm the failure scope and stop or isolate every possible source writer. Keep clients pointed away from the restore target. Record the source prefix, last known archived WAL/time, and the expected recovery endpoint. Do not delete the old DCS, PVCs, or PGDATA as a shortcut.
2. Inspect the source repository using WAL-G 3.0.11 with the approved storage environment. If a trusted database container remains available, use its environment without changing the container's persistent configuration. Otherwise use an existing secured WAL-G 3.0.11 client; this chart does not provide an emergency client Pod or restore utility. For that invocation only, override the prefix and run exactly these read-only forms:

   ```console
   SOURCE_PREFIX="s3://bucket/source-namespace/drycc-database/pg18"
   WALG_S3_PREFIX="$SOURCE_PREFIX" wal-g backup-list --detail --json
   WALG_S3_PREFIX="$SOURCE_PREFIX" wal-g wal-show --detailed-json
   WALG_S3_PREFIX="$SOURCE_PREFIX" wal-g wal-verify integrity timeline --json
   ```

   The client must also have the approved AWS/WAL-G storage environment. Without explicit check coordinates, `wal-verify` queries PostgreSQL for the current WAL position; if total cluster loss leaves no suitable PG connection, record that check as blocked rather than inventing an LSN or treating it as passed. `backup-list` and `wal-show` still provide repository evidence, while the isolated restore must prove actual recoverability. Never run `delete` against the source, and do not export the source override into a shell later used for target writes.
3. Prepare a complete values file for the new target. The following keys are the restore-specific settings, not a substitute for the target's storage, credentials, persistence, image, and replica configuration:

   ```yaml
   walG:
     enabled: true
     prefix: "s3://bucket/new-namespace/drycc-database/pg18"
     restore:
       enabled: true
       sourcePrefix: "s3://bucket/source-namespace/drycc-database/pg18"
       backupName: "LATEST"
       targetTime: ""
   ```

   `walG.prefix` is the target's new read/write prefix; `sourcePrefix` is the old, preserved source. They must differ, and the target prefix must not contain an incompatible old cluster. `backupName=LATEST` is permitted only because `targetTime` is empty. This replays all WAL available from the selected base backup onward; it does not guarantee transactions that never reached the repository.
4. Confirm that the target namespace and DCS have no pre-existing Patroni initialization. Fresh installations do not need config-Service adoption. Render the complete values, then install through the reviewed release process:

   ```console
   RESTORE_NAMESPACE="new-isolated-namespace"
   RESTORE_RELEASE="new-restore-release"
   RESTORE_VALUES="/path/to/complete-restore-values.yaml"
   helm dependency build charts/database
   helm template "$RESTORE_RELEASE" charts/database \
     --namespace "$RESTORE_NAMESPACE" --kube-context "$CONTEXT" \
     -f "$RESTORE_VALUES" >/dev/null
   helm install "$RESTORE_RELEASE" charts/database \
     --namespace "$RESTORE_NAMESPACE" --create-namespace \
     --kube-context "$CONTEXT" -f "$RESTORE_VALUES"
   kubectl --context "$CONTEXT" --namespace "$RESTORE_NAMESPACE" get pods -w
   ```

   Watch [`bootstrap.sh`](../rootfs/usr/share/scripts/wal-g/bootstrap.sh) and PostgreSQL recovery in the logs. A configuration, download, or WAL failure is a failed restore, not an empty-cluster success. Additional replicas must join through normal Patroni replica methods after the first node recovers.
5. Keep the environment isolated. Set `NAMESPACE="$RESTORE_NAMESPACE"`, identify the actual leader/replicas, and complete all recovery and business checks. Do not switch clients merely because the promoted bootstrap node accepts connections.

**Destructive-action safeguards:** no restore into the running production namespace, no DCS deletion command, no source-prefix writes or retention, and no equality between source and target prefixes. Source/target separation is required even though both use the same endpoint and credentials.

**Completion criteria and return to normal:** after topology, WAL, slots, and business data pass, change the complete target values to `walG.restore.enabled=false`, clear `sourcePrefix` and `targetTime`, retain the **same new** `walG.prefix`, and keep `backupName=LATEST`. Then perform the reviewed upgrade with that complete file:

```console
helm upgrade "$RESTORE_RELEASE" charts/database \
  --namespace "$RESTORE_NAMESPACE" --kube-context "$CONTEXT" \
  -f "$RESTORE_VALUES"
```

This removes restore-only configuration and unsuspends the CronJob; confirm the rendered/applied CronJob has `suspend: false`. Immediately run one non-overlapping on-demand backup as described above and require a new completed base backup in the **new target prefix**, successful `wal-show`/`wal-verify`, and a final `backup-list`. Re-run topology and application checks after the upgrade. Only then switch clients through the separately reviewed cutover process. Preserve the source repository until the new recovery chain and business result are accepted.

## Fault scenario 4: accidental deletion requiring PITR

**Trigger:** a table or data was changed/deleted accidentally and the desired recovery point is before that event. PITR restores an entire PostgreSQL cluster in isolation; it does not restore just one table or database.

**Detection and recovery entry point:**

1. Record an RFC3339 target with timezone, for example `2026-12-04T02:59:59Z`, using application/audit evidence. Keep production and the restore target isolated from each other. Do not experiment in the production PGDATA.
2. Inspect the source `backup-list --detail --json` and select a specific base backup whose `finish_time` is **strictly earlier** than the target. The bootstrap wrapper rejects a missing backup, `LATEST` with a target, a target equal to the backup finish time, and a target before it. A base backup starting before the incident is not sufficient if it finishes after the chosen target.
3. Use the isolated procedure and Helm commands in [Fault scenario 3](#fault-scenario-3-total-cluster-or-storage-loss), but set restore-specific values as follows:

   ```yaml
   walG:
     enabled: true
     prefix: "s3://bucket/pitr-new-namespace/drycc-database/pg18"
     restore:
       enabled: true
       sourcePrefix: "s3://bucket/source-namespace/drycc-database/pg18"
       backupName: "base_SPECIFIC_BACKUP_NAME"
       targetTime: "2026-12-04T02:59:59Z"
   ```

   Never use `backupName: LATEST` with `targetTime`. PostgreSQL must replay a continuous WAL chain from that named base backup to the unique target. A missing WAL segment or other recovery error before the target is a failed PITR, not partial success. The configured `recovery_target_action: promote` makes the recovered cluster read/write after reaching the target.
4. In isolation, verify that the accidentally deleted object/data has the expected state at the target and run all business comparisons. Decide separately whether to cut over the entire restored cluster or manually export/import reviewed repair data. WAL-G does not perform a single-table repair.

**Destructive-action safeguards:** never use LATEST for PITR, never relax the backup-`finish_time`/target validation, never restore over production PGDATA, and never let the target archive into the source prefix.

**Completion criteria:** the target time and selected backup record are preserved; recovery reaches the requested target without a WAL gap; topology, WAL replay/streaming, LSNs, slots, and business data pass; then restore mode is disabled and a new-target-prefix base backup succeeds before cutover, as in scenario 3. If exporting repair data instead, keep the isolated cluster out of service and validate the separately reviewed import into production.

## Fault scenario 5: object-storage outage

**Trigger:** S3/MinIO is unreachable or rejecting reads/writes while local database data may still be healthy.

**Detection and recovery entry point:**

1. Check database availability first. If local PGDATA and replication are healthy, continue database service; do not initiate a cluster restore merely because object storage is unavailable.
2. Inspect the primary's `pg_stat_archiver`, Pod logs, CronJob/Job state, and local WAL/disk growth:

   ```console
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" get cronjob \
     drycc-database-cronjob-backup -o wide
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" get jobs -o wide
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" logs "$PRIMARY_POD" \
     -c drycc-database --since=1h
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$PRIMARY_POD" \
     -c drycc-database -- bash -c 'du -sh "$PGDATA/pg_wal"; df -h "$PGDATA"'
   ```

   Run the `pg_stat_archiver` query from common inspection repeatedly. The archive wrapper has a bounded timeout and returns nonzero on upload failure, so PostgreSQL retains local WAL and retries. The backup script also returns nonzero and skips retention when backup or verification fails. A Job timeout is a failure, never something to mark successful manually.
3. Restore object-storage service through its own incident procedure. Track WAL generation, free PVC space, and time to exhaustion. If capacity approaches its limit, escalate for an approved capacity/availability action; deleting WAL would destroy recoverability.
4. After storage returns, confirm that PostgreSQL retries archived the backlog, `last_archived_wal/time` advance, disk use stops growing, and expected replication remains healthy. Run `backup-list`, `wal-show`, and `wal-verify`; investigate every gap or timeline failure. Run the next non-overlapping backup and confirm that the successful-backup age returns inside policy.

**Destructive-action safeguards:** **never delete `pg_wal` to free space**, never bypass archive errors, never run retention during a failed backup/verification sequence, and do not enable an unreviewed failover-storage configuration during the incident.

**Completion criteria:** local database service is healthy, archived WAL advances without a remaining backlog, WAL integrity/timeline checks pass, a subsequent completed base backup is visible, CronJob success age is within policy, and PVC/WAL usage returns to an explained steady state. Existing `failed_count` history may remain and is not by itself evidence of a continuing outage.

## Fault scenario 6: PGDATA is empty at startup

**Trigger:** a member starts with missing PGDATA contents or a newly mounted empty volume. This is a symptom, not a diagnosis.

**Detection and recovery entry point:**

1. Inspect Patroni membership/DCS state from a healthy observer, Kubernetes events, the PVC/PV, and logs. Determine whether this is one replica, the primary, or every member and whether a DCS `initialize` key already exists. Do not infer total cluster loss from one empty directory.
2. Use the exact matching entry point:
   - Existing initialized cluster, affected member is a replica: [Fault scenario 1](#fault-scenario-1-single-replica-disk-or-pvc-loss-primary-healthy), using automatic `wal_g` then `basebackup` replica creation or scoped reinit.
   - Affected primary with a healthy replica: [Fault scenario 2](#fault-scenario-2-primary-disk-loss-with-a-healthy-replica), with candidate LSN/lag review before any failover.
   - Every member/storage lost and a source repository exists: [Fault scenario 3](#fault-scenario-3-total-cluster-or-storage-loss), only in a new namespace or confirmed-empty DCS with explicit restore values.
3. If DCS still has `initialize`, do not wait for custom whole-cluster bootstrap and do not delete that key to make bootstrap happen. If restore mode is not explicitly enabled, an empty directory never authorizes fetching an old whole-cluster backup.

**Destructive-action safeguards:** no automatic DCS deletion, no restore based only on empty PGDATA, no deletion of peer volumes, and no assumption that the first empty Pod should become a restored primary.

**Completion criteria:** the root cause and member role are recorded, the selected scenario's completion checks pass, and no surviving member was overwritten. If the cause remains ambiguous, keep the member isolated and escalate rather than attempting successive destructive recovery methods.

## Migration from legacy logical backups

### Mandatory config-Service adoption gate

**For every existing Helm release, the first upgrade to a chart containing `templates/database-config-service.yaml` must wait until the validated, backed-up config-Service adoption succeeds.** Follow [Adopt an Existing Patroni Config Service Before Upgrade](patroni-config-service-migration.md) once per existing release. It verifies the exact Service, preserves a mode-0600 JSON backup, patches only the actual release's ownership metadata, and re-reads the result.

Do not run the WAL-G chart upgrade first, do not label an unreviewed Service manually, and do not delete/recreate the Service to bypass a conflict. A nonzero adoption result means the upgrade is not authorized. Fresh installations do not need adoption. The same gate applies to the WAL-G migration upgrade.

### Automatic migration from a healthy running cluster

This path requires a healthy, running PostgreSQL cluster. WAL-G cannot reconstruct a cluster from old SQL dumps.

1. **Inventory and preserve:** record context, release, namespace, PostgreSQL major, current topology, application databases/roles, persistence configuration, storage network/CIDR, and current logical-backup location. Copy legacy dumps to a separate read-only archive; the new chart does not generate or clean them. Confirm that production persistence is enabled and reviewed.
2. **Pass the adoption gate:** complete and verify the linked config-Service procedure, retaining its backup and output. Stop if it fails.
3. **Grant the existing replicator before the first backup:** post-bootstrap initialization does not rerun for an existing initialized release. Identify the actual primary, review the configured replicator identity, then run this protected psql input through an authenticated superuser session. The container's existing environment supplies both names; no password is included in SQL or added to the CronJob:

   ```console
   printf '%s\n' \
     '\getenv replicator_role DRYCC_DATABASE_REPLICATOR' \
     'GRANT pg_read_all_settings TO :"replicator_role";' \
     "SELECT pg_has_role(:'replicator_role', 'pg_read_all_settings', 'MEMBER') AS replicator_can_read_settings;" | \
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec -i "$PRIMARY_POD" \
     -c drycc-database -- bash -c \
     'psql -X -w -v ON_ERROR_STOP=1 -U "$DRYCC_DATABASE_SUPERUSER" -d postgres'
   ```

   Require `replicator_can_read_settings=t`; a missing role or failed grant is a stop condition. Grant only this built-in role: do not substitute `pg_monitor`, `pg_read_all_data`, a superuser, or a new backup identity. Fresh bootstrap and custom restore perform this grant in `post_init.sh`; this explicit step is mandatory for an existing release.
4. **Prepare the complete release values:** use the WAL-G-capable image selected by the release process, configure the existing storage endpoint/credentials or the supported built-in storage, set `storageRegion` only when a nonempty signing region is required, set `walG.enabled=true`, `cronjob.enabled=true`, and choose a canonical current prefix without surrounding whitespace or a trailing slash. Set `walG.replicationCidr` to the actual backup-Job client CIDR when the existing member Pod-IP/16 rule does not cover it. Do not change image or persistence policy incidentally. Leave `walG.restore.enabled=false`; migration of a healthy cluster is not a custom bootstrap.
5. **Render and upgrade only after adoption:** render the complete values, then use the normal reviewed upgrade command in the adoption guide with the actual release, namespace, context, and approved values. Do not enable restore mode or point archiving at a restore source.
6. **Reconcile and verify the live primary HBA:** after the reviewed StatefulSet rollout/restart, inspect `/data/patroni.yaml` on every member. Both `bootstrap.pg_hba` and `postgresql.pg_hba` must retain the host-all and database-member Pod-IP/16 rules and contain exactly one additional rule when `walG.replicationCidr` is nonempty. Patroni manages and normally reloads `postgresql.pg_hba`; do not assume that bootstrap-only configuration or a rendered manifest changed a live existing cluster. Re-identify the actual primary after any restart, review its generated file, and reload it if needed:

   ```console
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" exec "$PRIMARY_POD" \
     -c drycc-database -- init-stack psql -X -w -v ON_ERROR_STOP=1 \
     -U "$DB_USER" -d postgres -c \
     "SELECT rule_number, type, database, user_name, address, auth_method, error FROM pg_hba_file_rules ORDER BY rule_number; SELECT pg_reload_conf();"
   ```

   Require no rule errors and the exact intended entries. A `SHOW data_directory` check proves the SQL privilege but does **not** prove replication-protocol HBA acceptance. The first real backup below must originate from the actual CronJob network and connect to the actual primary; do not declare HBA migration complete from configuration inspection alone. A live existing-release Patroni upgrade/HBA acceptance drill remains a target-stack gate when that stack is unavailable.
7. **Verify continuous archiving:** require `archive_mode=on`, the implemented `/usr/share/scripts/wal-g/archive.sh %p` command, advancing `last_archived_wal/time`, and no unexplained archive failures. Confirm the database and CronJob current prefixes match and the backup environment has `PGDATABASE=postgres` with only the existing replicator password reference, never application or superuser credentials. Inspect Patroni roles, streaming, receive/replay LSNs, and slots before proceeding.
8. **Create and inspect the first full backup:** use the normal schedule or one on-demand Job with no active backup. Its successful remote BASE_BACKUP is also the required actual-primary replication-HBA and privilege acceptance check. Require a newly completed backup with `finish_time` and an integer `pg_version` in the PostgreSQL 18 numeric range `180000 <= pg_version < 190000`. WAL-G reports PostgreSQL's `server_version_num`, so PostgreSQL 18.6 is `180006`, not raw `18`; confirm the source value with `SHOW server_version_num;` without requiring an exact 18.6 patch match. Then save successful `backup-list`, `wal-show`, and `wal-verify integrity timeline --json` results with both check statuses `OK`. A scheduled CronJob object alone is not a backup.
9. **Prove recovery before calling migration complete:** perform an isolated full restore and business-data comparison in a new namespace/empty DCS. Also complete the production acceptance drills appropriate to the service. Until then this is an implemented configuration with static checks, not verified production recoverability.

Do not re-enable the removed `pg_dump`/`rclone` CronJob path as a hidden fallback. If policy requires ongoing logical exports, define and validate a separate operational process.

### Only old `.sql.gz` files remain

This is a separate, one-time manual SQL import, not WAL-G restore and not an automated chart migration. The legacy format contains `roles_globals.sql.gz` plus plain SQL dumps for individual databases. Preserve the originals read-only and work on copies in a separate, clean, compatible PostgreSQL environment. Do not import into the only surviving production cluster.

1. Establish the legacy dump's PostgreSQL version and completeness from its records. Review the global and per-database SQL before import. Create required databases with intended owners after importing global roles as appropriate. Use a compatible major version; any cross-major migration requires a separately designed `pg_dump`/`pg_restore` or upgrade process.
2. Supply authentication through a protected `PGPASSFILE` or the platform's secret mechanism, not a password in argv. The following illustrates the plain-SQL import shape for one reviewed dump; replace names and connection settings and run it only in the isolated import environment:

   ```console
   set -o pipefail
   export PGHOST="isolated-import-host"
   export PGPORT="5432"
   export PGUSER="import-superuser"
   export PGPASSFILE="/path/to/protected-pgpass"
   ARCHIVE="/path/to/legacy-dump-copy"
   pigz -t -- "$ARCHIVE/roles_globals.sql.gz"
   pigz -dc -- "$ARCHIVE/roles_globals.sql.gz" | \
     psql -X -w -v ON_ERROR_STOP=1 -d postgres
   pigz -t -- "$ARCHIVE/mydb.sql.gz"
   pigz -dc -- "$ARCHIVE/mydb.sql.gz" | \
     psql -X -w -v ON_ERROR_STOP=1 -d mydb
   ```

   `ON_ERROR_STOP=1` and `pipefail` are required so SQL/decompression errors do not look like success. Repeat the per-database import deliberately for each verified database; this is not a bulk-import script. Legacy jobs could conceal some upstream errors, so gzip integrity alone does not prove a complete dump.
3. Validate roles, owners, extensions, schemas, constraints, sequences, representative row counts, and application behavior. Resolve every error before treating the imported cluster as healthy.
4. Only after the imported cluster is running and validated, follow the healthy-cluster migration above, including the config-Service adoption gate if it is an existing release. Establish WAL archiving, create and verify the first WAL-G full backup, and complete an isolated recovery drill before cutover/completion.

WAL-G cannot read these files with `backup-fetch`, cannot replay them as WAL, and provides no one-command import for this scenario.

## Production acceptance

Run these as real drills with the target PostgreSQL 18.6, Patroni 4.1.5, WAL-G 3.0.11, Kubernetes network/storage, and S3/MinIO service. Record commands, outputs, timestamps, prefixes, backup names, logs, and business-query results. A successful static render, unit test, shell syntax check, or this runbook is not a substitute.

- Remote full backup with `--wait-for-archive`, completed-backup metadata, WAL integrity/timeline verification, and measured duration/resource/query impact.
- Conditional-write behavior, same-name/failed-backup retry behavior, and proof that lifecycle/cleanup preserves `backup_reservations/`.
- Single-replica PVC loss through both the WAL-G replica path and the `basebackup` fallback, including WAL replay, streaming, receive/replay LSNs, and slots. The automated kind gate covers only the successful WAL-G path; force the fallback in a separate real drill.
- Primary disk loss, candidate comparison, approved failover, and old-primary rebuild; document actual data-loss/RPO results rather than assuming zero loss.
- Isolated latest-point full restore and accidental-deletion PITR, including business-data comparison, restore-mode removal, and a successful first backup in the new prefix.
- Object-storage interruption: bounded archive failures, local `pg_wal` growth alerting, failed backup with no retention, then backlog catch-up and WAL verification after service recovery.
- Tune schedule, `startingDeadlineSeconds`, `activeDeadlineSeconds`, fetch/push timeouts, resources, and retention using measured full-backup and restore/replay durations.

Production recoverability may be claimed only after the required drills pass and their evidence is attached to the release/change record.
