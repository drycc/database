# PostgreSQL Major Version Upgrade

This runbook covers an offline, in-place PostgreSQL major-version upgrade for the
Drycc database chart. It uses `pg_upgrade` on the primary PVC while the
StatefulSet is scaled to zero. Replicas are rebuilt from the upgraded primary.

## How the upgrade is triggered

The database image declares `PG_MAJOR` (for example, `19`). The existing data
directory declares its major version in `PGDATA/PG_VERSION` (for example,
`/data/18/PG_VERSION`).

The entrypoint refuses to start when the image major is newer than the only
existing data directory. This prevents Patroni from bootstrapping an empty
cluster on the new version.

```text
no PGDATA                    -> normal bootstrap
PGDATA/PG_VERSION == PG_MAJOR -> normal start
old major < PG_MAJOR          -> major upgrade required
old major > PG_MAJOR          -> downgrade/rollback; refuse
multiple old majors           -> ambiguous; refuse
```

The inventory logic lives in
`rootfs/usr/share/scripts/pg-upgrade/detect.sh`. It returns:

| Exit code | Meaning |
|---|---|
| `0` | No upgrade is required |
| `10` | A major upgrade is required |
| `20` | The data directory state is ambiguous or unsafe |
| `21` | The target major would be a downgrade |

## Prerequisites

- `persistence.enabled=true`; emptyDir data cannot be upgraded.
- A recent WAL-G full backup has been restored and verified in a separate
  namespace.
- The source and target images use the same OS codename. Do not change
  `CODENAME` during a major upgrade.
- Every extension used by the cluster can be installed for both the source and
  target majors. `prepare.sh` installs the PostgreSQL stack for the source major;
  custom extensions must be installed by the image or added to the preparation
  script.
- The upgrade Job can reach the Drycc stack download endpoint, or the stack is
  available through a reachable mirror (`STACK_DOWNLOAD_URL`).
- `walG.restore.enabled=false`.
- The chart suspends the backup CronJob while `upgrade.enabled=true`.
- The Patroni leader is on ordinal 0. The StatefulSet starts ordinal 0 first, so
  the upgraded PVC must belong to that pod.

## Upgrade mode

Set `upgrade.enabled=true` with the new image. The chart then:

- renders the StatefulSet with `replicas: 0`;
- creates one Job that mounts `upgrade.primaryPVC`;
- runs `prepare.sh` in an init container to install the source major and copy
  its binaries into an emptyDir;
- runs `run.sh` to create the target data directory and execute
  `pg_upgrade --check` followed by `pg_upgrade --link`.

The source image is not required. The Job installs the source major with
`install-stack` at run time. The source major is discovered from
`/data/*/PG_VERSION`; the target major comes from the image's `PG_MAJOR`.
`upgrade.sourceMinor` supplies the source image's minor version because a
PostgreSQL data directory records only the major version.

The Job uses `backoffLimit: 0`: a failed `pg_upgrade` is not retried.

## Procedure

### 1. Prepare and verify

```bash
export NAMESPACE=drycc
export RELEASE=drycc-database

kubectl -n "$NAMESPACE" get pods
kubectl -n "$NAMESPACE" exec drycc-database-0 -- \
  patronictl list "$RELEASE"
```

Run a WAL-G backup and verify it in an isolated restore before continuing.

### 2. Move the leader to ordinal 0

```bash
kubectl -n "$NAMESPACE" exec <current-leader-pod> -- \
  patronictl switchover "$RELEASE" \
  --candidate drycc-database-0 --force
```

Wait until `drycc-database-0` is the leader.

### 3. Stop the cluster

Prefer scaling down one member at a time so the existing `preStop` switchover
cannot move the leader away from ordinal 0:

```bash
kubectl -n "$NAMESPACE" scale sts drycc-database --replicas=2
kubectl -n "$NAMESPACE" wait --for=delete pod/drycc-database-2 --timeout=10m

kubectl -n "$NAMESPACE" scale sts drycc-database --replicas=1
kubectl -n "$NAMESPACE" wait --for=delete pod/drycc-database-1 --timeout=10m

kubectl -n "$NAMESPACE" scale sts drycc-database --replicas=0
kubectl -n "$NAMESPACE" wait --for=delete pod/drycc-database-0 --timeout=10m
```

Confirm that the primary PVC belongs to ordinal 0 and was cleanly shut down.
The upgrade Job performs the same check with the source `pg_controldata`; it
will fail if the state is not `shut down`.

### 4. Start the upgrade Job

```bash
helm upgrade "$RELEASE" drycc/database \
  --namespace "$NAMESPACE" \
  --set imageTag=<target-image-tag> \
  --set postgres.majorVersion=19 \
  --set upgrade.enabled=true \
  --set upgrade.sourceMinor=6 \
  --set upgrade.primaryPVC=database-data-drycc-database-0
```

Watch the Job:

```bash
kubectl -n "$NAMESPACE" get jobs -l job-role=major-upgrade
kubectl -n "$NAMESPACE" logs -f job/$(kubectl -n "$NAMESPACE" get jobs \
  -l job-role=major-upgrade -o jsonpath='{.items[0].metadata.name}') \
  -c upgrade
```

The Job exits successfully only after both `pg_upgrade --check` and the real
`pg_upgrade` run. The old data directory is kept in place.

### 5. Clear Patroni DCS

`pg_upgrade` creates a new system identifier and resets the timeline. Patroni's
initialize state must be removed before the new primary starts:

```bash
patronictl -c /data/patroni.yaml remove drycc-database
```

This requires temporary administrator access to the DCS. The runtime
ServiceAccount intentionally cannot perform this operation.

### 6. Remove replica PVCs

Replicas cannot be upgraded in place. Delete their PVCs so they clone from the
upgraded primary:

```bash
kubectl -n "$NAMESPACE" delete pvc \
  database-data-drycc-database-1 \
  database-data-drycc-database-2
```

### 7. Start the new major

```bash
helm upgrade "$RELEASE" drycc/database \
  --namespace "$NAMESPACE" \
  --set imageTag=<target-image-tag> \
  --set postgres.majorVersion=19 \
  --set upgrade.enabled=false
```

The StatefulSet starts ordinal 0 first. It contains the upgraded PGDATA, so it
becomes the new primary. Ordinals 1 and 2 start empty and are cloned by Patroni.

### 8. Verify

```bash
kubectl -n "$NAMESPACE" exec drycc-database-0 -- \
  psql -U postgres -c 'SHOW server_version;'

kubectl -n "$NAMESPACE" exec drycc-database-0 -- \
  patronictl list drycc-database
```

Confirm:

- the server reports the target major;
- business data is present;
- exactly one leader and all replicas are streaming;
- the WAL-G prefix is `pg<target-major>`;
- a new full backup completes and `wal-verify` reports `OK`.

Then run `ANALYZE` and apply any `update_extensions.sql` emitted by
`pg_upgrade`.

### 9. Clean up

After acceptance:

```bash
# Optional: remove the old data directory from the primary PVC.
kubectl -n "$NAMESPACE" exec drycc-database-0 -- rm -rf /data/18

# Confirm the backup CronJob is no longer suspended after upgrade.enabled=false.
kubectl -n "$NAMESPACE" get cronjob drycc-database-cronjob-backup \
  -o jsonpath='{.spec.suspend}{"\n"}'
```

## Rollback

- Before the new primary starts, the old data directory is still present. Revert
  the image and `postgres.majorVersion`, then start the old version. If
  `pg_upgrade --link` modified the old control file, follow the PostgreSQL
  documentation for removing the `.old` suffix.
- After the new primary starts, `--link` shares files between the old and new
  data directories. The old directory is no longer safe. Restore the
  pre-upgrade backup instead.
- Use `upgrade.method=copy` or `upgrade.method=clone` when a post-start rollback
  path is required. Both cost additional time or space.

## Operational notes

- `pg_upgrade` does not transfer optimizer statistics. Run `ANALYZE`.
- Point-in-time recovery does not cross major-version boundaries. Take a new
  base backup immediately after the upgrade.
- Pre-upgrade WAL and backups belong to the old major. Keep them in their
  existing `pg<old-major>` prefix.
- A missing extension shared library fails `pg_upgrade --check`; fix the image
  or extension installation before starting the maintenance window.
- The Job only mounts the primary PVC. Do not run it while the StatefulSet still
  has running database pods.

## Test coverage

`make test-e2e-upgrade` builds a PG18 source image and a PG19 target image,
installs the source chart, seeds business data, runs the upgrade Job, rebuilds
the replica, and verifies the target server version, data, replication, and a
new WAL-G backup. The target uses a separate timeout because it builds two
images; see `E2E_UPGRADE_TIMEOUT` in the Makefile.