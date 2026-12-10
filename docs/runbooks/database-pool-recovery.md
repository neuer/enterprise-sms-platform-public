# 数据库连接池容量与恢复

## 固定预算

连接池按 OS 进程、组件和数据库 DSN 分别创建并复用；同一进程中不同数据库角色可能同时占用各自的池。默认每池上限为 API 8+2、metrics 2+0、普通 worker 3+1、beat 和 background 各 2+0。Compose 运行两个 API 进程，realtime、bulk、callback 各有两个 prefork 子进程，report 有一个子进程并覆盖 worker 池为 2+0。

部署容量按实际进程内可能同时打开的每个组件/角色池分别累加 `pool_size + max_overflow`，并为心跳等独立连接、迁移、健康检查与 DBA 运维留足余量。增加进程、角色或并发前，须按同一公式复核 PostgreSQL 的 `max_connections`。

所有组件的 pool 获取、asyncpg 建连和 SQL 执行均有独立超时。不得把超时设为无限，不得在
JWT、dashboard、metrics、repository 或 Celery task 内调用 `create_async_engine`。

业务代码从 `database_engine()` 借用进程共享池，只用 `connect()` / `begin()` 上下文归还
连接、提交或回滚事务，不调用池级关闭。定时批次仓储不再提供无效的 `pooled` 开关。
进程退出由 `close_runtime_resources()` 统一关闭共享池；prefork 子进程继续丢弃继承池并
建立独立池。CLI 自建的短生命周期引擎仍由创建者显式 `dispose()`。

## 观测与告警

持续采集以下低基数指标：

- `sms_database_pool_connections{component,state="open|checked_out"}`；
- `sms_database_pool_budget{component}`；
- `sms_database_pool_acquisitions_total{component}`；
- `sms_database_pool_wait_seconds_total{component}`；
- `sms_database_pool_timeouts_total{component}`；
- `sms_database_pool_leaked_connections_total{component}`。

`checked_out` 长时间等于 budget、timeout 增长或 leak 非零时禁止通过扩大 overflow 掩盖。
先按 correlation ID 查慢 SQL/卡住的任务，再确认 PostgreSQL 锁、CPU、磁盘与网络状态。

## PostgreSQL 暂时不可用

1. 保持发送和 Outbox 的数据库事实边界，不清 Redis、不重放 `uncertain`、不重启数据库
   volume。
2. 确认调用在 connect/pool timeout 内失败，API 返回统一安全错误，worker 保留可重试事实。
3. PostgreSQL 恢复后观察 `pool_pre_ping` 淘汰失效连接；用健康读取和一条受控 Mock 业务流
   验证新连接可建立。
4. timeout 应停止增长，checked_out 回落；若不回落，滚动退出对应进程并要求
   `leaked_connections_total` 不增加。

## 滚动退出与 24 小时证据

候选发布前在同版本隔离环境执行 24 小时 API、worker、beat、metrics、Outbox 混合负载。
证据必须包含候选 commit、Compose 进程/并发配置、PostgreSQL `max_connections`、每组件
上述六类指标的起止值和峰值、一次短暂 PostgreSQL 断连及恢复、一次 worker child
滚动退出。通过条件：连接峰值不超过理论预算，恢复后能获取新连接，checked_out 最终归零，
timeout 只在故障窗口增长，shutdown leak 始终为零。证据不完整不得以短压测替代。
