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
source_minor="${SOURCE_PG_MINOR:-}"

if [[ -z "$source_minor" ]]; then
    echo "SOURCE_PG_MINOR is required to install the source PostgreSQL stack" >&2
    exit 30
fi
if [[ ! "$source_minor" =~ ^[0-9]+$ ]]; then
    echo "SOURCE_PG_MINOR must be a numeric PostgreSQL minor version" >&2
    exit 30
fi

if [[ -z "$source_major" || -z "$source_dir" ]]; then
    echo "detect.sh did not report a source data directory" >&2
    exit 20
fi
if [[ -e "${source_dir}/postmaster.pid" ]]; then
    echo "source PostgreSQL is still running: ${source_dir}/postmaster.pid" >&2
    exit 20
fi

echo "installing PostgreSQL ${source_major}.${source_minor} for pg_upgrade"
install-stack postgresql "${source_major}.${source_minor}"
# install-stack writes the shared stack profile; source it so pg_config and
# pg_controldata resolve to the source installation for the rest of this script.
if command -v init-stack >/dev/null 2>&1; then
    set +u
    # shellcheck source=/dev/null
    . "$(command -v init-stack)"
    set -u
fi

old_bindir="$(pg_config --bindir)"
old_pkglibdir="$(pg_config --pkglibdir)"
old_sharedir="$(pg_config --sharedir)"

for path in "$old_bindir" "$old_pkglibdir" "$old_sharedir"; do
    if [[ ! -d "$path" ]]; then
        echo "pg_config reported a missing PostgreSQL directory: $path" >&2
        exit 30
    fi
done

rm -rf "$OLD_INSTALL_DIR"
mkdir -p "$OLD_INSTALL_DIR"

copy_install_dir() {
    local source_path="$1"
    local destination="${OLD_INSTALL_DIR}${source_path}"
    mkdir -p "$destination"
    cp -a "${source_path}/." "$destination"
}

copy_install_dir "$old_bindir"
copy_install_dir "$old_pkglibdir"
copy_install_dir "$old_sharedir"

printf '%s\n' "${OLD_INSTALL_DIR}${old_bindir}" > "${OLD_INSTALL_DIR}/bindir.txt"

control_data="$("${old_bindir}/pg_controldata" "$source_dir")"
if ! grep -Eq '^Database cluster state:[[:space:]]+shut down$' <<<"$control_data"; then
    echo "source PostgreSQL was not cleanly shut down: ${source_dir}" >&2
    exit 20
fi

if [[ "$(id -u)" -eq 0 ]]; then
    chown -R 1000:1000 "$OLD_INSTALL_DIR"
fi

echo "prepared PostgreSQL ${source_major} in ${OLD_INSTALL_DIR}"