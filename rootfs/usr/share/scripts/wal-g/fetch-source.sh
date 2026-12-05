#!/bin/bash
set -euo pipefail

WALG_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=rootfs/usr/share/scripts/wal-g/env.sh
source "${WALG_SCRIPT_DIR}/env.sh"

export WALG_S3_PREFIX="${WALG_RESTORE_S3_PREFIX:?WALG_RESTORE_S3_PREFIX must be nonempty}"
exec "${WALG_SCRIPT_DIR}/fetch.sh" "$@"
