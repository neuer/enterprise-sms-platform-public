# DBA 手册 — 角色、审计与生命周期

## 角色边界

- `sms_owner`：PostgreSQL 初始化超级用户和所有对象 owner；仅 `migrate`、备份恢复和经审批的生命周期维护使用。
- 运行态按 `sms_auth`、`sms_accept`、`sms_send`、`sms_callback`、`sms_export`、
  `sms_scheduler`、`sms_metrics`、`sms_channel` 八个职责隔离。完整矩阵见
  [database-roles.md](database-roles.md)。
- owner 与八个运行密码分别存放在独立 Docker secret 文件；容器只读取 UID
  隔离的 0400 运行副本。不得出现在 URL、环境变量、日志或命令历史。

首次空卷由 init 脚本创建 NOLOGIN 占位角色，`db-role-provision` 设置独立 LOGIN
密码。已有数据库升级时，DBA 必须确认八个登录角色、三个受限函数属主和旧角色的属性：

```sql
SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
       rolinherit, rolreplication, rolbypassrls
FROM pg_roles
WHERE rolname IN (
  'sms_owner','sms_auth','sms_accept','sms_send','sms_callback',
  'sms_export','sms_scheduler','sms_metrics','sms_channel','sms_app',
  'sms_channel_definer','sms_channel_auth_verifier','sms_notify_writer'
);
```

八个运行角色完成制备后可登录。`sms_channel_definer`、`sms_channel_auth_verifier` 和
`sms_notify_writer` 必须保持 NOLOGIN。以上十一者都不得有超级用户、建库、建角色、继承、复制
或绕过行级安全的能力。`sms_app` 必须 NOLOGIN 且无授权。

## 审计只增验证

六个写角色写入 `audit_log` 必须在同一事务内经应用层签名辅助绑定 `sms.audit_*` HMAC 上下文（`trg_audit_require_live_principal` 会拒绝裸 `INSERT`）；验证权限矩阵时直接检查 `has_table_privilege` 与拒绝修改/删除：

```sql
SELECT r.rolname,
       has_table_privilege(r.rolname, 'public.audit_log', 'INSERT') AS can_insert,
       has_table_privilege(r.rolname, 'public.audit_log', 'UPDATE') AS can_update,
       has_table_privilege(r.rolname, 'public.audit_log', 'DELETE') AS can_delete,
       has_table_privilege(r.rolname, 'public.audit_log', 'TRUNCATE') AS can_truncate
FROM pg_roles r
WHERE r.rolname IN ('sms_auth','sms_accept','sms_send','sms_callback','sms_export','sms_scheduler',
                    'sms_metrics','sms_channel')
ORDER BY r.rolname;
```

六个写角色仅 `can_insert=true`，其余均为 `false`；`sms_metrics` 和 `sms_channel` 四项全为 `false`。任何角色执行 `UPDATE/DELETE/TRUNCATE audit_log` 均须立即报权限错误，且不得为“清理测试”扩大任何运行角色权限。

## 默认权限

所有 Alembic 迁移由 sms_owner 执行。新增表默认不向任何运行角色授权；迁移必须在同一
版本按职责显式更新矩阵并补权限测试，禁止广泛 `ALL TABLES/ALL SEQUENCES` 授权。

## 数据库密码轮换

Docker secret 只在首次 initdb 用于设置角色密码；替换权威源文件不会自动修改 PostgreSQL 角色。轮换必须在维护窗严格按以下顺序执行：

目标文件可以是 `db_owner_password`，或 `db_auth_password`、`db_accept_password`、
`db_send_password`、`db_callback_password`、`db_export_password`、
`db_scheduler_password`、`db_metrics_password` 中的一个；禁止共享新值。

1. 在维护窗前准备经审批的待用材料，保持目录 0700、文件 0600；不得把密码作为
   环境变量、命令行参数、SQL 文本或 shell substitution。
2. `db-role-provision` 使用 owner 凭据连接并设置八个运行角色的密码；它是 Compose 中 `migrate` 的依赖。生产包装器不允许将该服务直接作为 `up` 或 `run` 目标，当前没有独立的生产轮换命令可以保证只重建 provision 和受影响客户端。
3. 已初始化的 PostgreSQL 不会因更换 `db_owner_password` 文件或重建容器而修改数据库中的 owner 密码。受控 SQL 侧变更、凭据切换与失败恢复方案尚未就绪时，暂停轮换，保留当前有效凭据。先按变更单在同版本隔离环境验证完整顺序，避免单独替换文件导致连接中断。
4. 获批轮换完成后重新执行角色矩阵与连接健康核验，只记录时间、文件名、mode、UID/GID 与结果。

禁止把密码放进 `ALTER ROLE ... PASSWORD '...'` 命令行、shell 历史或工单正文。生产 Compose 操作唯一允许使用 `sudo /usr/local/sbin/sms-compose ...`，不得绕过包装器。
包装器对 `run` 只接受参数完全匹配的 `run --rm migrate`；任何其他服务、附加参数或缺少 `--rm` 都会在 Docker/Python 调用前退出 2。

## 36 个月审计保留

应用代码禁止 UPDATE/DELETE audit_log。保留期清理由 DBA 变更单驱动：先将超过 36 个月的记录导出到加密归档并校验行数与 SHA-256，再由 sms_owner 在维护窗执行删除；SQL、审批单、归档校验结果写入运维记录。不得把 owner 密码交给 beat 或 housekeeping。

## 消息与回复月分区滚动

所有运行角色都不具备 DDL 权限，Celery housekeeping 也不得创建或删除分区。`migrate`
服务在每次 `alembic upgrade head` 后自动运行 `scripts_support/maintain_partitions.py`；
独立的 `sms-partition-maintenance.timer` 还会每天通过同一 `migrate/sms_owner` 边界刷新窗口，
因此即使长期没有发布也不会耗尽预建分区。脚本按 Asia/Shanghai 创建当前至未来 13 个月的
`sms_message_YYYY_MM` / `sms_reply_YYYY_MM`，并按 `msg_retention_months` 删除过期分区。

首次启用定时器前先做只读计划核对，再执行一次：

```bash
sudo /usr/local/sbin/sms-compose partition-maintenance --dry-run
sudo /usr/local/sbin/sms-compose partition-maintenance
sudo systemctl enable --now sms-partition-maintenance.timer
```

维护事务使用固定 advisory lock；并发调用中只有一个执行，其他调用不做 DDL。父表、子表、
schema、规范分区名和实际 RANGE bound 必须完全匹配才允许操作；配置保留期超出 1–120
个月会失败关闭。实际执行只删除严格早于保留边界的月分区，并向 `audit_log` 写入不含标识符
和 PII 的创建数、删除数及窗口；失败最多退避重试三次，仍失败由 systemd journal 的
`status=failed` 触发运维告警。

执行后检查 `partition maintenance complete` 和审计记录，并查询 `pg_inherits` 确认两个
父表均覆盖未来 13 个月。`/readyz` 会独立要求当前及未来至少三个月齐备；缺失时实例不接流，
发布门禁也失败。禁止把分区脚本改为由 api、worker 或 beat 使用 owner 密码运行。

## 备份恢复

备份恢复的唯一执行手册为 [backup-restore.md](backup-restore.md)。备份必须使用 sms_owner，以 `pg_dump | openssl` 流式 AES 加密写入 `var/backups/`，禁止生成明文 dump；密文须 chmod 600、生成 SHA-256 并完成隔离库恢复。恢复后先运行迁移一致性、角色属性与 audit_log INSERT=true/UPDATE=false/DELETE=false 检查，再允许 api/worker/beat 启动。
