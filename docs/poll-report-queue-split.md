# GetReport 独立队列与故障恢复

GetReport 的周期调度和人工触发都由 `worker-report` 消费 `realtime-report`。GetReply、状态报告超时扫描和 reconcile 使用 `realtime`。仓库已经包含路由、消费者、Outbox 和发布探针。某环境是否部署到该版本，须以实际发布记录为准。

## 任务如何到达 worker

| 入口 | 持久化与路由 | 到期和互斥 |
|---|---|---|
| Beat 周期 `poll-report` | Beat 启动时读取 `report_poll_seconds`，发送 `app.tasks.poll_report` 到 `realtime-report`；该任务的默认路由也是此队列。 | 周期消息 `expires` 等于轮询间隔。过期 tick 丢弃，raw 数据独立保留。 |
| 运维中心人工触发 | API 从调度定义取得队列，将 `job.trigger` 事件写入 PostgreSQL Outbox。dispatcher 投递 `app.tasks.outbox.trigger_job`，由 report worker 执行获准任务。 | 人工事件保留正常 Outbox 租约与恢复语义，无周期 tick 的到期时间。 |
| 执行 | worker 并发为 1。两种入口共用 control Redis 的 `lock:poll:report`，非阻塞获取，TTL 90 秒，每 30 秒续租。 | 抢锁失败返回 0。续租不确定时在安全点停止新拉取，已经收到的响应继续保全。 |

轮询间隔默认 60 秒，可在系统参数中配置。周期路由和 Outbox 队列白名单同时受代码与数据库约束。[调度定义](../backend/app/tasks/scheduler.py) · [任务路由](../backend/app/tasks/__init__.py) · [人工触发](../backend/app/services/ops_dispatch.py) · [Outbox 约束](../backend/app/services/outbox.py) · [数据库基线](../schema.sql)

## 消费者与资源

| 服务 | 唯一消费队列 |
|---|---|
| `worker-realtime` | `realtime` |
| `worker-report` | `realtime-report` |
| `worker-bulk` | `bulk` |
| `worker-callback` | `callback` |

Compose 为 report worker 设置独立 broker 凭据与 `REDIS_BROKER_ROLE=report`，使用 `sms_send` 数据库角色、control Redis、厂商和加密密钥，并挂载持久化的 `rawspill`。当前 CPU 配额为 1，内存上限为 768 MiB，数据库池为 2 且无 overflow。该服务关闭发送 lane 心跳。消费入口同时核对角色、队列和任务白名单。[Compose](../deploy/docker-compose.yml) · [Broker 权限](../backend/app/core/broker_authorization.py) · [Redis 故障域](../deploy/redis-ha.md)

生产发布的 `probe-workers` 向四个队列分别投递一次性探针，核验目标 worker、挑战值、实际消费队列、exchange 和 routing key。worker 禁用远程控制，验收使用这个受控探针。[发布入口](../deploy/sms-compose) · [探针实现](../backend/app/core/worker_probe.py)

## 原始响应与恢复

1. 先恢复加密 spill，确认仍持租并建立可写 stream，然后调用 GetReport。spill 配额耗尽时停止新拉取。
2. 捕获原始响应，使用 AES-GCM 加密并独立提交到 `raw_vendor_log`。落库后再次检查租约，才进入解析。解析失败保留 raw 及失败状态。
3. 在适配器默认上限下，完整、协议有效且不超过 4 MiB 的响应进入正常解析。完整超限且在 64 MiB 捕获上限内的响应可保全为 `complete_too_large`，只允许人工恢复。截断或协议无效的响应保留相应状态和告警，不得据此确认业务结果。
4. 诊断积压时核对 `poll_report` 任务结果和最新 `source='report'` 的 raw。抢锁返回 0 也可能产生成功的任务记录。结合队列深度趋势、worker 探针、raw 完整性和 `poll_lock_expired` 告警判读。Redis 队列深度不能证明某一响应已处理。
5. 不得清空队列、raw 或 spill 来推动恢复。超时发送仍为 uncertain，遵守原有防重复下发约束。[轮询任务](../backend/app/tasks/poll_report.py) · [保全与解析](../backend/app/services/report_ingest.py) · [轮询租约](runbooks/worker-fencing-recovery.md)

## 验收与回退边界

以该环境实际生效的 `report_poll_seconds` 作为 I；验收路由期间保持该值不变。

- **隔离 Mock 演练。** 停止 report worker 三个轮询周期，确认普通 realtime 发送继续执行。恢复后两个周期内队列深度应回落至 0–1。首个周期最多允许一个未过期旧 tick 加一个新 tick，随后每周期最多一次有效周期拉取。核对一次人工触发进入 `realtime-report` 并完成，一次正常 Mock 响应加密落 raw 后解析为 `processed=true`，且没有新增完整性严重告警。
- **生产观察。** 观察至少 `max(5 × I, 300 秒)`。四条 worker 探针均应通过且各自只消费指定队列。至少五个连续周期同时有成功的 `poll_report` 和新增的 report raw，最新 raw 的年龄不超过 `2 × I`。抢锁返回 0 的成功记录不能单独计入。
- **积压与故障。** 观察窗内专用队列稳态深度应为 0–1，无持续增长、非预期非终态报告队列 Outbox、双消费者持续拉同一账号、worker 重启、OOM 或数据库池超时。出现新增 `vendor_raw_persist_failed`、`vendor_raw_spill_failed` 或 `poll_lock_expired` 时停止验收并调查。另行做性能验收时记录 Send/s，本次拆队验收不以其提升为条件。
- **发布失败。** 激活失败且有上一成功版本时，release manager 尝试恢复该版本并复验就绪与 worker 探针。通过受控 `release status` 核对结果，禁止并行手工替换镜像、清队列或回退 schema。无可回退版本或自动恢复失败时保留现场。[发布管理器](../deploy/scripts/release_manager.py)
- **需要改变已发布的路由时。** 单独准备与当前 schema、消费者角色和 ACL 兼容的新候选。在维护窗口停止新的人工触发与周期投递，确认旧取数任务已经结束、原始响应已保全、报告队列深度为零、没有运行中的报告任务或该队列的非终态 Outbox。正在拉取的响应无法确认、raw/spill 状态不明、不能安全排空或两个环境同时拉同一账号时，停止切换并保留恢复证据。不得按旧拓扑临时让发送 worker 消费报告队列。

最初拆队采用先增加空闲消费者、再切换路由的两阶段设计。设计时的共享 ACL、测试部署和人工回退步骤已由现行合同取代。环境验收及回退按当前维护流程执行。[历史方案存档](https://github.com/neuer/enterprise-sms-platform-public/blob/c9d7eb7f3346baa1c7e7dcf357ad7914c5ee8176/docs/poll-report-queue-split.md) · [维护流程](../MAINTENANCE.md)
