# WAL-G 备份、恢复与安全修复设计

日期：2026-12-04
状态：已批准（2026-12-04）
基线：`main@12c45d6`

## 1. 目的

将当前 `pg_dump/pg_dumpall -> pigz -> rclone` 的每日逻辑备份完整替换为 WAL-G，提供：

- 定期 PostgreSQL 物理基础备份；
- 连续 WAL 归档；
- 最新可用点恢复与指定时间点恢复（PITR）；
- 单副本磁盘丢失、主库磁盘丢失、整集群丢失和对象存储故障的明确处置流程；
- 备份失败、校验失败时停止保留清理，并向 Kubernetes Job 返回非零状态。

同时只处理已确认的审查项：修复 Dockerfile 错误传播、修复 `post_init.sh` SQL 安全与错误处理、限制 Patroni 8008 来源、按 Endpoints 模式精简 RBAC，以及更新文档。

## 2. 已选方案与替代方案

### 已选：远程 BASE_BACKUP + CronJob + 连续 WAL 归档

独立备份 CronJob 不挂载 PGDATA，通过主库 Service 和复制协议执行：

```bash
PGHOST=drycc-database PGPORT=5432 wal-g backup-push --wait-for-archive
```

数据库容器中的 `archive_command` 持续执行 `wal-g wal-push`。二者必须使用相同的当前集群 `WALG_S3_PREFIX`。

优点：

- 保留现有 CronJob 调度模型；
- 不挂载活跃 RWO PVC；
- 不需要 `pods/exec` 或额外 Kubernetes 管理权限；
- WAL-G 官方明确支持该模式；PostgreSQL 18 远程备份能力必须由真实运行时验证。

代价：

- 每次均为全量基础备份；
- 远程 BASE_BACKUP 是单流，不支持 WAL-G delta 和 partial restore；
- 备份时长必须实测，CronJob 的 `Forbid` 可能跳过后续计划。

### 备选但未选：数据库 Pod 内本地备份

本地 `wal-g backup-push $PGDATA` 支持 delta、更高本地读取能力和 partial restore，但需要 sidecar/cron 或其他 Pod 内调度，并处理主库角色选择、跨副本互斥和故障切换。首版不引入这套复杂度；若实测远程全量备份无法满足窗口，再单独设计本地模式。

### 未选：保留逻辑备份或混用 rclone

用户已选择完全切换。旧 `.sql.gz` 不能作为 WAL-G 的物理基础备份，也不参与 WAL 回放。迁移前保留旧逻辑备份只读存档，但新 Chart 不再生成或清理它们。跨大版本迁移、单表/单库逻辑导出不是本方案的持续能力，需要时另行手工执行 pg_dump。

## 3. 范围

### 包含

1. WAL-G 备份、WAL 归档、保留、恢复和验证脚本。
2. Patroni 普通副本重建与隔离集群 custom bootstrap。
3. 备份 CronJob 的防重叠、时区、启动宽限、总超时和重试配置。
4. S3/MinIO 配置、集群 prefix 隔离、WAL 覆盖保护。
5. 备份/恢复运行手册、迁移和上线验收要求。
6. Dockerfile、post_init、NetworkPolicy、RBAC 和过时文档修复。
7. 本地单元/控制流测试及 Helm 渲染检查；真实恢复演练作为上线门槛。

### 不包含

- 不改变默认 `persistence.enabled=false`；该模式仅用于测试。
- 不修改 Woodpecker 的 PR/trigger/发布流程。
- 不修改 `canary` 和 `imagePullPolicy: Always` 策略。
- 不处理本次已明确排除的资源、反亲和、PDB、诊断模式等审查项。
- 不默认启用 WAL-G 实验性 failover storages。
- 不在首版强制部署 WAL-G exporter sidecar；先提供巡检与现有监控指标的使用方法。
- 不自动删除生产 DCS、PVC 或 PGDATA，不在发现空 PGDATA 时自动进行整集群恢复。

## 4. 版本与构建

- WAL-G 固定为 `3.0.11`，沿用 Drycc `stacks/wal-g` 的 `install-stack wal-g` 能力。
- Patroni 固定为 `4.1.5`，使 custom bootstrap、恢复期间禁止 reload、副本创建和子进程清理行为与调研版本一致。
- PostgreSQL 保持当前 `18.6`，不在本次顺带升级。
- 移除 rclone 版本变量、安装步骤和 `create_bucket`。
- Docker `RUN` 从开始即启用 `set -ex`，所有后续步骤保持在同一 `&&` 链中；移除 `set +eux` 和 pip stderr 的全量隐藏。为兼容现有 Drycc stack profiles 将未设置路径变量展开为空值的行为，刻意不启用 nounset（`set -u`）。

## 5. Helm 配置接口

拟新增以下 values；命名可在实施计划中细化，但语义不变：

```yaml
walG:
  enabled: true
  # 当前集群写入的备份仓库。为空时由脚本按 bucket/namespace/scope/PG major 生成。
  prefix: ""
  retainFullBackups: 30
  walPushTimeout: "60s"
  walFetchTimeout: "60s"
  # 远程备份 CronJob 的复制客户端 CIDR。为空时沿用当前数据库 Pod IP/16；
  # 多 Pod CIDR 或 CronJob 不在该网段时必须显式设置。
  replicationCidr: ""
  restore:
    enabled: false
    # 整集群恢复/PITR 的源仓库；restore.enabled=true 时必填。
    sourcePrefix: ""
    # 无 targetTime 时可用 LATEST；PITR 必须显式指定基础备份名。
    backupName: "LATEST"
    # RFC3339/PostgreSQL 可解析且带时区的时间；为空表示重放全部可用 WAL。
    targetTime: ""

cronjob:
  enabled: true
  scheduleCronJob: "0 3 * * *"
  startingDeadlineSeconds: 600
  activeDeadlineSeconds: 21600
  backoffLimit: 1

patroni:
  bypassApiService: false
```

移除 `cronjob.retainBackupsAge`。每日备份时，30 个 FULL 约对应 30 个成功备份日，而不是精确的时间窗口；漏跑会延长实际保留时间。

约束：

- `walG.enabled=false` 时关闭 WAL 归档、WAL-G 副本方法和备份 CronJob，Patroni 使用普通 basebackup。
- `walG.enabled=true` 时必须有完整存储配置；缺失应在渲染或脚本启动时明确失败。
- `restore.enabled=true` 要求 `walG.enabled=true`、`sourcePrefix` 非空，且源 prefix 不得等于当前写入 prefix。
- `targetTime` 非空时，`backupName` 不得为 `LATEST`；由运维人员通过备份元数据明确选择结束时间早于目标点的基础备份。
- restore 模式自动暂停备份 CronJob。恢复验证完成后，通过 values 关闭 restore 模式，恢复正常配置与调度。
- `activeDeadlineSeconds` 的默认值只是初始保护，必须依据实际全量备份与 `--wait-for-archive` 耗时调整。
- `replicationCidr` 为空时保留数据库成员现有的 Pod IP/16 规则；非空时为备份 Job 增加一条独立的 replication pg_hba 规则。不得默认为 `0.0.0.0/0`，上线前必须从实际 CronJob 网段验证 BASE_BACKUP 连接。

## 6. 存储与 prefix 设计

默认当前集群 prefix：

```text
s3://<DRYCC_STORAGE_BUCKET>/<namespace>/<PATRONI_SCOPE>/pg<PG_MAJOR>
```

例如：

```text
s3://database/drycc/drycc-database/pg18
```

所有 WAL-G 调用使用严格模式并映射：

```text
DRYCC_STORAGE_ACCESSKEY  -> AWS_ACCESS_KEY_ID
DRYCC_STORAGE_SECRETKEY  -> AWS_SECRET_ACCESS_KEY
DRYCC_STORAGE_ENDPOINT   -> AWS_ENDPOINT
DRYCC_STORAGE_PATH_STYLE -> AWS_S3_FORCE_PATH_STYLE
```

同时设置 `WALG_PREVENT_WAL_OVERWRITE=true`。未显式提供 region 时使用 S3 兼容服务常用的 `us-east-1`，允许标准 AWS 环境变量覆盖。

首版恢复源与目标共用同一 S3 endpoint 和同一组凭据，只使用不同 prefix 隔离。`fetch-source.sh` 和 `bootstrap.sh` 对源仓库只执行读取命令，但“源不被修改”是脚本和流程保证，不是 IAM 强制保证；不支持跨账号、跨 endpoint 或独立只读源凭据。若未来有此需求，需增加独立的源 Secret 和配置映射。

部署前提：

- bucket 已预先创建；WAL-G 不承担建桶职责。
- S3 兼容服务支持 `If-None-Match: *` conditional writes。
- lifecycle 和通用清理不得删除 `backup_reservations/`，也不得绕过 WAL-G 删除备份链或中间 WAL。
- 每个集群和 PostgreSQL 大版本使用独立 prefix；隔离恢复产生新的当前 prefix，源仓库保持不变。
- 首版不自动复制到其他对象存储，也不承诺跨存储 RPO。

## 7. 备份与归档实现

### 7.1 数据库容器

`entrypoint.sh` 在 WAL-G 启用时生成：

```yaml
archive_mode: "on"
archive_timeout: 300s
archive_command: "/usr/share/scripts/wal-g/archive.sh %p"
```

`archive.sh`：

- 校验参数和必需环境；
- 用 GNU `timeout` 包裹 `wal-g wal-push`；
- 上传成功才返回 0，其他情况非零，让 PostgreSQL 保留本地 WAL 并重试；
- 不因对象存储暂时不可用而阻止本地数据完整的数据库启动。

### 7.2 备份 CronJob

备份脚本使用 `set -Eeuo pipefail`，并只注入复制用户、主库连接和对象存储所需环境：

```text
PGHOST=drycc-database
PGPORT=5432
PGUSER=<DRYCC_DATABASE_REPLICATOR>
PGPASSWORD=<DRYCC_DATABASE_REPLICATOR_PASSWORD>
```

执行顺序：

1. 校验存储、连接和保留参数。
2. 执行远程 `wal-g backup-push --wait-for-archive`，不传 PGDATA。
3. 执行 `backup-list --detail --json`，确认仓库可读取且存在完成备份。
4. 执行 `wal-verify integrity timeline --json`；校验失败则任务失败且不清理。
5. 仅在以上步骤全部成功后执行：

   ```bash
   wal-g delete retain FULL <N> --use-sentinel-time --confirm
   ```

6. 再次列举备份并输出审计信息；任何错误均非零退出，不使用 `|| true`。

CronJob 设置 `timeZone: Etc/UTC`、`concurrencyPolicy: Forbid`、`startingDeadlineSeconds`、Job 级 `activeDeadlineSeconds`、`backoffLimit` 和 `restartPolicy: Never`。`Forbid` 会跳过而非排队，因此必须监控最近成功备份年龄。

## 8. 普通副本恢复

Patroni 配置：

```yaml
postgresql:
  create_replica_methods:
    - wal_g
    - basebackup
  wal_g:
    command: /usr/share/scripts/wal-g/replica.sh
  recovery_conf:
    restore_command: /usr/share/scripts/wal-g/fetch.sh %f %p
    recovery_target_timeline: latest
```

`replica.sh`：

- 解析 Patroni 注入的 `--datadir`；拒绝空值、非预期目录或与当前 `$PGDATA` 不一致的路径。
- 不自行清空目录、不操作整个 `/data`，避免删除 `/data/patroni.yaml`。
- 从当前集群 prefix 执行 `wal-g backup-fetch <PGDATA> LATEST`。
- 校验 `PG_VERSION` 和必需目录，成功才返回 0。
- WAL-G 失败返回非零，使 Patroni 回退到 basebackup；全部失败后由 Patroni 后续循环重试。
- 不启用 `keep_data`，不默认启用 `no_leader`，不在脚本中自行 promote。

`fetch.sh` 使用外部 timeout，并保留 WAL-G 的错误语义：

- 0：成功；
- 74：请求的 WAL 不存在，可作为正常归档结束信号；
- 其他错误、权限失败和超时：映射为 126，使 PostgreSQL 中止恢复而不是误判为正常结束。

恢复完成还必须由 Patroni/PostgreSQL 状态证明：目标为 replica、WAL replay 正常、进入 streaming、receive/replay LSN 追平，并检查复制槽状态。文件下载成功不是最终完成标准。

## 9. 整集群恢复与 PITR

### 9.1 安全模型

只在**隔离命名空间或其他已确认空 DCS 的新集群**中启用 custom bootstrap。源集群必须先停止写入或被隔离；不得用恢复流程覆盖仍在运行的生产集群。

Patroni 只有在 DCS 无 `initialize` key 时才执行 custom bootstrap。已有 initialize key 的集群只能走普通副本重建；文档不得提供未经验证的 DCS 删除快捷命令。

### 9.2 custom bootstrap

恢复模式生成：

```yaml
bootstrap:
  method: wal-g
  wal-g:
    command: /usr/share/scripts/wal-g/bootstrap.sh
    recovery_conf:
      restore_command: /usr/share/scripts/wal-g/fetch-source.sh %f %p
      recovery_target_timeline: latest
      recovery_target_action: promote
      # targetTime 非空时增加 recovery_target_time
```

- `bootstrap.sh` 使用 `WALG_RESTORE_S3_PREFIX` 读取源仓库，执行 `backup-fetch` 到 Patroni 指定的 PGDATA，并校验结果。
- `fetch-source.sh` 同样只读取源 prefix；正常归档始终写当前集群的新 prefix。
- 当前 prefix 与源 prefix 必须不同，防止恢复后的新 timeline 污染源归档。
- 自动恢复固定使用 `recovery_target_action=promote`，因为 Patroni 以可读写连接判断 custom bootstrap 是否完成。`pause` 只作为另行人工恢复流程，不在首版自动化中开放。
- custom bootstrap 不链式回退到 initdb。配置、下载或 WAL 恢复失败必须明确失败，不能悄悄创建空集群。
- `post_bootstrap` 继续执行幂等的应用初始化，确保恢复后的角色、数据库 owner 和当前 Secret 一致。

### 9.3 最新点恢复

适用于整集群丢失且源仓库可用：

1. 隔离/停止源集群并确认故障范围。
2. 使用 `backup-list --detail --json` 和 WAL 检查确认源仓库可读。
3. 在新命名空间部署，设置 `restore.enabled=true`、源 prefix、`backupName=LATEST`，不设置 targetTime。
4. 首节点恢复基础备份并重放全部可用 WAL，其他节点随后通过 Patroni 副本方法加入。
5. 检查 Patroni 角色、timeline、复制状态和业务数据。
6. 验证后才切换客户端；关闭 restore 模式以恢复 CronJob，并立即生成新 prefix 下的首个基础备份。

### 9.4 误删数据的 PITR

1. 记录带时区的事故前目标时间。
2. 通过 `backup-list --detail --json` 选择结束时间早于目标点的具体基础备份；设置其名称，不使用 LATEST。
3. 在隔离集群设置同一源 prefix、该 backupName 和 targetTime。
4. PostgreSQL 使用 recovery.signal、`wal-fetch` 和唯一 recovery target 向前重放；WAL 在到达目标前断裂会失败，不视为成功。
5. 恢复为整个数据库集群，不支持只恢复单表/单库。
6. 在隔离环境验证误删对象和数据符合预期，再决定切流或导出修复数据。

## 10. 故障处置决策

| 场景 | 首选路径 | 不应执行 |
|---|---|---|
| 单副本磁盘/PVC 丢失，主库健康 | 保留 DCS，只重建受影响成员；自动 replica 方法或 `patronictl reinit` | 整集群 bootstrap、删除其他 PVC |
| 主库磁盘丢失，有健康副本 | Patroni failover 到经 LSN/lag 检查的候选副本，旧主库随后按副本重建 | 把 WAL-G 当作选主组件、假设切换零数据损失 |
| 所有成员或存储丢失 | 隔离新集群 custom bootstrap，从 WAL-G 基础备份和 WAL 恢复 | 在仍有 initialize key 的集群等待自动整库恢复 |
| 误删表/数据 | 隔离集群 PITR 到事故前，验证后切流或导出修复 | 在生产原目录直接试恢复、PITR 使用 LATEST |
| 对象存储不可用 | 本地数据正常时继续数据库服务；归档有界失败并重试，监控 pg_wal/PVC；备份 Job 失败且不清理 | 删除 pg_wal 腾空间、把备份超时标记成功 |
| PGDATA 启动时为空 | 先判断 DCS 与成员角色；普通副本走重建，只有显式 restore 模式允许整集群恢复 | 仅凭空目录自动覆盖为旧备份 |

对象存储恢复后，确认积压 WAL 成功上传、最近备份年龄恢复正常，并检查 WAL 连续性。实验性 failover storages 不作为默认恢复保证。

## 11. NetworkPolicy

保持同命名空间 Pod 对 5432 和 9187 的现有访问范围，新增独立规则：

- 8008 仅允许带有 `app: drycc-database` 的数据库 Pod；
- 5432、9187 仍允许同命名空间 Pod；
- localhost 的 preStop/本地管理不受 NetworkPolicy 影响。
- 将 StatefulSet 的 Patroni HTTP liveness 改为 localhost `exec` 探针，例如 `curl --fail http://localhost:8008/liveness`，避免 CNI 将 kubelet 到 Pod 的 HTTP 探针也应用 NetworkPolicy 时造成重启循环；readiness 已使用 exec，无需改动。

如未来需要从其他命名空间抓取 Patroni 8008 指标或执行管理操作，必须增加单独的显式授权，而不是重新开放全部来源。

## 12. RBAC

当前已固定 `PATRONI_KUBERNETES_USE_ENDPOINTS=true`，按实际模式精简：

- 删除 ConfigMaps 整组权限。
- Endpoints 保留 `create/get/list/patch/update/watch`，删除仅 `patronictl remove` 需要的 `delete/deletecollection`。
- Pods 保留 Patroni 实际需要的 `get/list/patch/update/watch`。
- 新增 `drycc-database-config` headless Service，防止对应 Endpoints 被 Kubernetes 清理；删除运行时 `services/create` 权限。
- 默认关闭 `PATRONI_KUBERNETES_BYPASS_API_SERVICE`，使用标准 Kubernetes API Service；仅在该值显式为 true 时生成读取 `kubernetes` Endpoints 所需的 ClusterRole/ClusterRoleBinding。

运行时 ServiceAccount 不再支持完整 `patronictl remove`。需要移除整个 Patroni 集群时，由管理员使用一次性、独立授权执行，不扩大数据库 Pod 的日常权限。

## 13. post_init 修复

保留 Shell 列表处理，但所有 psql 调用使用 `-X -w -v ON_ERROR_STOP=1`：

- 使用 psql `\getenv` 从受保护环境读取用户、密码、数据库名和扩展名，避免密码进入 psql argv。
- 使用 `:"identifier"` 引用角色、数据库和扩展标识符，使用 `:'literal'` 处理密码等字面量。
- 角色创建使用条件查询加 `\gexec` 或等价安全方式；随后显式 ALTER ROLE 对齐当前密码并授予 pg_monitor。
- 数据库仅在不存在时创建，存在时对齐配置的 owner；扩展使用 `CREATE EXTENSION IF NOT EXISTS`。
- 逗号列表使用 Bash 数组逐项处理，去除首尾空白并拒绝空项，不再依赖未引用变量的分词和 glob。
- 所有 SQL 错误均非零退出；各步骤幂等，重试不会因已存在对象而失败。

这使正常初始化和物理恢复后的 post_bootstrap 使用同一套安全逻辑。

## 14. 文档与迁移

更新 README：

- registry 不写尾部 `/`，与 Makefile 拼接方式一致；
- 默认 SHORT_NAME 为 `database`，默认 VERSION 为 `git-<short-sha>`；
- 补充 CODENAME、DEV_REGISTRY 和准确的本地命令；
- 旧 `drycc/postgres` 链接改为 `drycc/database`，移除或替换不可用的测试示例链接。

新增 `docs/wal-g-backup-restore.md`：配置、部署前检查、巡检、监控、迁移、五类故障 runbook、恢复验收和回退注意事项。

迁移要求：

1. 自动迁移以仍存在健康、可运行的 PostgreSQL 集群为前提，从该集群建立 WAL-G 归档和首个基础备份。
2. 旧 SQL 备份保留在独立只读位置，WAL-G 不读取或清理它们；首版不提供“仅剩 `.sql.gz`”场景的一键恢复或自动导入。该场景需按旧备份格式执行一次性的手工 SQL 导入、数据校验和切换，完成后再启用 WAL-G。
3. 先部署支持 WAL-G 的镜像并建立连续归档。
4. 成功生成首个 WAL-G FULL，完成备份列举、WAL 校验和隔离恢复演练后，才认为迁移完成。
5. 首版完全移除 pg_dump/rclone 定时备份路径；跨大版本或逻辑导出需求由单独运维流程承担。

## 15. 测试与验收

### 本地自动化

- 所有 Shell 脚本 `bash -n` 和 ShellCheck。
- 使用 mock `wal-g`/`psql` 的控制流测试：
  - backup-push 失败时不执行 delete，脚本非零；
  - backup-list 或 wal-verify 失败时不执行 delete；
  - 成功路径按顺序执行备份、校验、保留；
  - fetch 保留 74，并将其他错误/超时映射为 126；
  - replica/bootstrap 拒绝危险 datadir、错误恢复参数和失败下载；
  - post_init 的密码/标识符引用、ON_ERROR_STOP 和重试幂等路径。
- 使用 common 1.1.6 在临时目录完成 Helm lint/template，检查默认、WAL-G 禁用、外部存储、restore、PITR 非法组合、NetworkPolicy 和 RBAC。
- 构建包含 WAL-G/Patroni 固定版本的镜像，并检查版本及多架构产物。

### 上线前必须真实验证

1. PostgreSQL 18.6 + Patroni 4.1.5 + WAL-G 3.0.11 + 目标 S3/MinIO 的远程备份和恢复。
2. conditional writes、同名备份冲突、失败重试及 `backup_reservations/` 保留。
3. 单副本 PVC 丢失后 WAL-G 重建、basebackup 回退、WAL replay 和 streaming 验收。
4. 主库磁盘丢失后的候选副本检查与 failover。
5. 整集群隔离恢复和误删数据 PITR，执行业务数据比对。
6. 对象存储中断时的归档超时、pg_wal 增长告警、备份失败及禁止清理；恢复存储后的追平。
7. 记录基础备份时长、恢复下载/WAL 回放时长、资源占用和查询影响，据此调整调度、超时与保留配置。

没有完成真实恢复演练前，只能声明代码和静态检查完成，不能声明生产可恢复性已验证。

## 16. 实施文件范围

预计修改：

- `Dockerfile`
- `README.md`
- `Makefile`
- `charts/database/values.yaml`
- `charts/database/templates/_helper.tpl`
- `charts/database/templates/database-cronjob-backup.yaml`
- `charts/database/templates/database-networkpolicy.yaml`
- `charts/database/templates/database-statefulset.yaml`
- `charts/database/templates/database-role.yaml`
- `charts/database/templates/database-clusterrole{,binding}.yaml`
- `rootfs/entrypoint.sh`
- `rootfs/usr/share/scripts/backup.sh`
- `rootfs/usr/share/scripts/patroni/post_init.sh`

预计新增：

- `docs/wal-g-backup-restore.md`
- `charts/database/templates/database-config-service.yaml`
- `rootfs/usr/share/scripts/wal-g/` 下的环境、归档、备份读取、普通副本和 bootstrap wrapper
- `tests/` 下的控制流与渲染测试

预计删除：

- `rootfs/usr/share/scripts/create_bucket`

## 17. 主要依据

- WAL-G v3.0.11 PostgreSQL：`https://github.com/wal-g/wal-g/blob/v3.0.11/docs/PostgreSQL.md`
- WAL-G v3.0.11 存储：`https://github.com/wal-g/wal-g/blob/v3.0.11/docs/STORAGES.md`
- WAL-G v3.0.11 发布说明：`https://github.com/wal-g/wal-g/releases/tag/v3.0.11`
- Patroni v4.1.5 bootstrap/replica：`https://github.com/patroni/patroni/blob/v4.1.5/docs/replica_bootstrap.rst`
- Patroni v4.1.5 Kubernetes 示例：`https://github.com/patroni/patroni/blob/v4.1.5/kubernetes/patroni_k8s.yaml`
- PostgreSQL 18 连续归档/PITR：`https://www.postgresql.org/docs/18/continuous-archiving.html`
- PostgreSQL 18 WAL/恢复参数：`https://www.postgresql.org/docs/18/runtime-config-wal.html`
- PostgreSQL 18 归档监控：`https://www.postgresql.org/docs/18/monitoring-stats.html`
- Kubernetes CronJob：`https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/`
- Kubernetes Job：`https://kubernetes.io/docs/concepts/workloads/controllers/job/`
