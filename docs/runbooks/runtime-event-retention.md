# 运行观测事件保留与累计指标

`worker_lease_event` 与 `send_db_failure_event` 是无 PII 的运行观测。
`runtime_event_retention_days` 默认 30，合法范围 1–365 天；管理员通过现有 `sys_config`
入口修改，保留原有审计与版本校验。无效或损坏配置使清理失败，不按零天清理。

`send_db_failure_event` 直接以 `(phase, reason)` 为主键保存紧凑维度计数（最多 10 行），
由 `sms_send` 通过 `record_send_db_failure(text, text)` 原子累加，无需明细表与后台压缩。
数据库故障导致原事件没有保存的缺口仍由 `send_db_observation_unavailable` 日志说明。

`worker_lease_event` 保留明细表并加入每日 housekeeping 固定轮转。每页默认最多 500 行（代码上界 1000），
默认每轮的总预算为 64 页和 30 秒，数据库页锁等待 1 秒、语句期限 5 秒。仍有工作时按现有
机制在 30 秒后续作。各页单独提交；失败仅回滚当前页，下一次从剩余过期明细继续。

`compact_runtime_events` 仅接受 `worker_lease` 事件流。数据库再次校验保留期、截止时间和页大小，
按 `(created_at, id)` 索引选取过期行并 `FOR UPDATE SKIP LOCKED` 有界删除；临时被其他事务锁定的明细由后续运行恢复，
不为清理强制取消业务事务。`sms_worker_lease_events` 统计表内尚未清理的全部租约明细，历史记录清理后数值可以下降。`sms_send_db_failures` 读取按维度持久累加的故障数。

七个运行角色不能直接修改或删除观测记录。仅 `sms_send` 对固定 `SECURITY DEFINER` 函数拥有 EXECUTE；
`sms_metrics` 只有必要聚合列 SELECT。本入口不处理 `audit_log`、短信状态、配额、Outbox 或 raw 重放事实。
