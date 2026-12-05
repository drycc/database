#!/usr/bin/env bash
set -Eeuo pipefail

# Exit codes are part of the upgrade Job contract:
#   0  no major upgrade is required
#   10 a major upgrade is required
#   20 the data directory state is ambiguous or unsafe
#   21 the target major would be a downgrade

PGDATA_ROOT="${PGDATA_ROOT:-/data}"
TARGET_PG_MAJOR="${TARGET_PG_MAJOR:-${PG_MAJOR:-}}"

if [[ -z "$TARGET_PG_MAJOR" ]]; then
    echo "TARGET_PG_MAJOR or PG_MAJOR must be set" >&2
    exit 20
fi
if [[ ! "$TARGET_PG_MAJOR" =~ ^[0-9]+$ ]]; then
    echo "invalid target PostgreSQL major: $TARGET_PG_MAJOR" >&2
    exit 20
fi

target_dir="${PGDATA_ROOT}/${TARGET_PG_MAJOR}"

data_version_files=()
while IFS= read -r version_file; do
    [[ -n "$version_file" ]] || continue
    data_version_files+=("$version_file")
done < <(find "$PGDATA_ROOT" -mindepth 2 -maxdepth 2 -type f -name PG_VERSION -print 2>/dev/null | sort)

if [[ -f "${target_dir}/PG_VERSION" ]]; then
    printf 'action=none\nactive_major=%s\nactive_dir=%s\ntarget_major=%s\n' \
        "$(tr -d '[:space:]' < "${target_dir}/PG_VERSION")" "$target_dir" "$TARGET_PG_MAJOR"
    exit 0
fi

if [[ ${#data_version_files[@]} -eq 0 ]]; then
    printf 'action=none\ntarget_major=%s\n' "$TARGET_PG_MAJOR"
    exit 0
fi

if [[ -d "$target_dir" ]]; then
    echo "target data directory is incomplete: $target_dir" >&2
    exit 20
fi

if [[ ${#data_version_files[@]} -gt 1 ]]; then
    echo "multiple PostgreSQL data directories found: ${data_version_files[*]}" >&2
    exit 20
fi

version_file="${data_version_files[0]}"
source_dir="$(dirname "$version_file")"
source_major="$(tr -d '[:space:]' < "$version_file")"

if [[ ! "$source_major" =~ ^[0-9]+$ ]]; then
    echo "invalid PostgreSQL major in ${version_file}: ${source_major}" >&2
    exit 20
fi

if (( source_major == TARGET_PG_MAJOR )); then
    printf 'action=none\nactive_major=%s\nactive_dir=%s\ntarget_major=%s\n' \
        "$source_major" "$source_dir" "$TARGET_PG_MAJOR"
    exit 0
fi

if (( source_major > TARGET_PG_MAJOR )); then
    echo "refusing downgrade from PostgreSQL ${source_major} to ${TARGET_PG_MAJOR}" >&2
    exit 21
fi

printf 'action=upgrade\nsource_major=%s\nsource_dir=%s\ntarget_major=%s\ntarget_dir=%s\n' \
    "$source_major" "$source_dir" "$TARGET_PG_MAJOR" "$target_dir"
exit 10