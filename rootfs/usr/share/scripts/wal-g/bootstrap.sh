#!/bin/bash
set -euo pipefail

datadir=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --scope=*)
            ;;
        --datadir=*)
            datadir="${1#*=}"
            ;;
        *)
            echo "WAL-G bootstrap received an unexpected argument" >&2
            exit 2
            ;;
    esac
    shift
done

if [[ -z "${PGDATA:-}" ]]; then
    echo "WAL-G bootstrap requires PGDATA to be nonempty" >&2
    exit 1
fi
if [[ -z "$datadir" ]]; then
    echo "WAL-G bootstrap requires --datadir to be nonempty" >&2
    exit 1
fi

canonical_pgdata="$(realpath -m -- "$PGDATA")"
canonical_datadir="$(realpath -m -- "$datadir")"
if [[ "$canonical_datadir" == "/" || "$canonical_datadir" == "/data" ]]; then
    echo "WAL-G bootstrap refuses unsafe datadir: $datadir" >&2
    exit 1
fi
if [[ "$canonical_datadir" != "$canonical_pgdata" ]]; then
    echo "WAL-G bootstrap datadir must match PGDATA" >&2
    exit 1
fi

restore_prefix="${WALG_RESTORE_S3_PREFIX:-}"
if [[ -z "${restore_prefix//[[:space:]]/}" ]]; then
    echo "WALG_RESTORE_S3_PREFIX must be nonempty" >&2
    exit 1
fi

WALG_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=rootfs/usr/share/scripts/wal-g/env.sh
source "${WALG_SCRIPT_DIR}/env.sh"

for prefix_name in WALG_RESTORE_S3_PREFIX WALG_S3_PREFIX; do
    prefix="${!prefix_name}"
    if [[ "$prefix" =~ ^[[:space:]] || "$prefix" =~ [[:space:]]$ ]] || [[ "$prefix" == */ ]]; then
        echo "$prefix_name must be canonical: no surrounding whitespace or trailing slash" >&2
        exit 1
    fi
done
unset prefix_name prefix

if [[ "$restore_prefix" == "$WALG_S3_PREFIX" ]]; then
    echo "WALG_RESTORE_S3_PREFIX must differ from WALG_S3_PREFIX" >&2
    exit 1
fi

backup_name="${WALG_RESTORE_BACKUP_NAME:-LATEST}"
target_time="${WALG_RESTORE_TARGET_TIME:-}"
if [[ -n "$target_time" ]]; then
    if [[ -z "$backup_name" || "$backup_name" == "LATEST" ]]; then
        echo "WALG_RESTORE_BACKUP_NAME must name a specific backup for PITR" >&2
        exit 1
    fi

    # Reject naive or malformed targets before contacting the source repository.
    python3 - "$target_time" <<'PY'
from datetime import datetime
import sys

value = sys.argv[1]
try:
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("a timezone is required")
except (ValueError, OverflowError) as error:
    print(f"Invalid WALG_RESTORE_TARGET_TIME: {error}", file=sys.stderr)
    sys.exit(1)
PY

    backup_list="$(WALG_S3_PREFIX="$restore_prefix" wal-g backup-list --detail --json)"
    python3 -c '
import json
from datetime import datetime
import re
import sys


def parse_time(value, field, require_rfc3339=False):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a nonempty RFC3339 timestamp")
    if require_rfc3339 and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})",
        value,
    ) is None:
        raise ValueError(f"invalid RFC3339 {field}: {value!r}")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except (ValueError, OverflowError) as error:
        raise ValueError(f"invalid {field}: {value!r}") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed


try:
    document = json.load(sys.stdin)
    if not isinstance(document, list):
        raise ValueError("backup-list JSON must be an array")
    matches = [
        record
        for record in document
        if isinstance(record, dict) and record.get("backup_name") == sys.argv[1]
    ]
    if not matches:
        raise ValueError(f"backup not found: {sys.argv[1]}")
    finish_time = parse_time(
        matches[0].get("finish_time"), "backup finish_time", require_rfc3339=True
    )
    target_time = parse_time(sys.argv[2], "WALG_RESTORE_TARGET_TIME")
    if target_time <= finish_time:
        raise ValueError(
            "WALG_RESTORE_TARGET_TIME must be later than the selected backup finish_time"
        )
except (TypeError, ValueError, OverflowError) as error:
    print(f"WAL-G PITR validation failed: {error}", file=sys.stderr)
    sys.exit(1)
' "$backup_name" "$target_time" <<<"$backup_list"
fi

WALG_S3_PREFIX="$restore_prefix" wal-g backup-fetch "$datadir" "$backup_name"

if [[ ! -s "$datadir/PG_VERSION" ]]; then
    echo "WAL-G backup-fetch did not restore a nonempty PG_VERSION" >&2
    exit 1
fi
