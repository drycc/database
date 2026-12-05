#!/bin/bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=rootfs/usr/share/scripts/wal-g/env.sh
source "${SCRIPT_DIR}/wal-g/env.sh"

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
        or not 180000 <= pg_version < 190000
    ):
        continue
    completed.append((name, finish_time))
if not completed:
    raise ValueError(
        "no previously unseen WAL-G backup has a valid finish_time and "
        "PostgreSQL 18 numeric pg_version (180000-189999)"
    )
for name, finish_time in completed:
    print(
        f"Completed new WAL-G backup {name} at {finish_time} "
        "(PostgreSQL 18 numeric pg_version)"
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
