#!/bin/bash
set -euo pipefail

WALG_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=rootfs/usr/share/scripts/wal-g/env.sh
source "${WALG_SCRIPT_DIR}/env.sh"

status=0
timeout "${WALG_WAL_FETCH_TIMEOUT}" wal-g wal-fetch "$1" "$2" || status=$?
if [[ $status -eq 0 || $status -eq 74 ]]; then
    exit "$status"
fi

# PostgreSQL must retry storage/timeout failures instead of treating them as
# the normal end of the WAL archive.
exit 126
