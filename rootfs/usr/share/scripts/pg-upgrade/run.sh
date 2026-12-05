#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OLD_INSTALL_DIR="${OLD_INSTALL_DIR:-/upgrade/old}"

set +e
detect_output="$("${SCRIPT_DIR}/detect.sh")"
detect_status=$?
set -e

printf '%s\n' "$detect_output"

case "$detect_status" in
    0)
        exit 0
        ;;
    10)
        ;;
    *)
        exit "$detect_status"
        ;;
esac

source_major="$(sed -n 's/^source_major=//p' <<<"$detect_output")"
source_dir="$(sed -n 's/^source_dir=//p' <<<"$detect_output")"
target_major="$(sed -n 's/^target_major=//p' <<<"$detect_output")"
target_dir="$(sed -n 's/^target_dir=//p' <<<"$detect_output")"

if [[ -z "$source_major" || -z "$source_dir" || -z "$target_major" || -z "$target_dir" ]]; then
    echo "detect.sh did not report complete upgrade coordinates" >&2
    exit 20
fi
if [[ -e "${source_dir}/postmaster.pid" ]]; then
    echo "source PostgreSQL is still running: ${source_dir}/postmaster.pid" >&2
    exit 20
fi
if [[ ! -f "${OLD_INSTALL_DIR}/bindir.txt" ]]; then
    echo "old PostgreSQL installation is missing; prepare.sh did not run" >&2
    exit 30
fi

old_bindir="$(tr -d '[:space:]' < "${OLD_INSTALL_DIR}/bindir.txt")"
new_bindir="$(pg_config --bindir)"

control_data="$("${old_bindir}/pg_controldata" "$source_dir")"
if ! grep -Eq '^Database cluster state:[[:space:]]+shut down$' <<<"$control_data"; then
    echo "source PostgreSQL was not cleanly shut down: ${source_dir}" >&2
    exit 20
fi

wal_segment_bytes="$(sed -n 's/^Bytes per WAL segment:[[:space:]]*//p' <<<"$control_data" | head -n 1)"
checksum_version="$(sed -n 's/^Data page checksum version:[[:space:]]*//p' <<<"$control_data" | head -n 1)"

if [[ ! "$wal_segment_bytes" =~ ^[0-9]+$ ]] \
    || (( wal_segment_bytes < 1048576 )) \
    || (( wal_segment_bytes % 1048576 != 0 )); then
    echo "could not determine the source WAL segment size" >&2
    exit 20
fi
wal_segment_mb=$((wal_segment_bytes / 1048576))

initdb_arguments=(
    -D "$target_dir"
    --username=postgres
    --encoding=UTF8
    --locale="${LANG:-C.UTF-8}"
    "--wal-segsize=${wal_segment_mb}"
)
if [[ "$checksum_version" != "0" ]]; then
    initdb_arguments+=(--data-checksums)
fi

echo "creating PostgreSQL ${target_major} data directory at ${target_dir}"
initdb "${initdb_arguments[@]}"

if [[ -f "${source_dir}/patroni.dynamic.json" ]]; then
    cp -a "${source_dir}/patroni.dynamic.json" "${target_dir}/patroni.dynamic.json"
fi

upgrade_root="$(dirname "$OLD_INSTALL_DIR")"
upgrade_hba="${upgrade_root}/pg_hba_upgrade.conf"
cat > "$upgrade_hba" <<'EOF'
local all all trust
local replication all trust
host all all 127.0.0.1/32 trust
host all all ::1/128 trust
EOF
chmod 600 "$upgrade_hba"

old_options="-c archive_mode=off -c hba_file=${upgrade_hba}"
new_options="-c archive_mode=off -c hba_file=${upgrade_hba}"

cd "$target_dir"

echo "checking pg_upgrade compatibility"
pg_upgrade \
    --check \
    --username postgres \
    --old-bindir "$old_bindir" \
    --new-bindir "$new_bindir" \
    --old-datadir "$source_dir" \
    --new-datadir "$target_dir" \
    --old-options "$old_options" \
    --new-options "$new_options"

method="${PG_UPGRADE_METHOD:-link}"
case "$method" in
    link|copy|clone)
        ;;
    *)
        echo "PG_UPGRADE_METHOD must be one of link, copy, or clone" >&2
        exit 20
        ;;
esac

echo "running pg_upgrade --${method}"
pg_upgrade \
    "--${method}" \
    --username postgres \
    --old-bindir "$old_bindir" \
    --new-bindir "$new_bindir" \
    --old-datadir "$source_dir" \
    --new-datadir "$target_dir" \
    --old-options "$old_options" \
    --new-options "$new_options"

touch "${target_dir}/.upgrade-complete"
echo "major upgrade ${source_major} -> ${target_major} completed"