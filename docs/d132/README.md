# 附录与实现边界

固定原包的 26 份文件供差异核查。运行镜像只装入经适配的实现。未经验证的样例摘要没有签名效力。

| 受控输入 | 负责实现 |
|---|---|
| [db/01_tables.sql](original/db/01_tables.sql) | backend/migrations 与 backend/app/notify 的数据库访问层 |
| [db/02_authority.sql](original/db/02_authority.sql) | backend/migrations 与 backend/app/notify 的数据库访问层 |
| [db/03_channel.sql](original/db/03_channel.sql) | backend/migrations 与 backend/app/notify 的数据库访问层 |
| [db/04_bridge.sql](original/db/04_bridge.sql) | backend/migrations 与 backend/app/notify 的数据库访问层 |
| [db/05_lifecycle.sql](original/db/05_lifecycle.sql) | backend/migrations 与 backend/app/notify 的数据库访问层 |
| [db/06_access.sql](original/db/06_access.sql) | backend/migrations 与 backend/app/notify 的数据库访问层 |
| [db/07_callback.sql](original/db/07_callback.sql) | backend/migrations 与 backend/app/notify 的数据库访问层 |
| [db/08_reservation.sql](original/db/08_reservation.sql) | backend/migrations 与 backend/app/notify 的数据库访问层 |
| [db/fk_plan.json](original/db/fk_plan.json) | backend/migrations 与 backend/app/notify 的数据库访问层 |
| [db/steps.py](original/db/steps.py) | backend/migrations 与 backend/app/notify 的数据库访问层 |
| [integration/0004_qingluan_v2_foundation.py](original/integration/0004_qingluan_v2_foundation.py) | backend/app/services 与 backend/migrations 的适配入口 |
| [contracts/ordering.py](original/contracts/ordering.py) | backend/app/notify 的传输、节拍、授权与派发逻辑 |
| [contracts/release.py](original/contracts/release.py) | deploy/scripts 发布控制与 API 健康探针 |
| [contracts/dispatch.sql](original/contracts/dispatch.sql) | backend/app/notify 的传输、节拍、授权与派发逻辑 |
| [contracts/callback_dispatch.sql](original/contracts/callback_dispatch.sql) | backend/app/notify 的传输、节拍、授权与派发逻辑 |
| [contracts/redis.acl.in](original/contracts/redis.acl.in) | deploy 的 Redis ACL 与控制脚本加载 |
| [contracts/redis-replay.acl.in](original/contracts/redis-replay.acl.in) | deploy 的 Redis ACL 与控制脚本加载 |
| [contracts/pacer.lua](original/contracts/pacer.lua) | backend/app/notify 的传输、节拍、授权与派发逻辑 |
| [contracts/pacing.py](original/contracts/pacing.py) | backend/app/notify 的传输、节拍、授权与派发逻辑 |
| [contracts/plan.example.json](original/contracts/plan.example.json) | backend/app/notify 的传输、节拍、授权与派发逻辑 |
| [contracts/envelope.py](original/contracts/envelope.py) | backend/app/notify 的传输、节拍、授权与派发逻辑 |
| [contracts/otp.py](original/contracts/otp.py) | backend/app/notify 的传输、节拍、授权与派发逻辑 |
| [integration/notify_bridge.py](original/integration/notify_bridge.py) | backend/app/services 与 backend/migrations 的适配入口 |
| [integration/callback_wire.py](original/integration/callback_wire.py) | backend/app/services 与 backend/migrations 的适配入口 |
| [mcp/adapter.py](original/mcp/adapter.py) | backend/app/notify 的顶层 ASGI 路由和五工具 Schema |
| [mcp/tools.json](original/mcp/tools.json) | backend/app/notify 的顶层 ASGI 路由和五工具 Schema |
