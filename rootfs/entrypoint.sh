#!/bin/bash
if [[ $UID -ge 10000 ]]; then
    GID=$(id -g)
    sed -e "s/^postgres:x:[^:]*:[^:]*:/postgres:x:$UID:$GID:/" /etc/passwd > /tmp/passwd
    cat /tmp/passwd > /etc/passwd
    rm /tmp/passwd
fi

if [[ -n "${PG_MAJOR:-}" ]]; then
    if [[ -n "${EXPECTED_PG_MAJOR:-}" && "$EXPECTED_PG_MAJOR" != "$PG_MAJOR" ]]; then
        echo "image PostgreSQL major ${PG_MAJOR} does not match the chart's postgres.majorVersion ${EXPECTED_PG_MAJOR}" >&2
        exit 1
    fi

    if [[ -f "${PGDATA}/PG_VERSION" ]]; then
        data_major="$(tr -d '[:space:]' < "${PGDATA}/PG_VERSION")"
        if [[ "$data_major" != "$PG_MAJOR" ]]; then
            echo "data directory PostgreSQL major ${data_major} does not match image major ${PG_MAJOR}" >&2
            exit 1
        fi
    else
        old_version_files="$(find "$(dirname "$PGDATA")" -mindepth 2 -maxdepth 2 -type f -name PG_VERSION -print)"
        if [[ -n "$old_version_files" ]]; then
            echo "major upgrade required: PostgreSQL ${PG_MAJOR} image cannot start on existing ${old_version_files}" >&2
            echo "run the database major-upgrade Job before starting this image" >&2
            exit 1
        fi
    fi
fi

chmod u+rwx "$PGDATA" || echo "Warning: Lack of permissions on data directory!"
chmod go-rwx "$PGDATA" || echo "Warning: Lack of permissions on data directory!"

WALG_ARCHIVE_CONFIG=""
WALG_RECOVERY_CONFIG=""
WALG_REPLICA_CONFIG=""
WALG_REPLICATION_HBA=""
WALG_BOOTSTRAP_CONFIG=""
WALG_INITDB_CONFIG=$'  initdb:\n  - auth-host: scram-sha-256\n  - auth-local: trust\n  - encoding: UTF8\n  - locale: '${LANG}$'\n  - data-checksums'
if [[ "${WALG_ENABLED:-false}" == "true" ]]; then
    WALG_ARCHIVE_CONFIG=$'    archive_mode: "on"\n    archive_timeout: 300s\n    archive_command: "/usr/share/scripts/wal-g/archive.sh %p"'
    WALG_RECOVERY_CONFIG=$'  recovery_conf:\n    restore_command: "/usr/share/scripts/wal-g/fetch.sh %f %p"\n    recovery_target_timeline: latest'
    WALG_REPLICA_CONFIG=$'  create_replica_methods:\n    - wal_g\n    - basebackup\n  wal_g:\n    command: /usr/share/scripts/wal-g/replica.sh'

    if [[ -n "${WALG_RESTORE_S3_PREFIX:-}" ]]; then
        WALG_BOOTSTRAP_CONFIG=$'  method: wal-g\n  wal-g:\n    command: /usr/share/scripts/wal-g/bootstrap.sh\n    recovery_conf:\n      restore_command: "/usr/share/scripts/wal-g/fetch-source.sh %f %p"\n      recovery_target_timeline: latest\n      recovery_target_action: promote'
        if [[ -n "${WALG_RESTORE_TARGET_TIME:-}" ]]; then
            WALG_BOOTSTRAP_CONFIG+=$'\n      recovery_target_time: '\'"${WALG_RESTORE_TARGET_TIME}"\'
        fi
        WALG_INITDB_CONFIG=""
    fi

    if [[ -n "${WALG_REPLICATION_CIDR:-}" ]]; then
        if ! python3 - "$WALG_REPLICATION_CIDR" <<'PY'
import ipaddress
import sys

try:
    ipaddress.ip_network(sys.argv[1])
except ValueError as error:
    print(f"Invalid WALG_REPLICATION_CIDR: {error}", file=sys.stderr)
    sys.exit(1)
PY
        then
            exit 1
        fi
        WALG_REPLICATION_HBA="  - host replication ${DRYCC_DATABASE_REPLICATOR} ${WALG_REPLICATION_CIDR} scram-sha-256"
    fi
fi

cat > /data/patroni.yaml <<__EOF__
bootstrap:
${WALG_BOOTSTRAP_CONFIG}
  dcs:
    ttl: 30
    loop_wait: 10
    retry_timeout: 10
    maximum_lag_on_failover: 1048576
    failsafe_mode: true
    postgresql:
      use_pg_rewind: true
      use_slots: true
${WALG_INITDB_CONFIG}
  pg_hba:
  - host all all 0.0.0.0/0 scram-sha-256
  - host replication ${DRYCC_DATABASE_REPLICATOR} ${PATRONI_KUBERNETES_POD_IP}/16 scram-sha-256
${WALG_REPLICATION_HBA}
  post_bootstrap: /usr/share/scripts/patroni/post_init.sh
restapi:
  connect_address: '${PATRONI_KUBERNETES_POD_IP}:8008'
postgresql:
  data_dir: '${PGDATA}'
  pg_hba:
  - host all all 0.0.0.0/0 scram-sha-256
  - host replication ${DRYCC_DATABASE_REPLICATOR} ${PATRONI_KUBERNETES_POD_IP}/16 scram-sha-256
${WALG_REPLICATION_HBA}
${WALG_REPLICA_CONFIG}
  parameters:
    shared_preload_libraries: 'auto_explain,pg_stat_statements'
    hot_standby: "on"
    max_connections: 1005
    max_worker_processes: 8
    max_wal_senders: 10
    max_replication_slots: 10
    hot_standby_feedback: on
    max_prepared_transactions: 0
    max_locks_per_transaction: 64
    wal_log_hints: "on"
    wal_level: logical
    track_commit_timestamp: "off"
${WALG_ARCHIVE_CONFIG}
    log_min_duration_statement: 1000
    log_lock_waits: on
    log_statement: 'ddl' 
    jit: off
${WALG_RECOVERY_CONFIG}
  connect_address: '${PATRONI_KUBERNETES_POD_IP}:5432'
  authentication:
    superuser:
      username: '${DRYCC_DATABASE_SUPERUSER}'
      password: '${DRYCC_DATABASE_SUPERUSER_PASSWORD}'
    replication:
      username: '${DRYCC_DATABASE_REPLICATOR}'
      password: '${DRYCC_DATABASE_REPLICATOR_PASSWORD}'
watchdog:
  mode: off
__EOF__

unset DRYCC_DATABASE_SUPERUSER_PASSWORD DRYCC_DATABASE_REPLICATION_PASSWORD

exec patroni /data/patroni.yaml
