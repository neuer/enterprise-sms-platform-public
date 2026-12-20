# 配额与频控事实账本恢复手册

PostgreSQL 的 `usage_reservation`、配额明细、频控主体/alias/明细和 `usage_projection` 是唯一事实；Redis 只保存带版本的绝对值投影。发送入口遇到 Redis 不可确认、已有重建进行中或不能建立有效 ready marker 时返回 HTTP 503 `USAGE_PROJECTION_UNAVAILABLE`。不得临时关闭此失败关闭边界，也不得手工把 Redis 计数设为零。

HMAC 轮换或并发若使同一号码出现多个 `usage_frequency_subject`，主体归并必须同时把
verify 及历史 market 窗口的 `usage_projection` 绝对值写入 canonical 键。只改 alias/entry 会留下
孤立投影并低估后续频控。过期 source 投影只有在仍被未终态 counted 明细引用时，才写成
expires_at 已过期的 canonical 墓碑供后续驳回/过期/取消释放命中；无引用则删除且不得
重建过期限流。生产轮换前确认该归并已上线，并盘点是否仍有一个号码对应多个未过期频控主体。

> **生产边界：**生产通用 `exec` 已失败关闭，当前也没有 lifecycle lock、持久状态、审计
> receipt 和失败恢复均闭合的专用“账本解释/投影重建”入口。因此本手册中的生产手工解释和
> 手工重建当前均为 **No-Go**；不得用 raw Compose、通用 `exec`、`docker exec`、临时容器或
> 直接连接 Redis/数据库绕过。事故时保持发送失败关闭，保留漂移/Outbox 聚合证据并发起受控
> 修复变更。5 分钟巡检恢复超时预留，确认漂移后按事实表执行版本化绝对覆盖并复核；
> 不得用容器命令或 Redis 手工改数代替。发送入口自身的 `ensure_ready` 自动重建仍是
> ready marker 缺失时的正式路径：PostgreSQL 存在有效事实时，它先抢短时重建锁，再按
> 事实表覆盖；数据库确认没有当前有效投影时可直接建立当天 marker。抢锁失败、Redis 不可确认或重建失败时继续返回 503。两条自动路径都不授权
> 任何人工容器命令。

## 状态与自动恢复

- `reserved`：已建立受理事实，尚未与批次同事务提交。
- `committed`：批次已保存，额度和 accepted 号码频控继续占用。
- `release_requested`：终态或受理失败已在同一事务写入唯一 `usage.release` Outbox；PostgreSQL 绝对投影已扣减。
- `released`：Outbox 已把当前绝对投影覆盖到 Redis，重复消费不再扣减。
- `uncertain`：PostgreSQL 已写入事实，但 Redis 投影写入未确认；发送失败关闭，巡检会把超时预留转为释放请求。

`app.tasks.reconcile_usage_projection` 每 5 分钟恢复超过 10 分钟的 `reserved/uncertain` 预留，比较 PostgreSQL 与 Redis 的聚合差异；差异非零时按事实表做版本化绝对覆盖并再量一次；零漂移时仍检查 ready marker 和遗留重建屏障，并尝试恢复。指标为：

- `sms_usage_projection_drift_dimensions{kind="quota|frequency"}`；
- `sms_usage_projection_drift_absolute_delta{kind="quota|frequency"}`。

差异非零时产生 log-sink critical 告警。指标、告警和任务结果只包含聚合数量。

排查时先看不一致维度数。Redis 计数或版本缺失、损坏以及版本不符都会计入该指标，
即使 PostgreSQL 的计数为零。绝对差额只累计有效计数的差值，以数据库 BIGINT 上限封顶，
因此差额为零仍可能需要恢复。就绪标记必须为 `1`，其他内容按标记缺失处理。
已有计数丢失版本或版本异常时，普通写入会失败关闭。只有持有重建锁的任务可修复
缺失或损坏的版本，重建不会覆盖 Redis 中有效的更高版本。

如果 PostgreSQL 已有当日配额明细或本窗口频控占用，却缺少对应的有效投影，
受理会失败关闭，部门配额预检也不会把该缺口显示成零用量。Redis 重建只复制
PostgreSQL 的投影，不能补齐数据库本身的缺口。此时保留失败状态，按故障流程核对明细。

## 无 PII 解释

生产如需按批次或预留 UUID 解释计数来源，必须等待专用受控 action 实现并通过契约测试；
不得从生产容器直接调用内部 Python CLI。下列命令只用于隔离的 development/test 项目做
实现验证，不是生产操作步骤：

```bash
cd backend
uv run python -m app.cli usage-ledger-explain --batch-no <32位批次号>

uv run python -m app.cli usage-ledger-explain --reservation-id <UUID>
```

输出只包含应用/部门、配额维度、不可逆主体 UUID、窗口、是否计数和释放状态；不得扩展为手机号、密文、HMAC、摘要或密钥版本的回显。

## Redis flush 或漂移后的安全重建

1. 记录当前两组漂移指标、Outbox backlog/dead 数量和 API 503 比例，不读取或导出号码维度。
2. 确认 PostgreSQL 正常，数据库 Alembic head 与当前发布清单一致；不要清空事实表、改写状态或删除 Outbox。
3. 保持发送失败关闭并停止手工处置。由一个受控发送请求触发 `ensure_ready` 的自动重建；并发
   请求在锁持有或依赖不可确认期间继续 503，不得靠重试风暴催促恢复。Lua 版本比较必须拒绝旧
   快照覆盖更新值，自动重建审计只记录聚合维度数量。
4. 下一次巡检在确认漂移后按事实表执行版本化绝对覆盖并复核两组指标；不得因巡检成功退出
   就解除失败关闭。只有自动重建成功、随后两组漂移指标归零、critical 告警不再新增且发送入口
   不再返回 `USAGE_PROJECTION_UNAVAILABLE`，才可恢复业务。自动路径失败时，人工容器重建仍为
   **No-Go**；不得把 development/test 的 `python -m app.cli usage-projection-rebuild` 搬到生产，
   也不得用 Redis `SET/DEL/FLUSH*` 直接修数。运维中心可手动触发同一巡检任务，不另开 CLI。
5. 若仍有差异，继续保留失败关闭，检查 Outbox dead-letter 与
   `release_requested/uncertain` 聚合数量；不得用 Redis `SET/DEL/FLUSH*` 直接修数。

隔离 development/test 项目可用以下命令验证重建实现；它不构成生产授权或演练证据：

```bash
cd backend
uv run python -m app.cli usage-projection-rebuild
```

## 保留与降级

`usage_ledger_retention_days` 默认 90 天。housekeeping 仅删除超过保留期、窗口已过期且状态为 `released/committed` 的事实，并清理无引用频控主体；仍有关联分片分摊、活动预留或正在释放的事实继续保留。当前 Alembic 基线禁用 downgrade，恢复按发布与备份手册操作。

## Web unknown 人工重发主体

Web 来源 `unknown_terminal` 经双人批准后的重发不得使用 `app_id=-1` 或固定部门
`web`。计费走受控 system app `system-uncertain-resend`（`system_effect`），部门
额度使用源批次真实 `dept`。缺 dept 或无法重建主体的存量处置进入
`manual_intervention_required` / `source_context_invalid`，不得猜测部门后重试。
详见 `docs/runbooks/uncertain-web-resend.md`。
