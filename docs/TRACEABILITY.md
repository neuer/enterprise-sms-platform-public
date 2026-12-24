# TRACEABILITY.md — 需求、实现、契约与验收追踪

> 本表保留建设期任务编号映射，并用于维护期 PR 自查。PRD 为需求源；维护期不再同步历史
> Task，仅在需求、接口、数据模型或验收面实际变化时，于同一 commit 更新对应契约、测试
> 与本表。未标明绝对路径的接口相对于 `/api/v1/`，选择性列出主要入口。

| 需求 | 主要任务 | 数据/实现唯一点 | API 契约 | 自动/真人验收 |
|---|---|---|---|---|
| FR-00 分类策略 | T1.6/T1.7 | services/category.py, core/ratelimit.py | messages/send, web/messages/send | UAT 06/08/11/16 |
| FR-00a 计费条 | T1.0a/T1.6/T4.3 | services/billing.py | web/billing/preview, send响应 | UAT 10/13 |
| FR-01 API发送 | T1.3-T1.7 | sms_batch、sms_chunk、sms_message、idempotency_record | messages/send、messages/batches/{batch_no} | UAT 05-08/13/17 |
| FR-02 Web 通知 | T2.8、D131 | web_messages、pipeline、0003_retire_import_test_market | web/messages/send、web/billing/preview | UAT 09/10/13/14，升级及旧入口拒绝测试 |
| FR-03 定时 | T2.6 | sms_batch.scheduled_at | messages/batches/{batch_no}/cancel、messages/batches/{batch_no}/reschedule | UAT 15 |
| FR-04 审批 | T2.5/T2.9 | approval | web/approvals/{id}/decision | UAT 11/12 |
| FR-05 可靠发送 | T1.7/T1.9/T2.7 | sms_chunk, raw_vendor_log | web/admin/queue/resume、web/admin/chunks/uncertain | UAT 16/17 |
| FR-05a 失败重发 | T1.7/T4.1 | sms_batch.resend_of | messages/batches/{batch_no}/resend-failed、messages/batches/{batch_no}/resend-supplement | UAT 18、重发补发测试 |
| FR-06 报告/raw/unmatched | T1.8/T4.5b | raw_vendor_log密文, unmatched_report | web/admin/raw-logs、web/admin/unmatched-reports/export | UAT 17/25 |
| FR-07 回复 | T3.5 | sms_reply | web/replies、web/replies/{id}/blacklist | UAT 28 |
| FR-07a 回调 | T3.6 | callback_task消息引用 | web/admin/callbacks/{id}/retry；出站事件见 OpenAPI webhooks | UAT 20 |
| FR-08 去重 | T1.6 | pipeline | send 响应 removed_duplicate | test_send_pipeline.py 批内号码去重 |
| FR-09 黑名单 | T2.1 | blacklist | web/admin/blacklist | UAT 14/28 |
| FR-10 敏感词 | T2.2 | services/sensitive.py | web/admin/sensitive-words | UAT 14 |
| FR-11 配额/限流 | T2.3/T2.4 | usage_reservation、usage_quota_entry、services/usage_ledger/, 版本化 Redis 投影 | send错误/preview/503失败关闭 | UAT 03/13/15 + PostgreSQL故障注入 |
| FR-11a 号码频控 | T1.6 | usage_frequency_subject、usage_frequency_alias、usage_frequency_entry、services/usage_ledger/ | send响应removed_freq_limit | UAT 07 + HMAC轮换/跨日/并发 |
| FR-12 模板 | T1.0b/T3.1 | sms_template, services/template.py | web/templates、web/templates/{id}/sync | UAT 19 |
| FR-13 签名 | T3.2 | sms_sign | web/signs、web/signs/{id}/sync、web/signs/{id}/adopt-existing | M3集成验收 |
| FR-14/15 告警 | T3.3/T3.4 | alert_log, services/alert.py | web/admin/alerts | UAT 12/16/20 |
| FR-25 异常检测 | T3.4a | stat_daily+Redis, anomaly.py | web/admin/alerts、web/reports/dashboard | UAT 26 |
| FR-27 任务健康 | T1.0c/T4.4/T4.5b | job_run, core/jobtrack.py | web/admin/jobs/{job_name}/trigger | UAT 27 |
| FR-16 查询/导出 | T4.1/T4.2 | phone_hmac, export_task密文 | web/batches、web/messages/{id}/phone/decrypt、web/reports/export | UAT 21/22 |
| FR-26 时间线 | T4.1 | sms_message+sms_reply | web/messages/timeline | UAT 28 |
| FR-17 统计 | T4.3-T4.5 | services/stats.py, stat_daily | web/reports/dashboard、web/reports/stats | UAT附加抽查 |
| FR-18/18a 应用用户 | T1.5/T4.5a | app、user_account、auth_identity、local_credential | web/admin/apps、web/admin/users、web/admin/users/{account_id}/sessions/revoke | UAT 01-04/23/29 |
| FR-19 参数与认证源 | T4.5b | sys_config、services/auth_provider.py | web/admin/configs、web/admin/auth-providers/{provider_code} | UAT 临时参数恢复 |
| FR-19a 真实联调退役 | D128 | development/test 强制 VENDOR_MOCK=1 | 已移除 | 配置、路由与部署静态检查 |
| FR-19b 主机安全日报与邮件退役 | D130 | 0002 归档旧配置，收回权限并关闭旧任务 | 已移除 | 路由、调度、部署与 PostgreSQL 存量升级测试 |
| FR-20 审计 | T4.6 | audit_log只增 | web/admin/audit-logs | UAT 04/10/21/22/27+附加 |
| FR-21 生命周期 | T4.7 | housekeeping + owner DBA流程 | 无 | G2/移交检查 |
| FR-22/22a 加密/OTP | T1.0/T1.6/T4.2 | services/crypto.py/masking.py | web/messages/{id}/phone/decrypt、web/reports/export | UAT 21/22/24/25 |
| NFR-01 性能 | T4.11 | perf_smoke.py 三阶段、perf_capacity.py 容量证据 | — | 隔离测试环境专项压测 |
| NFR-02 冷备 | T4.9a | deploy/failover.md | — | HANDOVER演练 |
| NFR-03/04 安全合规 | T0.4/T4.6/T4.10 | owner 与所有运行角色、secrets、加密、审计；`scripts/security_acceptance.py` | 全端错误/鉴权 | `docs/ACCEPTANCE.md` + G2 SEC-01–07 |
| NFR-05 可观测 | T4.8 | Prometheus/job_run/log/usage_projection_drift | dashboard/jobs | UAT 26/27 + 投影漂移与重建 |
| NFR-06 兼容/资源 | T0.2/T0.5 | Python3.12/PG16/Redis7/Node24 | — | 构建门禁 |

## D132 通知网关

| 需求 | 数据与实现 | 入口 | 主要回归证据 |
|---|---|---|---|
| 原短信接口与旧版数据库兼容 | `notify/release.py`、`migrations/d132` | `/api/v1/`、`/readyz` | `scripts/qingluan_baseline.py`、`test_notify_compat.py`、`test_notify_migration.py` |
| 服务身份、宿主签名与跨协议幂等 | `core/auth/notify.py`、`core/auth/host.py`、`services/notify/orders.py` | `/api/v2/notify/`、`/mcp` | `test_notify_host_postgres.py`、`test_notify_mcp_postgres.py` |
| 审批回避、短信桥接与计费 | `services/notify/review.py`、`notify/bridge.py`、`services/pipeline/bridge.py` | `/api/v2/web/notify-orders` | `test_notify_review_postgres.py`、`test_notify_sms_postgres.py`、`test_notify_bridge_postgres.py` |
| 独立通道、保留和结果回调 | `channels/delivery.py`、`notify/callback.py`、`notify/reap.py` | `worker-channel`、`worker-callback` | `test_notify_delivery_postgres.py`、`test_notify_retention_postgres.py`、`test_notify_callback_postgres.py` |
| 备用策略和四方核账 | `services/notify/fallback.py`、`services/notify/shadow.py` | `python -m app.notify_shadow` | `test_notify_fallback_postgres.py`、`test_notify_shadow_postgres.py`、`test_notify_observation_postgres.py` |
