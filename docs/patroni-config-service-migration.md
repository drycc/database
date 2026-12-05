# Adopt an Existing Patroni Config Service Before Upgrade

## When this is required

The database chart now manages the `drycc-database-config` Service that Patroni 4.1.5 previously created at runtime in Endpoints mode. An existing Patroni-created Service normally has no Helm ownership metadata. Upgrading such a release without adopting the Service can fail with an existing-resource/ownership conflict.

Complete this procedure **once per existing Helm release before the first upgrade to a chart containing `templates/database-config-service.yaml`**. It is not needed for a fresh installation. The later WAL-G migration also requires this step before its first chart upgrade.

The procedure does not delete or recreate the Service, change its selector or ClusterIP, restart Patroni, or restore data. It only validates the resource, saves a backup, adds ownership metadata for the actual release, and verifies the result.

## Safety properties

Use the reviewed executable helper at `charts/database/scripts/adopt_config_service.py`; do not blindly label every matching Service and do not use a force-conflicts ownership workaround. The helper requires an explicit kubectl context, namespace, and Helm release name. It exits without patching when the object is not exactly the expected resource:

- a `v1` Service named `drycc-database-config` in the selected namespace;
- headless (`spec.clusterIP: None`, and `clusterIPs` contains only `None` when present);
- no `spec.selector` field, including an empty selector;
- default/`ClusterIP` Service type;
- Patroni labels `app: drycc-database` and `cluster-name: drycc-database`.

It also refuses to overwrite ownership belonging to another Helm release, namespace, or manager. After validation it writes a unique mode-0600 JSON backup in the requested backup directory. Only after that backup succeeds does it add:

- label `app.kubernetes.io/managed-by: Helm`;
- annotation `meta.helm.sh/release-name: <actual release>`;
- annotation `meta.helm.sh/release-namespace: <actual namespace>`.

These are the standard Helm ownership fields supported by Helm 3 and Helm 4. The JSON Patch first tests the observed `resourceVersion`, so a concurrent replacement/update causes the patch to fail instead of adopting an unreviewed object. The helper re-reads the Service and checks its UID, complete spec, and ownership metadata before reporting success. An already correctly owned Service is a no-op.

## Procedure

1. Select the intended context and determine the **actual** existing release name and namespace. Do not assume the context or release name:

   ```console
   CONTEXT="explicit-context"
   NAMESPACE="release-namespace"
   RELEASE="actual-release-name"
   BACKUP_DIR="/path/to/persistent-backup-directory"
   kubectl config get-contexts
   helm list --all-namespaces --kube-context "$CONTEXT"
   ```

   Confirm the `helm list` output matches the selected variables. The operator identity needs `get` and `patch` on this one Service. Python 3, kubectl, and Helm must be installed locally.

2. Inspect the candidate and save the output with the job/change record:

   ```console
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" \
     get service drycc-database-config -o yaml
   ```

   If the Service is absent, do not create a placeholder merely to pass adoption. Confirm whether this is an existing Patroni deployment and investigate its configuration first. If any validation described above fails, stop and reconcile the resource manually; do not weaken the helper or override foreign ownership.

3. Validate, back up, and adopt the Service:

   ```console
   python3 charts/database/scripts/adopt_config_service.py \
     --context "$CONTEXT" \
     --namespace "$NAMESPACE" \
     --release "$RELEASE" \
     --backup-dir "$BACKUP_DIR"
   ```

   A nonzero result means the upgrade is not authorized to proceed. Preserve the helper output and any backup path it prints. A patch or verification failure must be resolved before retrying; do not delete the Service to bypass the failure.

4. Confirm the adopted metadata and retain the pre-adoption JSON backup:

   ```console
   kubectl --context "$CONTEXT" --namespace "$NAMESPACE" \
     get service drycc-database-config \
     -o jsonpath='{.metadata.uid}{"\n"}{.metadata.labels}{"\n"}{.metadata.annotations}{"\n"}'
   ```

   The UID must match the pre-adoption object, the Service must remain headless and selector-free, and the ownership values must name this exact release and namespace.

5. Perform the normal reviewed chart upgrade with the release's approved values and image settings. For example, after preparing the chart dependencies:

   ```console
   VALUES_FILE="/path/to/approved-release-values.yaml"
   helm dependency build charts/database
   helm upgrade "$RELEASE" charts/database \
     --namespace "$NAMESPACE" --kube-context "$CONTEXT" \
     -f "$VALUES_FILE"
   ```

   Do not substitute another values file or change image/persistence policy as part of adoption. Confirm the Service still has the same UID, `clusterIP: None`, no selector, and the expected Patroni labels after the upgrade.

## Separate authorization for `patronictl remove`

The runtime database ServiceAccount no longer has the Endpoints `delete`/`deletecollection` permissions (or ConfigMap permissions) needed for a complete `patronictl remove` operation. Running that destructive command with the database Pod identity is therefore intentionally insufficient.

If an administrator explicitly needs to remove an entire Patroni cluster, a separate administrator-controlled identity must receive a **one-time, narrowly scoped authorization** for only the required resources and cluster scope. The administrator must verify the target and backups, perform the removal outside the database runtime identity, and revoke the authorization immediately afterward. Never restore standing delete permissions to the runtime ServiceAccount or mount a broad cluster-admin credential into the database Pod for convenience.
