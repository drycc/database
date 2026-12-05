#!/usr/bin/env bash
set -Eeu

parse_csv() {
  local csv="$1"
  local variable_name="$2"
  local -n entries_ref="$3"
  local entry
  local last

  while true; do
    last=false
    if [[ "$csv" == *,* ]]; then
      entry="${csv%%,*}"
      csv="${csv#*,}"
    else
      entry="$csv"
      last=true
    fi

    entry="${entry#"${entry%%[![:space:]]*}"}"
    entry="${entry%"${entry##*[![:space:]]}"}"
    if [[ -z "$entry" ]]; then
      printf '%s contains an empty entry\n' "$variable_name" >&2
      return 1
    fi
    entries_ref+=("$entry")

    if [[ "$last" == true ]]; then
      break
    fi
  done
}

if [[ -n "${DRYCC_DATABASE_USER:-}" && -n "${DRYCC_DATABASE_PASSWORD:-}" ]]; then
  declare -a databases=()
  declare -a extensions=()
  parse_csv "${DRYCC_DATABASE_INIT_NAMES:-}" DRYCC_DATABASE_INIT_NAMES databases
  if [[ -n "${DRYCC_DATABASE_EXTENSIONS:-}" ]]; then
    parse_csv "$DRYCC_DATABASE_EXTENSIONS" DRYCC_DATABASE_EXTENSIONS extensions
  fi

  export DRYCC_DATABASE_USER DRYCC_DATABASE_PASSWORD
  printf 'Creating user %s\n' "$DRYCC_DATABASE_USER"
  psql -X -w -v ON_ERROR_STOP=1 "$1" <<'SQL'
\getenv app_user DRYCC_DATABASE_USER
\getenv app_password DRYCC_DATABASE_PASSWORD
SELECT format('CREATE ROLE %I WITH LOGIN', :'app_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'app_user')
\gexec
SET log_statement TO none;
SET log_min_duration_statement TO -1;
SET log_min_error_statement TO panic;
SET pg_stat_statements.track_utility TO off;
ALTER ROLE :"app_user" WITH LOGIN ENCRYPTED PASSWORD :'app_password';
RESET log_statement;
RESET log_min_duration_statement;
RESET log_min_error_statement;
RESET pg_stat_statements.track_utility;
GRANT pg_monitor TO :"app_user";
SQL

  for dbname in "${databases[@]}"; do
    printf 'Creating database %s\n' "$dbname"
    DRYCC_DATABASE_NAME="$dbname" psql -X -w -v ON_ERROR_STOP=1 "$1" <<'SQL'
\getenv app_user DRYCC_DATABASE_USER
\getenv app_database DRYCC_DATABASE_NAME
SELECT format('CREATE DATABASE %I OWNER %I', :'app_database', :'app_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'app_database')
\gexec
ALTER DATABASE :"app_database" OWNER TO :"app_user";
SQL

    for extension in "${extensions[@]}"; do
      printf 'Creating extension %s\n' "$extension"
      DRYCC_DATABASE_NAME="$dbname" DRYCC_DATABASE_EXTENSION="$extension" \
        psql -X -w -v ON_ERROR_STOP=1 "$1" <<'SQL'
\getenv app_database DRYCC_DATABASE_NAME
\getenv app_extension DRYCC_DATABASE_EXTENSION
\connect :"app_database"
CREATE EXTENSION IF NOT EXISTS :"app_extension";
SQL
    done
  done
else
  echo "Skipping user creation"
  echo "Skipping database creation"
fi

if [[ -z "${DRYCC_DATABASE_REPLICATOR:-}" ]]; then
  echo "DRYCC_DATABASE_REPLICATOR must be nonempty" >&2
  exit 1
fi
export DRYCC_DATABASE_REPLICATOR
# Patroni 4.1.5 reconciles this role after post_bootstrap. Create the configured
# replicator if needed so the minimum remote-backup privilege also exists on a
# fresh cluster; Patroni subsequently aligns its login password and attributes.
psql -X -w -v ON_ERROR_STOP=1 "$1" <<'SQL'
\getenv replicator_user DRYCC_DATABASE_REPLICATOR
SELECT format('CREATE ROLE %I WITH LOGIN REPLICATION', :'replicator_user')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :'replicator_user')
\gexec
GRANT pg_read_all_settings TO :"replicator_user";
SQL
