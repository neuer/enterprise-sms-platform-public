# 青鸾通知网关

本版保留原有短信接口。新库结构可在所有新功能关闭时运行。新增能力只供独占 Mock 验收，生产配置拒绝打开任何通知开关。先读[启用、停用与回退](switches.md)，再按工作内容查阅。

| 工作 | 入口 |
|---|---|
| 核对兼容性和数据库权限 | [两个发布单元与恢复](compatible-rollout.md) · [库结构与角色](foundation.md) · [密钥挂载](../../deploy/secrets.md) |
| 申请权限、接入客户端 | [主体与配置](identity.md) · [REST](rest.md) · [宿主签发](host.md) · [MCP](mcp.md) · [接口定义](../../openapi.yaml) |
| 选择通道与内容 | [应用消息](transport.md) · [机器人](robot.md) · [邮件](mail.md) · [Webhook、并行和受限正文](parallel.md) |
| 审批、处理结果与数据到期 | [审批与保留](retention.md) · [结果回调](callback.md) · [一对一短信备用](fallback.md) |
| 值班、复核与停止放量 | [积压与恢复](pressure.md) · [影子核账](shadow.md) · [七日观察表](observation.md) |

## 附录与实现边界

固定原包的 26 份文件供差异核查。运行镜像只装入经适配的实现。未经验证的样例摘要没有签名效力。

| 受控输入 | 负责实现 |
|---|---|
| [db/01_tables.sql](original/db/01_tables.sql) | [d132/01_tables.sql](../../backend/migrations/d132/01_tables.sql) |
| [db/02_authority.sql](original/db/02_authority.sql) | [d132/02_authority.sql](../../backend/migrations/d132/02_authority.sql) · [d132/09_management.sql](../../backend/migrations/d132/09_management.sql) |
| [db/03_channel.sql](original/db/03_channel.sql) | [d132/03_channel.sql](../../backend/migrations/d132/03_channel.sql) |
| [db/04_bridge.sql](original/db/04_bridge.sql) | [d132/04_bridge.sql](../../backend/migrations/d132/04_bridge.sql) |
| [db/05_lifecycle.sql](original/db/05_lifecycle.sql) | [d132/05_lifecycle.sql](../../backend/migrations/d132/05_lifecycle.sql) |
| [db/06_access.sql](original/db/06_access.sql) | [d132/06_access.sql](../../backend/migrations/d132/06_access.sql) |
| [db/07_callback.sql](original/db/07_callback.sql) | [d132/07_callback.sql](../../backend/migrations/d132/07_callback.sql) |
| [db/08_reservation.sql](original/db/08_reservation.sql) | [d132/08_reservation.sql](../../backend/migrations/d132/08_reservation.sql) |
| [db/fk_plan.json](original/db/fk_plan.json) | [d132/fk_plan.json](../../backend/migrations/d132/fk_plan.json) |
| [db/steps.py](original/db/steps.py) | [d132/steps.py](../../backend/migrations/d132/steps.py) · [d132/plan.py](../../backend/migrations/d132/plan.py) |
| [integration/0004_qingluan_v2_foundation.py](original/integration/0004_qingluan_v2_foundation.py) | [versions/0004_qingluan_v2_foundation.py](../../backend/migrations/versions/0004_qingluan_v2_foundation.py) |
| [contracts/ordering.py](original/contracts/ordering.py) | [notify/ordering.py](../../backend/app/notify/ordering.py) |
| [contracts/release.py](original/contracts/release.py) | [notify/release.py](../../backend/app/notify/release.py) · [core/health.py](../../backend/app/core/health.py) · [scripts/compatible_rolling.py](../../deploy/scripts/compatible_rolling.py) |
| [contracts/dispatch.sql](original/contracts/dispatch.sql) | [notify/dispatch_sql.py](../../backend/app/notify/dispatch_sql.py) · [notify/dispatch.py](../../backend/app/notify/dispatch.py) |
| [contracts/callback_dispatch.sql](original/contracts/callback_dispatch.sql) | [notify/dispatch_sql.py](../../backend/app/notify/dispatch_sql.py) · [notify/callback.py](../../backend/app/notify/callback.py) |
| [contracts/redis.acl.in](original/contracts/redis.acl.in) | [scripts/prepare_runtime_secrets.py](../../deploy/scripts/prepare_runtime_secrets.py) · [deploy/redis-domain-entrypoint.sh](../../deploy/redis-domain-entrypoint.sh) |
| [contracts/redis-replay.acl.in](original/contracts/redis-replay.acl.in) | [scripts/prepare_runtime_secrets.py](../../deploy/scripts/prepare_runtime_secrets.py) · [channels/pacer.py](../../backend/app/channels/pacer.py) |
| [contracts/pacer.lua](original/contracts/pacer.lua) | [channels/pacer.lua](../../backend/app/channels/pacer.lua) |
| [contracts/pacing.py](original/contracts/pacing.py) | [notify/backlog.py](../../backend/app/notify/backlog.py) · [notify/pressure.py](../../backend/app/notify/pressure.py) · [channels/pacer.py](../../backend/app/channels/pacer.py) |
| [contracts/plan.example.json](original/contracts/plan.example.json) | [notify/plan.py](../../backend/app/notify/plan.py) · [tests/test_notify_foundation.py](../../backend/tests/test_notify_foundation.py) |
| [contracts/envelope.py](original/contracts/envelope.py) | [notify/envelope.py](../../backend/app/notify/envelope.py) · [notify/material.py](../../backend/app/notify/material.py) |
| [contracts/otp.py](original/contracts/otp.py) | [services/template.py](../../backend/app/services/template.py) · [notify/sms_material.py](../../backend/app/services/notify/sms_material.py) |
| [integration/notify_bridge.py](original/integration/notify_bridge.py) | [notify/bridge.py](../../backend/app/notify/bridge.py) · [pipeline/bridge.py](../../backend/app/services/pipeline/bridge.py) |
| [integration/callback_wire.py](original/integration/callback_wire.py) | [notify/callback_wire.py](../../backend/app/notify/callback_wire.py) |
| [mcp/adapter.py](original/mcp/adapter.py) | [app/main.py](../../backend/app/main.py) · [mcp/transport.py](../../backend/app/mcp/transport.py) · [mcp/actions.py](../../backend/app/mcp/actions.py) |
| [mcp/tools.json](original/mcp/tools.json) | [mcp/tools.json](../../backend/app/mcp/tools.json) · [mcp/catalog.py](../../backend/app/mcp/catalog.py) |
