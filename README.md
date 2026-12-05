
# Drycc Postgres
[![Build Status](https://woodpecker.drycc.cc/api/badges/drycc/database/status.svg)](https://woodpecker.drycc.cc/drycc/database)

Drycc (pronounced DAY-iss) Workflow is an open source Platform as a Service (PaaS) that adds a developer-friendly layer to any [Kubernetes](http://kubernetes.io) cluster, making it easy to deploy and manage applications on your own servers.

For more information about the Drycc Workflow, please visit the main project page at https://github.com/drycc/workflow.

We welcome your input! If you have feedback, please submit an [issue][issues]. If you'd like to participate in development, please read the "Development" section below and submit a [pull request][prs].

# Development

The Drycc project welcomes contributions from all developers. The high level process for development matches many other open source projects. See below for an outline.

- Fork this repository
- Make your changes
- Submit a [pull request][prs] (PR) to this repository with your changes, and unit tests whenever possible
- If your PR fixes any [issues][issues], make sure you write Fixes #1234 in your PR description (where #1234 is the number of the issue you're closing)
- The Drycc core contributors will review your code. After each of them sign off on your code, they'll label your PR with LGTM1 and LGTM2 (respectively). Once that happens, a contributor will merge it

## Prerequisites

In order to develop and test this component in a Drycc cluster, you'll need the following:

* [GNU Make](https://www.gnu.org/software/make/)
* [Podman](https://podman.io/) installed, configured and running
* A working Kubernetes cluster and `kubectl` installed and configured to talk to the cluster
 * If you don't have this setup, please see [the Kubernetes documentation][k8s-docs]
* [Helm](https://helm.sh/) for chart installation and end-to-end testing

## Testing Your Code

Once you have all the aforementioned prerequisites, you are ready to start writing code. Once you've finished building a new feature or fixed a bug, please write a unit or integration test for it if possible. Run the Python unit suite with:

```console
make test-unit
```

### kind WAL-G end-to-end lifecycle

The dedicated `test-e2e` target is separate from `make test` and `make test-unit`. It requires Python 3, GNU Make, GNU `timeout` (coreutils), `kubectl`, Helm, and Podman with cgroup v2 support on a Linux host suitable for a disposable kind cluster. The Make target checks for GNU `timeout` before starting the harness. `CODENAME` and `DEV_REGISTRY` must both be set. A host-provided `kind` is authoritative and used as-is regardless of its version; only when `kind` is absent does the harness download the latest release matching the storage E2E environment into that run's temporary `bin/` directory. The cluster uses kind's default node image, and the run records the actual kind version plus the node image selected for the owned control-plane container. The harness never installs or replaces host tools. No registry publication credentials are used.

```console
export CODENAME=bookworm
export DEV_REGISTRY=registry.example
make test-e2e
```

The Make target wraps the complete Python harness in GNU `timeout`: the default aggregate limit is `E2E_TIMEOUT=45m`, expiration sends SIGINT, and `E2E_KILL_AFTER=5m` bounds the diagnostics/owned-cleanup grace before a forced kill. Both durations are configurable as Make variables, for example `make test-e2e E2E_TIMEOUT=50m E2E_KILL_AFTER=5m`; retain enough kill-after time for diagnostics and cleanup. An interrupt exits nonzero through the same sanitized, bounded failure path. For Woodpecker, verify in the repository's database-backed settings that its pipeline timeout is **at least 60 minutes**, and that the server maximum permits that value. This is a repository setting, not a portable workflow YAML field; record the observed setting together with real E2E evidence.

The harness passes `DRYCC_REGISTRY=$DEV_REGISTRY` as a Make command-line variable, so an inherited conflicting `DRYCC_REGISTRY` cannot make the build differ from the binary probes, saved image archive, or Helm image coordinates. After loading the exact database image, host Podman pulls the pinned RustFS and AWS CLI `repository:tag@sha256:digest` references, inspects and records each host config image ID, explicitly tags that exact pulled image as `repository:tag`, and saves distinct run-owned tag-based docker archives before loading them with the same narrow `ctr --local` fallback. Before storage creation, `crictl inspecti --output json repository:tag` must succeed, contain the exact repoTag, and report a `status.id` matching the host config image ID after normalizing only the optional `sha256:` prefix. This binds imported content to the digest-pinned host pull: Docker archive import does not preserve the original upstream repoDigest and may generate a local import digest instead. RustFS and AWS CLI Jobs use the exact tag, never `latest`, with `IfNotPresent`; the host needs registry access for these pulls, but the kind node does not. Any dependency pull/inspect/tag/save/load/identity-verification failure stops before storage or database deployment.

The harness selects kind's Podman provider, derives commit/PID-specific resource names, refuses a pre-existing cluster with its owned name, and cleans up only resources owned by that run. A zero exit requires every scenario and cleanup to succeed. The connected sequence is:

1. Build and load the unique current-commit image, then verify its PostgreSQL 18.6, Patroni 4.1.5, and WAL-G 3.0.11 binaries.
2. Create an empty run-owned RustFS bucket and a two-member persistent source cluster; verify SCRAM, Patroni roles, archiving, streaming, replication slots, receive/replay LSNs, and application data.
3. Run the source backup Job and require a newly completed backup, WAL segment evidence, and exact `OK` integrity/timeline checks.
4. Create and archive the unambiguous business-data timeline; perform an isolated `LATEST` restore and a named-backup PITR in separate new namespaces/DCS instances and distinct new prefixes. Require their exact different business rows and a verified new-prefix backup after disabling each restore mode. For each manual post-restore backup, observe the unsuspended CronJob, suspend and read it back, reject every nonterminal or unsuccessful target backup Job, then restore and read back the unsuspended state before acceptance.
5. Re-read the source topology and rebuild only the highest-ordinal non-leader PVC. If that member leads, first check the other member's receive/replay LSN and lag and fail over to that checked candidate. Wait for Pod and exact PVC deletion before scaling back to two, then require a new Pod/PVC, successful `wal_g` method evidence, nonempty PostgreSQL 18 `PG_VERSION`, replica/streaming/slot health, fresh LSN catch-up, business data, an unchanged survivor PVC, and continued source archiving.

A successful run prints a sanitized JSON evidence record containing per-scenario durations, resolved kind/node and database-tool versions, the source/latest/PITR backup names, the PITR target timestamp, and replica-rebuild evidence without credentials. Any command, assertion, interrupt, timeout, semantic WAL failure, or owned-resource cleanup failure exits nonzero; diagnostics are bounded and redacted. Failure collection includes direct describe output for listed owned Pods and Patroni JSON topology, but does not dump Secrets, container environments, or values files.

The kind timings are diagnostic only, not production capacity measurements. This first gate does **not** inject primary disk loss, force the `basebackup` fallback, interrupt object storage, exercise conditional-write or duplicate-backup conflicts, test `backup_reservations/` lifecycle behavior, or measure production performance. Those remain separate operational acceptance drills.

The separate `make test-e2e-upgrade` target builds a PG18 source image and a
PG19 target image, seeds a source cluster, runs the offline major-upgrade Job,
and verifies the upgraded server, replica re-clone, business data, and a new
WAL-G backup. It uses the same kind/Podman prerequisites and has its own
`E2E_UPGRADE_TIMEOUT` (default 60 minutes). It is intentionally separate from
`make test-e2e` so a normal recovery run does not require two image builds.

Unit and orchestration tests use fake external boundaries and create no real cluster, image, or storage. Their success is implementation evidence, **not real E2E evidence**. Real E2E evidence requires a recorded successful `make test-e2e` or `make test-e2e-upgrade` run with valid inputs on a compatible host, or the Woodpecker `e2e-linux` workflow, including owned-resource cleanup.

For changes that require cluster-level verification, include the integration or manual test steps and their results in your pull request.

### Dogfooding

Finally, we encourage you to [dogfood](https://en.wikipedia.org/wiki/Eating_your_own_dog_food) this component while you're writing code on it. To do so, you'll need to build and push Container images with your changes.

This project has a [Makefile](https://github.com/drycc/database/blob/main/Makefile) that makes these tasks significantly easier. It uses the following build variables:

* `CODENAME` - The Drycc base image codename. Set this to a valid codename before building; the Makefile passes it to Podman as a build argument.
* `PG_MAJOR` / `PG_MINOR` - The PostgreSQL major and minor versions baked into the image. They default to `18` and `6` and are passed to Podman as build arguments.
* `DEV_REGISTRY` - The registry for development tooling. When `DRYCC_REGISTRY` is unset, the Makefile also uses this as the image registry.
* `DRYCC_REGISTRY` - A Container registry that you have push access to and your Kubernetes cluster can pull from. Do not include a trailing `/`; the Makefile supplies the separator between the registry and the rest of the image path.
* `IMAGE_PREFIX` - The organization in the Container repository. This defaults to `drycc`, but if you don't have access to that organization, set this to one you have push access to.
* `SHORT_NAME` (optional) - The name of the image. Its default is `SHORT_NAME=database`.
* `VERSION` (optional) - The tag of the Container image. Its default is `VERSION=git-<short-sha>`, where `<short-sha>` is the output of `git rev-parse --short HEAD`.

With `CODENAME` set to a valid Drycc base image codename, run `make podman-build` to build the new image, and `make podman-push` to push it. For example, these commands build `example.com/arschles/database:devel` and push the image tags:

```console
export DRYCC_REGISTRY=example.com
export IMAGE_PREFIX=arschles
export VERSION=devel
make podman-build podman-push
```

Note that you'll have to push your image to a Container repository (`make podman-push`) in order for your Kubernetes cluster to pull the image. This is important for testing in your cluster.

## Database Operations

Use the [WAL-G backup, restore, and migration runbook](docs/wal-g-backup-restore.md) for repository inspection, legacy migration, isolated full restore/PITR, and member or storage outage procedures. Its command review and static checks are not recovery evidence; complete the required real recovery drills before claiming production recoverability.

### PostgreSQL major version upgrade

A major upgrade is triggered by the image's `PG_MAJOR` being newer than the
existing PGDATA major in `/data/<major>/PG_VERSION`. The entrypoint refuses to
start the new image against old data so Patroni cannot create an empty cluster.

Use the [PostgreSQL major upgrade runbook](docs/postgres-major-upgrade.md) for
the complete procedure. The short version is:

1. Take and verify a WAL-G full backup.
2. Move the Patroni leader to ordinal 0.
3. Scale the StatefulSet to zero.
4. Set `upgrade.enabled=true` and `upgrade.sourceMinor` with the new image.
   The chart keeps the StatefulSet at zero and creates an upgrade Job on the
   primary PVC.
5. After the Job succeeds, clear Patroni DCS, delete replica PVCs, and set
   `upgrade.enabled=false` with the new image.
6. Verify the new major, replication, a new backup, and run `ANALYZE`.

Do not change `CODENAME` while upgrading PostgreSQL. `pg_upgrade --link` makes
the old data directory unsafe once the new primary starts; use
`upgrade.method=copy` or `clone` when a post-start rollback is required.

Before the first upgrade of each existing release to a chart that manages `drycc-database-config`, follow the [Patroni config Service adoption guide](docs/patroni-config-service-migration.md). The executable procedure validates the Patroni-created Service, backs it up, and assigns ownership only to the actual Helm release; do not adopt an unvalidated resource or run the chart upgrade when adoption fails.

The runtime database ServiceAccount intentionally cannot perform a complete `patronictl remove`. If whole-cluster removal is explicitly required, a cluster administrator must grant a separate, one-time, narrowly scoped authorization, perform the operation outside the database runtime identity, and revoke that authorization immediately afterward. Do not restore standing delete permissions to the runtime ServiceAccount.


[issues]: https://github.com/drycc/database/issues
[k8s-docs]: http://kubernetes.io/docs
[prs]: https://github.com/drycc/database/pulls
[v2.18]: https://github.com/drycc/workflow/releases/tag/v2.18.0
