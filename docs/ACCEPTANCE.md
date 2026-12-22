# 可执行安全验收矩阵

本文件只维护稳定的“能力 → 唯一实现 → 自动证据”映射。需求结论以 `PRD.md` 为准，
接口以 `openapi.yaml` 为准，数据模型以 `schema.sql` / Alembic 为准。日期、提交、
测试数量和 PASS/BLOCKED 快照不在仓库内重复记账：CI 事实以 GitHub 为准，生产候选
事实以变更单和 release manifest 为准。

无人值守环境固定使用 `VENDOR_MOCK=1`、`AUTH_MOCK=1` 和告警 `log-sink`；禁止请求
真实 LDAP、厂商、企业微信或 SMTP。

## 执行层级

| 层级 | 入口 | 证明内容 |
|---|---|---|
| 单元/集成 | `pytest` | 服务唯一实现、状态机、仓储 SQL、API 鉴权和 mock 契约 |
| 运行态安全 | `python3 scripts/security_acceptance.py` | Compose HTTP/DB/log 黑盒安全边界 |
| 完整契约 | 在 backend 目录以 Mock 测试配置执行 `uv run --locked python ../scripts/check_contract.py ../openapi.yaml` | FastAPI 与 OpenAPI 字段、安全和响应零差 |
| 完整 G2 | `scripts/verify_all.sh` | 静态规则、覆盖率、迁移、干净栈、UAT、前端、PostgreSQL 权限与 Redis AOF 持久化烟测 |
| 专项性能 | `docs/PERFORMANCE.md` | 隔离测试环境中的有界压测、全日压测及独立性能证据 |

## 可靠发送与基础安全

| PRD 能力 | 事实源/唯一实现 | 自动证据 |
|---|---|---|
| 加密、密钥版本、手机号 enc/hmac/mask | `services/crypto.py`、Docker secrets | `test_crypto.py`、`test_settings.py`、migration/invariants |
| 计费条、模板变量与签名 | `billing.py`、`template.py`、`sign.py` | billing/template/sign 系列测试 |
| API Key、JWT、LDAP real/mock 共享防护 | `core/apikey.py`、`core/auth/` | auth/apikey/auth_api 测试；SEC-01/02/03 |
| 分类、幂等、频控、配额、OTP 持久化打码 | `services/pipeline/`、`services/category.py`、`services/usage_ledger/`、`services/masking.py` | send/pipeline/acceptance_controls；SEC-06 |
| 厂商适配、raw 先落地、uncertain 禁止自动重发 | `vendor/zhihui.py`、report/reconcile 服务 | vendor/report/uncertain/recovery 测试 |
| FR-05a 失败重发 | `services/resend.py`、`sms_batch.resend_of` | `test_resend.py`、messages API、完整契约；UAT 18 |

## 管控与 Web 发送

| PRD 能力 | 事实源/唯一实现 | 自动证据 |
|---|---|---|
| 黑名单、敏感词、营销发送拒绝 | blacklist/sensitive/pipeline | blacklist/sensitive/pipeline_rules、Web API 测试 |
| 审批回避、过期回补、时间窗、取消/改期 | approval/scheduling | approval/scheduling/scheduler 测试 |
| Web 通知、旧上传和试发入口关闭、历史数据保护 | web_messages、D131 迁移 | web_messages_api、runtime_event_retention_postgres、UAT 09/10 |
| PostgreSQL 事实源与 Redis 对账恢复 | reconcile/queue recovery | recovery_reconcile/queue_recovery 测试 |

## 运营闭环

| PRD 能力 | 事实源/唯一实现 | 自动证据 |
|---|---|---|
| 模板/签名申请、同步与厂商格式 | template/sign management + tasks | management/task/API 系列测试 |
| 余额与异常告警（空渠道写 alert_log 和日志） | balance/anomaly/alert | balance/anomaly/alert 测试，均断言 log-sink |
| 回复、退订加黑与时间线输入 | reply ingest/query/task | reply 系列测试 |
| 回调引用任务、临时 body、HMAC、重试/dead | callback services/tasks | callback 系列测试；SEC-04 保存时 SSRF，出站前 rebinding 单测 |

## 报表、审计与交付

| PRD 能力 | 事实源/唯一实现 | 自动证据 |
|---|---|---|
| 批次/号码查询、授权解密、密文导出 | batch/operations/export | query/export/API 测试；审计仅引用测试 |
| 统计、成功率、仪表盘、报表 ECharts | stats/reporting/dashboard + frontend | stats/reporting/dashboard 与前端组件测试 |
| 用户、运维中心、审计只增、任务健康 | user/admin/ops/jobtrack | user/admin/ops/jobtrack/audit coverage 测试；SEC-02/05 |
| 生命周期、owner/app 分离、迁移一致性 | housekeeping/DBA/Alembic | housekeeping/partition、迁移双空库、G2 权限检查 |
| Prometheus、部署与冷备 | metrics、deploy 文档与脚本 | metrics/deployment/failover 与 restore_drill 测试；实际加密恢复演练按交接流程单独留证 |
| NFR-03/04 安全合规 | `scripts/security_acceptance.py` | SEC-01–07：鉴权、注入、SSRF、audit PII、OTP、日志与 secrets |

## 运行态安全命令

在 dev profile 已启动且 `python -m app.cli seed-dev` 完成后执行。以下使用 local_test.sh 的默认 Web 端口，与 G2 一样经 Nginx 检查：

```bash
python3 scripts/security_acceptance.py \
  --base http://localhost:${WEB_PORT:-18180} \
  --compose-file deploy/docker-compose.yml \
  --secrets-dir deploy/secrets
```

脚本输出 SEC 编号和检查摘要；不会输出 JWT、API Key、手机号、数据库命中载荷或 secret 值。它验证
viewer 无管理权限、SQL 元字符不能绕过参数化查询、loopback callback 保存前被拒、audit
无手机号载荷、verify OTP 已打码、全栈日志无手机号和已知凭据。

## 通知网关

本地验证还要设置 `CHANNEL_MOCK=1`，使用独立数据库、三域 Redis、合成身份及模拟接收端。
沿用上面的 G2 与发布控制验收，另按[功能边界](d132/README.md)保留以下证据。

| 能力 | 可执行入口 | 必须验证 |
|---|---|---|
| 旧约与发布恢复 | `scripts/qingluan_baseline.py`、`test_notify_rolling.py`、`test_notify_recovery.py` | 旧契约无漂移，0003 可用，0004 逐步恢复，故障回退后复核全部开关和擦除 |
| 协议与审批 | `test_notify_ingress.py`、`test_notify_mcp_postgres.py`、`test_notify_review_postgres.py` | 同一业务号只建一单，签名与权限独立复核，拒绝越权审批并经真实浏览器复核 |
| 五通道和限流 | `test_notify_parallel_postgres.py`、`scripts/notify_pacing.py`、`scripts/notify_capacity.py` | 按[容量验证](PERFORMANCE.md)测双区占满时的 v1 实际发送、物理桶窗口、隔离进程峰值和恢复 |
| 一对一备用 | `test_notify_fallback_postgres.py`、`test_notify_bridge_postgres.py` | 仅明确安全拒绝且预授权有效时激活一次。未知、撤权或并行均不触发 |
| 日切核账 | `test_notify_observation_postgres.py`、`test_notify_shadow_postgres.py` | 合成七日逐日勾稽，注入错账冻结扩量。真实观察与告警送达另行验收 |
