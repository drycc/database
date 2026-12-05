# Security and Initialization Fixes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fix Docker build failure propagation, make application initialization safe and idempotent, restrict Patroni port 8008, and reduce Kubernetes permissions to what the Endpoints-mode Patroni deployment actually uses.

**Architecture:** Keep the existing Shell/Helm structure. Python standard-library `unittest` drives scripts with fake executables and renders Helm templates with the real `common` dependency in a temporary directory. No Woodpecker trigger or release configuration changes are included.

**Tech Stack:** Bash, psql 18, Helm, Kubernetes YAML, Python 3 `unittest`, Podman.

**Spec:** `docs/specs/2026-12-04-wal-g-backup-recovery-design.md` (sections 3, 4, 11–16).

## Global Constraints

- Do not change persistence defaults, CI triggers, image tag policy, or unrelated review findings.
- psql calls must use `-X -w -v ON_ERROR_STOP=1`; application passwords must not appear in psql argv.
- Patroni 8008 is restricted to database Pods; existing same-namespace access to 5432/9187 remains.
- Patroni continues to use Endpoints for DCS. Runtime deletion permissions are removed.
- Every behavioral task follows a failing-test-first cycle and ends with a focused commit.
- Tests use only Python's standard library; Helm tests may fetch `common ~1.1.6` into a temporary directory.

## Review Focus

- Passwords containing `'`, identifiers containing `"`, spaces or `-`, and extension `uuid-ossp`: expect safe SQL and successful retry; pinned by `test_post_init.py::test_sql_values_use_psql_safe_interpolation` in Task 1.
- Partially initialized roles/databases/extensions: expect idempotent completion rather than "already exists" failure; pinned by `test_post_init.py::test_initialization_is_idempotent` in Task 1.
- kubelet probes under NetworkPolicy-enforcing CNIs: expect localhost exec liveness to remain available; pinned by `test_charts.py::test_patroni_liveness_uses_localhost_exec` in Task 2.
- `patronictl remove` versus normal Patroni runtime: expect runtime SA to lack delete permissions and the runbook to require separate admin authorization; pinned by `test_charts.py::test_runtime_role_has_no_delete_or_configmap_permissions` in Task 3.
- Docker installation failures before pip: expect the RUN command to return nonzero and no later cleanup to mask the failure; pinned by `test_dockerfile.py::test_run_has_unbroken_fail_fast_chain` in Task 4.

---

### Task 1: Safe, Idempotent Application Initialization

**Files:**
- Modify: `rootfs/usr/share/scripts/patroni/post_init.sh`
- Create: `tests/test_post_init.py`
- Create: `tests/script_helpers.py`
- Modify: `Makefile`

**Interfaces:**
- Consumes: Patroni post-bootstrap connection string as `$1`; existing `DRYCC_DATABASE_USER`, `DRYCC_DATABASE_PASSWORD`, `DRYCC_DATABASE_INIT_NAMES`, and comma-separated `DRYCC_DATABASE_EXTENSIONS`.
- Produces: exit 0 only after all configured initialization succeeds; reusable `tests/script_helpers.py::run_script()` and `FakeBin` helpers for later script tests.

- [ ] **Step 1: Write the failing initialization tests**

Create a Python `unittest` suite with a fake `psql` that logs argv, stdin and selected environment. Tests must cover:

```python
def test_sql_values_use_psql_safe_interpolation(self):
    # password="o'reilly"; database="customer orders"; extension="uuid-ossp"
    # Assert password is absent from argv; every invocation has ON_ERROR_STOP=1;
    # stdin uses \getenv plus :"identifier"/:'literal' interpolation and never
    # interpolates those raw values into a SQL command through shell expansion.
    pass

def test_initialization_is_idempotent(self):
    # Assert role/database creation is guarded by pg_roles/pg_database existence,
    # existing role password and database owner are aligned, and extension creation
    # uses IF NOT EXISTS.
    pass
```

Also cover: missing user/password preserves the current skip behavior; empty extension list does nothing; empty items in a nonempty CSV fail; psql failure returns nonzero.

`script_helpers.py` must provide temporary PATH-based fake executables without requiring project dependencies.

- [ ] **Step 2: Run the tests and verify the failure mode**

Run: `python3 -m unittest tests.test_post_init -v`

Expected: FAIL because the current script directly interpolates values, lacks consistent `ON_ERROR_STOP`, and is not idempotent.

- [ ] **Step 3: Implement the initialization fix**

Use Bash arrays for comma-separated lists, trim leading/trailing whitespace without unquoted expansion, and reject empty entries. Keep an entirely empty extension list valid.

For each psql invocation, pass values through the process environment and read them with psql `\getenv`. Use `:"name"` for identifiers and `:'name'` for literals. Use conditional `SELECT ... \gexec` for `CREATE ROLE`/`CREATE DATABASE`, followed by explicit `ALTER ROLE` password alignment and `ALTER DATABASE ... OWNER TO` as required by the spec. Use `CREATE EXTENSION IF NOT EXISTS` in each target database. Preserve `$1` as the Patroni connection string and never print the application password.

Update `Makefile` with a separate `test-unit` target that runs `python3 -m unittest discover -s tests -v`; leave `test: test-style` and the Woodpecker workflow unchanged so the user's CI-scope decision is preserved. Expand `SHELL_SCRIPTS` with `$(shell find rootfs -type f -print)` so every current and later script under `rootfs` is included.

- [ ] **Step 4: Run focused verification**

Run:

```bash
python3 -m unittest tests.test_post_init -v
bash -n rootfs/usr/share/scripts/patroni/post_init.sh
```

Expected: all tests PASS and bash exits 0. If a real PostgreSQL 18 instance is available, additionally verify `o'reilly`, `customer orders`, and `uuid-ossp` plus a second identical run; otherwise record integration verification as pending rather than claiming it passed.

- [ ] **Step 5: Commit**

```bash
git add Makefile rootfs/usr/share/scripts/patroni/post_init.sh tests/script_helpers.py tests/test_post_init.py
git commit -m "fix: make database initialization safe and idempotent"
```

### Task 2: Restrict Patroni 8008 Without Breaking Probes

**Files:**
- Modify: `charts/database/templates/database-networkpolicy.yaml`
- Modify: `charts/database/templates/database-statefulset.yaml`
- Create: `tests/chart_helpers.py`
- Create: `tests/test_charts.py`

**Interfaces:**
- Consumes: existing database Pod labels `app=drycc-database` and `cluster-name=drycc-database`.
- Produces: distinct NetworkPolicy ingress rules for 8008 versus 5432/9187; `chart_helpers.render_chart()` used by Tasks 3 and the WAL-G plan.

- [ ] **Step 1: Write failing Chart tests**

`chart_helpers.py` must copy `charts/database` to a temporary directory, run `helm dependency build`, and expose `render_chart(values: dict[str,str]) -> str` using `helm template ... --set` arguments. Cache the prepared chart for the test class and clean it afterward. Also expose `lint_chart() -> None` and a CLI command `python3 tests/chart_helpers.py lint` that prepares the same temporary chart and runs `helm lint` before cleanup.

Add:

```python
def test_patroni_api_is_limited_to_database_pods(self): ...
def test_database_and_metrics_ports_keep_same_namespace_access(self): ...
def test_patroni_liveness_uses_localhost_exec(self): ...
```

Assert the 8008 rule has `podSelector.matchLabels.app == drycc-database` and an explicit TCP/8008 port; the 5432/9187 rule retains `podSelector: {}`. Assert liveness uses `exec` with `curl --fail http://localhost:8008/liveness`, not an HTTP probe.

- [ ] **Step 2: Verify the tests fail before the fix**

Run: `python3 -m unittest tests.test_charts -v`

Expected: FAIL on the missing port/source separation and HTTP liveness.

- [ ] **Step 3: Implement the NetworkPolicy and probe changes**

Use two ingress entries: database Pods only for TCP/8008, and the existing same-namespace Pod selector with explicit TCP ports 5432 and 9187. Change only Patroni liveness to localhost exec; retain its timing thresholds and the existing exec readiness probe.

- [ ] **Step 4: Verify rendering and tests**

Run:

```bash
python3 -m unittest tests.test_charts -v
python3 tests/chart_helpers.py lint
```

Expected: tests PASS; Helm lint has no template/dependency error. Record any pre-existing SemVer warning separately.

- [ ] **Step 5: Commit**

```bash
git add charts/database/templates/database-networkpolicy.yaml charts/database/templates/database-statefulset.yaml tests/chart_helpers.py tests/test_charts.py
git commit -m "fix: restrict Patroni API network access"
```

### Task 3: Minimize Patroni RBAC for Endpoints Mode

**Files:**
- Modify: `charts/database/values.yaml`
- Modify: `charts/database/templates/_helper.tpl`
- Modify: `charts/database/templates/database-role.yaml`
- Modify: `charts/database/templates/database-clusterrole.yaml`
- Modify: `charts/database/templates/database-clusterrolebinding.yaml`
- Create: `charts/database/templates/database-config-service.yaml`
- Modify: `tests/test_charts.py`

**Interfaces:**
- Consumes: `PATRONI_KUBERNETES_USE_ENDPOINTS=true` and `patroni.bypassApiService` (default `false`).
- Produces: precreated `drycc-database-config` headless Service; conditional ClusterRole/ClusterRoleBinding only when bypass is true.

- [ ] **Step 1: Add failing RBAC tests**

Add tests proving the default rendered Role has no ConfigMaps, Services, delete, or deletecollection permissions; Endpoints retain `create/get/list/patch/update/watch`; Pods retain `get/list/patch/update/watch`. Verify the config Service is headless and carries the Patroni app/cluster labels. Verify no ClusterRole or ClusterRoleBinding renders by default, and that `patroni.bypassApiService=true` renders only the `get` rule for Endpoints resourceName `kubernetes` plus the helper env change.

- [ ] **Step 2: Run the focused tests and verify FAIL**

Run: `python3 -m unittest tests.test_charts -v`

Expected: FAIL because the current Role is broad, no config Service exists, and bypass defaults to true.

- [ ] **Step 3: Implement the RBAC changes**

Add `patroni.bypassApiService: false` to values and use it for `PATRONI_KUBERNETES_BYPASS_API_SERVICE`. Add the config Service with `clusterIP: None`. Remove ConfigMaps, runtime Service creation, and delete permissions from the Role. Wrap both cluster-scoped templates in the bypass condition without changing their names.

Document in a template comment that `patronictl remove` now requires separate one-time administrator authorization; do not preserve delete permissions for convenience.

- [ ] **Step 4: Run tests and inspect the rendered diff**

Run: `python3 -m unittest tests.test_charts -v`

Expected: PASS. Inspect default and bypass=true output to ensure no unrelated resources change.

- [ ] **Step 5: Commit**

```bash
git add charts/database/values.yaml charts/database/templates/_helper.tpl charts/database/templates/database-role.yaml charts/database/templates/database-clusterrole.yaml charts/database/templates/database-clusterrolebinding.yaml charts/database/templates/database-config-service.yaml tests/test_charts.py
git commit -m "fix: minimize Patroni Kubernetes permissions"
```

### Task 4: Fix Docker Failure Propagation and Update Contributor Documentation

**Files:**
- Modify: `Dockerfile`
- Modify: `README.md`
- Create: `tests/test_dockerfile.py`

**Interfaces:**
- Consumes: existing build arguments and `install-stack` interface.
- Produces: fail-fast Docker RUN suitable for the later WAL-G installation task; accurate local build instructions.

- [ ] **Step 1: Write failing Dockerfile and documentation tests**

Assert the main RUN starts with `set -ex` before all installation commands, contains one unbroken `&&` chain, has no `set +ex`, `set +eux`, `set -u`, or `set -eux`, and does not hide pip stderr with `2>/dev/null`. Assert README uses canonical `drycc/database` links, `SHORT_NAME=database`, `git-<short-sha>`, no trailing registry slash, and documents `CODENAME` and `DEV_REGISTRY`.

- [ ] **Step 2: Verify the tests fail**

Run: `python3 -m unittest tests.test_dockerfile -v`

Expected: FAIL on the current semicolon, `set +eux`, pip redirection, and stale documentation.

- [ ] **Step 3: Apply the minimal fixes**

Start the RUN with `set -ex;` and keep every subsequent command in the same `&&` chain; remove both `set +ex` and legacy `set +eux` and remove pip stderr suppression. Nounset is intentionally omitted because existing Drycc stack profiles may expand unset path variables as empty; failure propagation and tracing remain mandatory. Do not add WAL-G in this plan.

Rewrite only the affected README development/build sections and links. Use `DRYCC_REGISTRY=example.com` in the example and explain that the Makefile supplies the separator. Do not claim the currently unreachable E2E links are valid.

- [ ] **Step 4: Verify**

Run:

```bash
python3 -m unittest tests.test_dockerfile -v
make info DRYCC_REGISTRY=example.com IMAGE_PREFIX=arschles VERSION=devel
```

Expected: tests PASS; image is `example.com/arschles/database:devel` with no double slash. Do not claim an image build passed unless one is actually run.

- [ ] **Step 5: Commit**

```bash
git add Dockerfile README.md tests/test_dockerfile.py
git commit -m "fix: preserve Docker build failures and update docs"
```

### Task 5: Whole-Plan Verification

**Files:**
- Modify only if a verification failure requires a focused fix within this plan's scope.

- [ ] **Step 1: Run all local tests**

Run:

```bash
python3 -m unittest discover -s tests -v
bash -n rootfs/entrypoint.sh rootfs/usr/share/scripts/backup.sh rootfs/usr/share/scripts/create_bucket rootfs/usr/share/scripts/patroni/post_init.sh
```

Expected: all tests PASS; bash exits 0.

- [ ] **Step 2: Run ShellCheck if available**

Run: `make test-style` with the required `DEV_REGISTRY` environment.

Expected: PASS. If the image/tool is unavailable, report the exact limitation and do not mark this check as passed.

- [ ] **Step 3: Review scope and working tree**

Run: `git diff --check main...HEAD && git status --short`

Expected: no whitespace errors or unintended files. Confirm no Woodpecker, persistence, or image-tag policy changes are present.
