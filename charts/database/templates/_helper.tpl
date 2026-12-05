{{- define "database.storageBucket" -}}
{{- if .Values.storageEndpoint -}}
{{- .Values.storageBucket -}}
{{- else -}}
database
{{- end -}}
{{- end -}}

{{- define "database.currentWalgPrefix" -}}
{{- if .Values.walG.prefix -}}
{{- .Values.walG.prefix -}}
{{- else -}}
s3://{{ include "database.storageBucket" . }}/{{ .Release.Namespace }}/drycc-database/pg{{ .Values.postgres.majorVersion }}
{{- end -}}
{{- end -}}

{{- define "database.storageEnvs" }}
{{- if (.Values.storageEndpoint) }}
- name: "DRYCC_STORAGE_BUCKET"
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: storage-bucket
- name: "DRYCC_STORAGE_ENDPOINT"
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: storage-endpoint
- name: "DRYCC_STORAGE_ACCESSKEY"
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: storage-accesskey
- name: "DRYCC_STORAGE_SECRETKEY"
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: storage-secretkey
- name: "DRYCC_STORAGE_PATH_STYLE"
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: storage-path-style
{{- else if .Values.storage.enabled }}
- name: "DRYCC_STORAGE_BUCKET"
  value: "database"
- name: "DRYCC_STORAGE_ENDPOINT"
  value: http://drycc-storage:9000
- name: "DRYCC_STORAGE_ACCESSKEY"
  valueFrom:
    secretKeyRef:
      name: storage-creds
      key: accesskey
- name: "DRYCC_STORAGE_SECRETKEY"
  valueFrom:
    secretKeyRef:
      name: storage-creds
      key: secretkey
- name: "DRYCC_STORAGE_PATH_STYLE"
  value: "true"
{{- end }}
{{- end }}

{{- define "database.validateWalgCidr" -}}
{{- $cidr := . | toString -}}
{{- if $cidr -}}
{{- $message := "walG.replicationCidr must be a valid CIDR without whitespace" -}}
{{- if regexMatch "[[:space:]]" $cidr -}}
{{- fail $message -}}
{{- end -}}
{{- $parts := splitList "/" $cidr -}}
{{- if ne (len $parts) 2 -}}
{{- fail $message -}}
{{- end -}}
{{- $address := index $parts 0 -}}
{{- $prefix := index $parts 1 -}}
{{- if contains ":" $address -}}
{{- if or (not (regexMatch "^[0-9]{1,3}$" $prefix)) (gt (atoi $prefix) 128) -}}
{{- fail $message -}}
{{- end -}}
{{- if or (not (regexMatch "^[0-9A-Fa-f:]+$" $address)) (contains ":::" $address) -}}
{{- fail $message -}}
{{- end -}}
{{- $compressed := splitList "::" $address -}}
{{- if gt (len $compressed) 2 -}}
{{- fail $message -}}
{{- end -}}
{{- $groupCount := 0 -}}
{{- if eq (len $compressed) 2 -}}
{{- range $compressed -}}
{{- if . -}}
{{- range splitList ":" . -}}
{{- if not (regexMatch "^[0-9A-Fa-f]{1,4}$" .) -}}
{{- fail $message -}}
{{- end -}}
{{- $groupCount = add1 $groupCount -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if ge $groupCount 8 -}}
{{- fail $message -}}
{{- end -}}
{{- else -}}
{{- if or (hasPrefix ":" $address) (hasSuffix ":" $address) -}}
{{- fail $message -}}
{{- end -}}
{{- $groups := splitList ":" $address -}}
{{- if ne (len $groups) 8 -}}
{{- fail $message -}}
{{- end -}}
{{- range $groups -}}
{{- if not (regexMatch "^[0-9A-Fa-f]{1,4}$" .) -}}
{{- fail $message -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- else -}}
{{- $octet := "(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])" -}}
{{- $ipv4 := printf "^(%s\\.){3}%s$" $octet $octet -}}
{{- if or (not (regexMatch $ipv4 $address)) (not (regexMatch "^([0-9]|[12][0-9]|3[0-2])$" $prefix)) -}}
{{- fail $message -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "database.validateUpgrade" -}}
{{- $major := .Values.postgres.majorVersion | toString -}}
{{- if not (regexMatch "^[1-9][0-9]*$" $major) -}}
{{- fail "postgres.majorVersion must be a positive integer" -}}
{{- end -}}
{{- if .Values.upgrade.enabled -}}
{{- if not .Values.persistence.enabled -}}
{{- fail "persistence.enabled must be true when upgrade.enabled=true" -}}
{{- end -}}
{{- if not .Values.upgrade.sourceMinor -}}
{{- fail "upgrade.sourceMinor must name the source image PostgreSQL minor when upgrade.enabled=true" -}}
{{- end -}}
{{- if not (regexMatch "^[0-9]+$" (.Values.upgrade.sourceMinor | toString)) -}}
{{- fail "upgrade.sourceMinor must be numeric" -}}
{{- end -}}
{{- if not (.Values.upgrade.primaryPVC | trim) -}}
{{- fail "upgrade.primaryPVC must name the primary database PVC when upgrade.enabled=true" -}}
{{- end -}}
{{- if not (has (.Values.upgrade.method | toString) (list "link" "copy" "clone")) -}}
{{- fail "upgrade.method must be one of link, copy, or clone" -}}
{{- end -}}
{{- if lt (int .Values.upgrade.activeDeadlineSeconds) 1 -}}
{{- fail "upgrade.activeDeadlineSeconds must be positive" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "database.validateWalg" -}}
{{- if .Values.walG.restore.enabled -}}
{{- if not .Values.walG.enabled -}}
{{- fail "walG.restore requires walG.enabled=true" -}}
{{- end -}}
{{- $source := .Values.walG.restore.sourcePrefix | toString -}}
{{- if not ($source | trim) -}}
{{- fail "walG.restore.sourcePrefix must not be empty" -}}
{{- end -}}
{{- $target := include "database.currentWalgPrefix" . -}}
{{- range $name, $prefix := dict "walG.prefix" $target "walG.restore.sourcePrefix" $source -}}
{{- if or (ne $prefix ($prefix | trim)) (hasSuffix "/" $prefix) -}}
{{- fail (printf "%s must be canonical: no surrounding whitespace or trailing slash" $name) -}}
{{- end -}}
{{- end -}}
{{- if eq $source $target -}}
{{- fail "walG.restore.sourcePrefix must differ from the current WAL-G prefix" -}}
{{- end -}}
{{- $targetTime := .Values.walG.restore.targetTime | toString | trim -}}
{{- if $targetTime -}}
{{- $backupName := .Values.walG.restore.backupName | toString | trim -}}
{{- if or (not $backupName) (eq $backupName "LATEST") -}}
{{- fail "walG.restore.backupName must name a specific backup when targetTime is set" -}}
{{- end -}}
{{- if not (regexMatch "(Z|[+-]([01][0-9]|2[0-3])(:[0-5][0-9]|[0-5][0-9])?)$" $targetTime) -}}
{{- fail "walG.restore.targetTime must end with Z or a numeric timezone offset" -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $retention := .Values.walG.retainFullBackups | toString -}}
{{- if not (regexMatch "^[1-9][0-9]*$" $retention) -}}
{{- fail "walG.retainFullBackups must be a positive integer" -}}
{{- end -}}
{{- $durationPattern := "^([0-9]+(\\.[0-9]+)?|\\.[0-9]+)(ns|us|µs|μs|ms|s|m|h)$" -}}
{{- $zeroPattern := "^(0+(\\.0+)?|\\.0+)(ns|us|µs|μs|ms|s|m|h)$" -}}
{{- range $name, $value := dict "walG.walPushTimeout" .Values.walG.walPushTimeout "walG.walFetchTimeout" .Values.walG.walFetchTimeout -}}
{{- $duration := $value | toString -}}
{{- if or (not (regexMatch $durationPattern $duration)) (regexMatch $zeroPattern $duration) -}}
{{- fail (printf "%s must be a positive duration" $name) -}}
{{- end -}}
{{- end -}}
{{- include "database.validateWalgCidr" .Values.walG.replicationCidr -}}
{{- end -}}

{{- define "database.walgEnvs" }}
{{- if .Values.walG.enabled }}
- name: WALG_ENABLED
  value: "true"
- name: WALG_S3_PREFIX
  value: "{{ include "database.currentWalgPrefix" . }}"
- name: WALG_PREVENT_WAL_OVERWRITE
  value: "true"
- name: RETAIN_FULL_BACKUPS
  value: "{{ .Values.walG.retainFullBackups }}"
- name: WALG_WAL_PUSH_TIMEOUT
  value: "{{ .Values.walG.walPushTimeout }}"
- name: WALG_WAL_FETCH_TIMEOUT
  value: "{{ .Values.walG.walFetchTimeout }}"
- name: WALG_REPLICATION_CIDR
  value: "{{ .Values.walG.replicationCidr }}"
- name: AWS_ACCESS_KEY_ID
  value: "$(DRYCC_STORAGE_ACCESSKEY)"
- name: AWS_SECRET_ACCESS_KEY
  value: "$(DRYCC_STORAGE_SECRETKEY)"
- name: AWS_ENDPOINT
  value: "$(DRYCC_STORAGE_ENDPOINT)"
- name: AWS_S3_FORCE_PATH_STYLE
  value: "$(DRYCC_STORAGE_PATH_STYLE)"
{{- if .Values.storageRegion }}
- name: AWS_REGION
  value: "{{ .Values.storageRegion }}"
{{- end }}
{{- if .Values.walG.restore.enabled }}
- name: WALG_RESTORE_S3_PREFIX
  value: "{{ .Values.walG.restore.sourcePrefix }}"
- name: WALG_RESTORE_BACKUP_NAME
  value: "{{ .Values.walG.restore.backupName }}"
- name: WALG_RESTORE_TARGET_TIME
  value: "{{ .Values.walG.restore.targetTime }}"
{{- end }}
{{- end }}
{{- end }}

{{- define "database.backupEnvs" }}
env:
{{ include "database.storageEnvs" . }}
- name: DRYCC_DATABASE_REPLICATOR
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: replicator
- name: DRYCC_DATABASE_REPLICATOR_PASSWORD
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: replicator-password
- name: PGHOST
  value: "drycc-database"
- name: PGPORT
  value: "5432"
- name: PGDATABASE
  value: "postgres"
- name: EXPECTED_PG_MAJOR
  value: "{{ .Values.postgres.majorVersion }}"
{{ include "database.walgEnvs" . }}
{{- end }}

{{- define "database.envs" }}
env:
{{ include "database.storageEnvs" . }}
{{- if eq .Values.debug "true" }}
- name: PATRONI_LOG_LEVEL
  value: DEBUG
- name: PATRONI_LOG_TRACEBACK_LEVEL
  value: DEBUG
{{- end }}
- name: PGCTLTIMEOUT
  value: "{{.Values.timeout}}"
- name: EXPECTED_PG_MAJOR
  value: "{{ .Values.postgres.majorVersion }}"
- name: PATRONI_KUBERNETES_POD_IP
  valueFrom:
    fieldRef:
      fieldPath: status.podIP
- name: PATRONI_KUBERNETES_NAMESPACE
  valueFrom:
    fieldRef:
      fieldPath: metadata.namespace
- name: PATRONI_KUBERNETES_BYPASS_API_SERVICE
  value: "{{ .Values.patroni.bypassApiService }}"
- name: PATRONI_KUBERNETES_USE_ENDPOINTS
  value: 'true'
- name: PATRONI_KUBERNETES_LABELS
  value: '{app: drycc-database, cluster-name: drycc-database}'
- name: PATRONI_SCOPE
  value: drycc-database
- name: PATRONI_NAME
  valueFrom:
    fieldRef:
      fieldPath: metadata.name
- name: PATRONI_POSTGRESQL_PGPASS
  value: /tmp/pgpass
- name: PATRONI_POSTGRESQL_LISTEN
  value: '0.0.0.0:5432'
- name: PATRONI_RESTAPI_LISTEN
  value: '0.0.0.0:8008'
- name: "DRYCC_DATABASE_INIT_NAMES"
  value: "{{.Values.initDatabases}}"
- name: "DRYCC_DATABASE_EXTENSIONS"
  value: "{{.Values.databaseExtensions}}"
- name: DRYCC_DATABASE_SUPERUSER
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: superuser
- name: DRYCC_DATABASE_SUPERUSER_PASSWORD
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: superuser-password
- name: DRYCC_DATABASE_REPLICATOR
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: replicator
- name: DRYCC_DATABASE_REPLICATOR_PASSWORD
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: replicator-password
- name: "DRYCC_DATABASE_USER"
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: user
- name: "DRYCC_DATABASE_PASSWORD"
  valueFrom:
    secretKeyRef:
      name: database-creds
      key: password
{{ include "database.walgEnvs" . }}
{{- end }}
