#!/bin/bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=rootfs/usr/share/scripts/wal-g/env.sh
source "${SCRIPT_DIR}/wal-g/env.sh"

if [[ -n "${EXPECTED_PG_MAJOR:-}" && "${EXPECTED_PG_MAJOR}" != "${PG_MAJOR:-}" ]]; then
    echo "backup image PostgreSQL major ${PG_MAJOR:-} does not match the chart's postgres.majorVersion ${EXPECTED_PG_MAJOR}" >&2
    exit 1
fi

export PGHOST="drycc-database"
export PGPORT="5432"
export PGUSER="${DRYCC_DATABASE_REPLICATOR}"
export PGPASSWORD="${DRYCC_DATABASE_REPLICATOR_PASSWORD}"
export PGDATABASE="postgres"

before_list="$(wal-g backup-list --detail --json)"
before_names="$(python3 -c '
import json
import sys

backups = json.load(sys.stdin)
if not isinstance(backups, list):
    raise ValueError("WAL-G backup-list must return a JSON array")
names = []
for backup in backups:
    if not isinstance(backup, dict):
        raise ValueError("WAL-G backup-list entries must be JSON objects")
    name = backup.get("backup_name")
    if not isinstance(name, str) or not name:
        raise ValueError("WAL-G backup-list entry has no valid backup_name")
    names.append(name)
print(json.dumps(names))
' <<<"${before_list}")"

wal-g backup-push --wait-for-archive

after_list="$(wal-g backup-list --detail --json)"
BEFORE_BACKUP_NAMES="${before_names}" python3 -c '
from datetime import datetime
import json
import os
import sys

before_names = set(json.loads(os.environ["BEFORE_BACKUP_NAMES"]))
pg_major = os.environ.get("PG_MAJOR", "")
if not pg_major.isdigit():
    raise ValueError("PG_MAJOR must be a numeric PostgreSQL major version")
pg_major = int(pg_major)
version_lower = pg_major * 10000
version_upper = version_lower + 10000
backups = json.load(sys.stdin)
if not isinstance(backups, list):
    raise ValueError("WAL-G backup-list must return a JSON array")
completed = []
for backup in backups:
    if not isinstance(backup, dict):
        raise ValueError("WAL-G backup-list entries must be JSON objects")
    name = backup.get("backup_name")
    if not isinstance(name, str) or not name or name in before_names:
        continue
    finish_time = backup.get("finish_time")
    if not isinstance(finish_time, str) or not finish_time.strip():
        continue
    try:
        datetime.fromisoformat(
            finish_time[:-1] + "+00:00" if finish_time.endswith("Z") else finish_time
        )
    except ValueError:
        continue
    pg_version = backup.get("pg_version")
    if (
        not isinstance(pg_version, int)
        or isinstance(pg_version, bool)
        or not version_lower <= pg_version < version_upper
    ):
        continue
    completed.append((name, finish_time))
if not completed:
    raise ValueError(
        "no previously unseen WAL-G backup has a valid finish_time and "
        f"PostgreSQL {pg_major} numeric pg_version "
        f"({version_lower}-{version_upper - 1})"
    )
for name, finish_time in completed:
    print(
        f"Completed new WAL-G backup {name} at {finish_time} "
        f"(PostgreSQL {pg_major} numeric pg_version)"
    )
' <<<"${after_list}"

verify_output="$(wal-g wal-verify integrity timeline --json)"
python3 -c '
import json
import sys

result = json.load(sys.stdin)
if not isinstance(result, dict):
    raise ValueError("WAL-G wal-verify must return a JSON object")
for check in ("integrity", "timeline"):
    check_result = result.get(check)
    if not isinstance(check_result, dict):
        raise ValueError(f"WAL-G wal-verify {check} result must be a JSON object")
    if check_result.get("status") != "OK":
        raise ValueError(f"WAL-G wal-verify {check} status must be OK")
' <<<"${verify_output}"
printf '%s\n' "${verify_output}"
wal-g delete retain FULL "${RETAIN_FULL_BACKUPS}" --use-sentinel-time --confirm
wal-g backup-list --detail --json
