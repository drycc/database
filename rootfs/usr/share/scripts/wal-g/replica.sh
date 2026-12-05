#!/bin/bash
set -euo pipefail

datadir=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --scope=*|--role=*|--connstring=*)
            ;;
        --datadir=*)
            datadir="${1#*=}"
            ;;
        *)
            echo "WAL-G replica received an unexpected argument" >&2
            exit 2
            ;;
    esac
    shift
done

if [[ -z "${PGDATA:-}" ]]; then
    echo "WAL-G replica requires PGDATA to be nonempty" >&2
    exit 1
fi
if [[ -z "$datadir" ]]; then
    echo "WAL-G replica requires --datadir to be nonempty" >&2
    exit 1
fi

canonical_pgdata="$(realpath -m -- "$PGDATA")"
canonical_datadir="$(realpath -m -- "$datadir")"
if [[ "$canonical_datadir" == "/" || "$canonical_datadir" == "/data" ]]; then
    echo "WAL-G replica refuses unsafe datadir: $datadir" >&2
    exit 1
fi
if [[ "$canonical_datadir" != "$canonical_pgdata" ]]; then
    echo "WAL-G replica datadir must match PGDATA" >&2
    exit 1
fi

WALG_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=rootfs/usr/share/scripts/wal-g/env.sh
source "${WALG_SCRIPT_DIR}/env.sh"

wal-g backup-fetch "$datadir" LATEST

if [[ ! -s "$datadir/PG_VERSION" ]]; then
    echo "WAL-G backup-fetch did not restore a nonempty PG_VERSION" >&2
    exit 1
fi
