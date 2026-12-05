#!/bin/bash

# Validate and translate the storage environment shared by every WAL-G command.
for _walg_variable in \
    DRYCC_STORAGE_BUCKET \
    DRYCC_STORAGE_ACCESSKEY \
    DRYCC_STORAGE_SECRETKEY \
    DRYCC_STORAGE_ENDPOINT; do
    if [[ -z "${!_walg_variable:-}" ]]; then
        echo "WAL-G requires ${_walg_variable} to be nonempty" >&2
        exit 1
    fi
done
unset _walg_variable

export AWS_ACCESS_KEY_ID="${DRYCC_STORAGE_ACCESSKEY}"
export AWS_SECRET_ACCESS_KEY="${DRYCC_STORAGE_SECRETKEY}"
export AWS_ENDPOINT="${DRYCC_STORAGE_ENDPOINT}"
export AWS_S3_FORCE_PATH_STYLE="${DRYCC_STORAGE_PATH_STYLE:-true}"
export AWS_REGION="${AWS_REGION:-us-east-1}"
export WALG_PREVENT_WAL_OVERWRITE="${WALG_PREVENT_WAL_OVERWRITE:-true}"

# A chart- or operator-supplied repository is authoritative. Derive one only
# for callers that have not supplied WALG_S3_PREFIX.
if [[ -z "${WALG_S3_PREFIX:-}" ]]; then
    for _walg_variable in PATRONI_KUBERNETES_NAMESPACE PATRONI_SCOPE PG_MAJOR; do
        if [[ -z "${!_walg_variable:-}" ]]; then
            echo "WAL-G requires ${_walg_variable} when WALG_S3_PREFIX is empty" >&2
            exit 1
        fi
    done
    unset _walg_variable
    export WALG_S3_PREFIX="s3://${DRYCC_STORAGE_BUCKET}/${PATRONI_KUBERNETES_NAMESPACE}/${PATRONI_SCOPE}/pg${PG_MAJOR}"
fi
