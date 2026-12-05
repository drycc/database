#!/usr/bin/env python3
"""Validate, back up, and adopt Patroni's config Service for one Helm release."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile


SERVICE_NAME = "drycc-database-config"
MANAGED_BY = "app.kubernetes.io/managed-by"
RELEASE_NAME = "meta.helm.sh/release-name"
RELEASE_NAMESPACE = "meta.helm.sh/release-namespace"
EXPECTED_LABELS = {
    "app": "drycc-database",
    "cluster-name": "drycc-database",
}


class AdoptionError(Exception):
    """A validation or Kubernetes operation prevented safe adoption."""


def kubectl(context, namespace, arguments, failure_description):
    command = [
        "kubectl",
        "--context",
        context,
        "--namespace",
        namespace,
        *arguments,
    ]
    try:
        result = subprocess.run(
            command,
            text=True,
            capture_output=True,
            check=False,
        )
    except OSError as error:
        raise AdoptionError(f"could not execute kubectl: {error}") from error
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise AdoptionError(
            f"{failure_description} (kubectl exited {result.returncode}): {detail}"
        )
    return result.stdout


def get_service(context, namespace, failure_description="could not read Service"):
    output = kubectl(
        context,
        namespace,
        ["get", "service", SERVICE_NAME, "-o", "json"],
        failure_description,
    )
    try:
        service = json.loads(output)
    except json.JSONDecodeError as error:
        raise AdoptionError(f"{failure_description}: invalid JSON: {error}") from error
    if not isinstance(service, dict):
        raise AdoptionError("refusing adoption: kubectl did not return an object")
    return service


def validate_service(service, namespace):
    """Accept only the headless, selector-free Service Patroni creates."""

    def refuse(reason):
        raise AdoptionError(f"refusing adoption: {reason}")

    if service.get("apiVersion") != "v1" or service.get("kind") != "Service":
        refuse("the object is not a v1 Service")
    metadata = service.get("metadata")
    spec = service.get("spec")
    if not isinstance(metadata, dict) or not isinstance(spec, dict):
        refuse("metadata or spec is missing")
    if metadata.get("name") != SERVICE_NAME:
        refuse(f"metadata.name is not {SERVICE_NAME}")
    if metadata.get("namespace") != namespace:
        refuse(f"metadata.namespace is not {namespace}")
    if not metadata.get("resourceVersion"):
        refuse("metadata.resourceVersion is missing")

    labels = metadata.get("labels")
    if not isinstance(labels, dict):
        refuse("Patroni labels are missing")
    for name, expected in EXPECTED_LABELS.items():
        if labels.get(name) != expected:
            refuse(f"label {name} must be {expected}")

    if spec.get("clusterIP") != "None":
        refuse("spec.clusterIP must be None (headless)")
    if "clusterIPs" in spec and spec["clusterIPs"] != ["None"]:
        refuse("spec.clusterIPs must contain only None")
    if "selector" in spec:
        refuse("spec.selector must be absent")
    if spec.get("type", "ClusterIP") != "ClusterIP":
        refuse("spec.type must be ClusterIP")


def ownership_metadata(service):
    metadata = service["metadata"]
    labels = metadata.get("labels") or {}
    annotations = metadata.get("annotations") or {}
    if not isinstance(labels, dict) or not isinstance(annotations, dict):
        raise AdoptionError("refusing adoption: invalid metadata labels/annotations")
    return labels, annotations


def check_ownership(service, release, namespace):
    labels, annotations = ownership_metadata(service)
    expected = {
        "label " + MANAGED_BY: (labels.get(MANAGED_BY), "Helm"),
        "annotation " + RELEASE_NAME: (annotations.get(RELEASE_NAME), release),
        "annotation " + RELEASE_NAMESPACE: (
            annotations.get(RELEASE_NAMESPACE),
            namespace,
        ),
    }
    for description, (actual, wanted) in expected.items():
        if actual is not None and actual != wanted:
            raise AdoptionError(
                f"refusing to overwrite foreign ownership: {description} is "
                f"{actual!r}, not {wanted!r}"
            )
    return all(actual == wanted for actual, wanted in expected.values())


def write_backup(service, backup_dir):
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=f"{SERVICE_NAME}.{service['metadata']['namespace']}.",
            suffix=".json",
            dir=backup_dir,
            delete=False,
        ) as backup:
            json.dump(service, backup, indent=2, sort_keys=True)
            backup.write("\n")
            backup_path = Path(backup.name)
    except OSError as error:
        raise AdoptionError(f"could not write Service backup: {error}") from error
    print(f"Service backup written to {backup_path}")
    return backup_path


def ownership_patch(service, release, namespace):
    labels, annotations = ownership_metadata(service)
    operations = [
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": service["metadata"]["resourceVersion"],
        }
    ]
    if MANAGED_BY not in labels:
        operations.append(
            {
                "op": "add",
                "path": "/metadata/labels/app.kubernetes.io~1managed-by",
                "value": "Helm",
            }
        )
    if not service["metadata"].get("annotations"):
        operations.append(
            {
                "op": "add",
                "path": "/metadata/annotations",
                "value": {RELEASE_NAME: release, RELEASE_NAMESPACE: namespace},
            }
        )
    else:
        if RELEASE_NAME not in annotations:
            operations.append(
                {
                    "op": "add",
                    "path": "/metadata/annotations/meta.helm.sh~1release-name",
                    "value": release,
                }
            )
        if RELEASE_NAMESPACE not in annotations:
            operations.append(
                {
                    "op": "add",
                    "path": "/metadata/annotations/meta.helm.sh~1release-namespace",
                    "value": namespace,
                }
            )
    return operations


def adopt(context, namespace, release, backup_dir):
    service = get_service(context, namespace)
    validate_service(service, namespace)
    if check_ownership(service, release, namespace):
        print(f"Service {SERVICE_NAME} is already owned by Helm release {release}")
        return

    backup_path = write_backup(service, backup_dir)
    patch = ownership_patch(service, release, namespace)
    kubectl(
        context,
        namespace,
        [
            "patch",
            "service",
            SERVICE_NAME,
            "--type=json",
            "--patch",
            json.dumps(patch, separators=(",", ":")),
        ],
        "Service patch failed; no Helm upgrade was attempted",
    )

    try:
        adopted = get_service(
            context,
            namespace,
            failure_description="could not verify adopted Service",
        )
        validate_service(adopted, namespace)
        if adopted["metadata"].get("uid") != service["metadata"].get("uid"):
            raise AdoptionError("Service UID changed during adoption")
        if adopted["spec"] != service["spec"]:
            raise AdoptionError("Service spec changed during metadata-only adoption")
        if not check_ownership(adopted, release, namespace):
            raise AdoptionError("Helm ownership metadata is incomplete after patching")
    except AdoptionError as error:
        raise AdoptionError(
            f"could not verify adopted Service; backup is {backup_path}: {error}"
        ) from error
    print(f"Service {SERVICE_NAME} adopted and verified for Helm release {release}")


def parse_args(arguments):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True, help="explicit kubectl context")
    parser.add_argument("--namespace", required=True, help="Helm release namespace")
    parser.add_argument("--release", required=True, help="actual Helm release name")
    parser.add_argument(
        "--backup-dir",
        type=Path,
        required=True,
        help="directory for the pre-adoption Service JSON backup",
    )
    return parser.parse_args(arguments)


def main(arguments=None):
    args = parse_args(arguments)
    try:
        adopt(args.context, args.namespace, args.release, args.backup_dir)
    except AdoptionError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
