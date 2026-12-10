# 发送准入 lane 心跳

`/readyz` 核对 API 启动配置、运行密钥、数据库迁移与分区、Redis 和认证策略等依赖。发送 lane 心跳单独判定；仅某条 lane 心跳过期时，就绪探针仍可通过，受影响的发送请求返回 `503 DEPENDENCY_UNAVAILABLE`。[就绪检查](../../backend/app/core/health.py)

## 故障域

| 缺失/过期组件 | verify / notice | market |
|---|---|---|
| `send-realtime` | 拒绝 `realtime_heartbeat_stale` | 按全局容量决定 |
| `send-bulk` | 按全局容量决定 | 拒绝 `bulk_heartbeat_stale` |
| `outbox-dispatcher` | 全部拒绝 `dispatcher_heartbeat_stale` | 全部拒绝 |
| 两条发送 lane 均过期 | 全部拒绝 `send_lanes_heartbeat_stale` | 全部拒绝 |

queue pause 使用同一映射：`realtime_paused` 只关 realtime，`bulk_paused` 只关 bulk。
全局硬容量 / 到期处理年龄 / dispatcher 仍是共同依赖，写在快照的 `state/reason` 上；
单 lane 心跳不把全局快照打成 CLOSED。

## 值班

告警标题优先使用：

- `realtime sender stale`
- `bulk sender stale`
- `outbox dispatcher stale`

不要用容器 ID、hostname 或 PID 当标签。生产才把缺失心跳当成 CLOSED；
开发/测试环境不会因空心跳表关发送。

## Outbox 业务等待与处理积压

`outbox_event.capacity_eligible_at` 是业务可执行时刻，和 dispatcher 的
`next_attempt_at` 基础设施重试时钟独立。回调合同内重试在同事务写入该锚点；
营销窗口延期沿原执行租约 CAS 更新。领取、发布失败、执行失败、租约恢复不能
向后移动锚点。未到期回调仍计入完整总量硬保护和所属应用保护，但不贡献全局软降级数量、
不提前累计逾期处理年龄；到期后
从该锚点持续计龄。authority busy 和任意故障退避不享受业务等待豁免。

数据库基线允许 `capacity_eligible_at` 为空。历史行缺少该时间时，准入查询使用 `created_at`，避免重置积压年龄。无需执行旧版本的回填 revision，也不得清空积压来放行。[准入查询](../../backend/app/services/send_admission_repository.py)

## 容量滞回、保持期限和预算

容量半阈值滞回使用 `capacity_hysteresis`，可保留 CLOSED 或 DEGRADED；
没有定时保持时 `hold_until=NULL`，不显示虚构倒计时。
`recovery_hold` 只表示带明确截止时间的 DEGRADED 保持。
不可变快照的 `budget_mode` 独立决定人数、计费条、分片和共享速率保护：
OPEN 使用 normal，CLOSED 一律拒绝，普通 DEGRADED 使用 degraded，
DEGRADED 滞回或有效 hold 使用 recovery。hold 中出现积压原因也不取消恢复预算。
CAS 败者只采纳新鲜且不更宽松的完整胜者状态，并重建预算模式。
`sms_send_admission` 读取持久化状态；过期/缺失时显示 CLOSED，不再按原始
Outbox 数量重算成 OPEN 而忽略保持期。指标不负责刷新或放行控制面状态。

`CLOSED`（含迁移初始化的 `closed/bootstrap`，以及 `outbox_backlog`
等运行原因）或过期控制面首次回到健康 facts 时，本次快照必须是
`degraded/recovery_hold`，并在同一行写入 `hold_until`。
`reason_code=bootstrap` 不豁免保持期；缺失或过期的初始化行按 CLOSED
处理，不得默认 OPEN。`state=open` 且带 hold 是非法组合，
数据库 CHECK 会拒绝。已有 hold 或容量滞回不因 15s `valid_until` 过期
重开 hold；每次仍加载新 facts，hold 到期且 facts 低于退出阈值后进入 OPEN。
读取到旧的 `degraded/recovery_hold + NULL` 时按滞回处理，并在下次保存时规范化为 `capacity_hysteresis`。数据库 CHECK 要求新写入的 `recovery_hold` 带有截止时间。
hold 到期前营销仍拒绝。verify/notice 使用
`recovery_max_recipients`（默认 20，不得高于普通 degraded 上限），
以及预计计费条/分片上限。超出返回稳定 reason：

- `recovery_volume`
- `recovery_segment_cost`
- `recovery_rate`

均为 `503 DEPENDENCY_UNAVAILABLE` + `Retry-After`，不要把积压数量或阈值
写进响应。多 API 实例共享 `admission:recovery:window`，按 Redis TIME 计算每秒
5 批、20 人、20 计费条预算。原因变化或状态版本递增继承同秒剩余额度，
不创建新桶。固定大小 hash 保留已观察到的最高 state_epoch，旧版本扣款失败；
即使高版本因额度已尽而被拒也推进围栏。无 TTL，避免闲置后旧版本复活；
不把最高版本作为高基数键。control Redis 不可确认或服务器时间倒退时失败关闭。

部署和回退必须保留共享窗口及控制面事实，同一环境的 API 应使用兼容的预算协议。

## 回调应用隔离

新发送先验证全局/lane/请求规模，再检查可信应用归属的回调事实。单应用
pending/retrying（包括尚未分发和未来重试）达到200，或尚未解决的 dead 达到20，返回
`503 DEPENDENCY_UNAVAILABLE`、内部reason=`app_callback_backlog`、Retry-After=5。
尚未解决指 `status=dead` 且 `last_error` 不是 `CallbackConfigRevoked`；
空原因和未知原因仍计入。永久撤销不占这 20 个名额。
两项都低于阈值后恢复到原全局检查；此门不创建独立恢复epoch或Redis预算。
这是固定安全保护上限，应用上限严格小于全局硬上限，不新增动态业务配置。

全局 `outbox_active` 和指标仍统计全部活跃Outbox；新增 `outbox_shared_active`
只用于全局软降级及其半阈值滞回，排除 `callback.ready`。callback dead不再触发
全局软降级。全局完整active达到2000、尚未解决的 callback dead 达到200仍全部关闭。
全量 dead 指标继续统计包括永久撤销在内的历史任务，准入计数不缩小该口径。硬状态
按原半阈值、60秒保持和共享恢复预算恢复。到期回调超过300/600秒未处理、
dispatcher故障、lane暂停及数据库/Redis不可确认仍按既有故障域拒绝。
因此隔离仅在未触发平台硬容量和真实基础设施保护时成立。

应用事实缓存最长5秒、每进程最多256个应用条目；缓存未命中加载与等待有界，
过期或失败不得使用旧允许结果。应用id由服务端已认证上下文传递，API必须为
正数；普通Web的服务端 `app_id=0` 无回调应用归属，只执行全局保护。
有应用归属的人工或系统重发执行对应应用门。幂等成功重放仍直接返回
原批次。回调重试时序、待处理及dead事实、submitted/uncertain处理均保持原合同。

数据库基线包含 callback_task 的应用与状态部分索引。不得以清空回调或删除保护事实实现恢复。
