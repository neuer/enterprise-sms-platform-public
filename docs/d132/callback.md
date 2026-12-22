# 通知结果回调与单通道验收

## 谁会收到通知

旧应用保持原有 v1 回调行为。只有全局 `callback_v2` 与本应用的 `v2_callback_enabled` 同时有效，结案事务才生成 v2 结果任务。开启前须按[身份配置](identity.md)操作。全局开关关闭期间产生的终态不会在重新开启时补投。应用的地址、密文或状态变化自动停用该应用的 v2 配置。重新启用须提交下一配置版本，密钥密文变化还须递增密钥版本。

首次终态把 `terminal_at` 固定在数据库时钟。后续修正不延长材料保留期。同一订单仅在结论或失败码变化时增加结果版本。接收方以任务 ID 去重，按订单 ID 保存最大已应用版本。乱序时忽略较低版本并返回 2xx。接收端提交成功但响应丢失时可能重复收到同一任务。

## 如何验签

用收到的原始字节验签。按配置和密钥版本取本应用密钥，核对任务头和正文 ID 相同。签名输入为下述四行 ASCII 前缀，每行末尾都是一个 LF，随后紧接原始 UTF-8 JSON。使用 HMAC-SHA256，结果按小写十六进制恒定时间比较。编码示例见[七字段参考实现](original/integration/callback_wire.py)。

```text
qingluan/callback/v1
<X-Notify-Task>
<X-Notify-Config>
<X-Notify-Key>
```

请求头 `X-Notify-Signature` 以外的内容不能代替验证。正文只有 `task_id`、`order_id`、`event_kind`、`result_version`、`overall_status`、`reason_code`、`created_at`。时间按该协议使用 UTC 六位小数和 Z。`accepted_by_provider` 表示供应方接受，不能据此认定收件人已阅读。`POST_CHECK_FAILED` 保留已完成的通道尝试或受限排除记录，不能由外部请求自行指定。

## 哪些情况需要处置

| 数据库事实 | 动作 |
| --- | --- |
| 已租出，工作尚未开始 | 调度器在到期后核实身份和代次，允许原工作重新发布。迟到的发布确认不能覆盖新租约。 |
| 通道已开始，响应无法确认 | 保留未知结果和尝试证据。禁止再次调用、自动换通道或转短信。 |
| 回调非 2xx、断开或超时 | 同一签名依次等待 1、5、15、60、240 分钟。首次生成后最多 24 小时。 |
| 旧任务尚未开始，配置已变化 | 任务进入 `dead/CONFIG_CHANGED`，工作结束。已取得调用许可的请求可能已出站，不向新地址转发。 |
| CIDR 校验失败、密钥无效、重试耗尽或超期 | 记录封闭原因，检查 `alert_log` 的 `callback_dead`。不把目标、正文或密钥复制到告警。 |

调度器在原生派发和心跳之后通过有界扫描调用 `notify_result` 和 `notify_callback_step`。调度身份不持有回调投递私钥。回调 worker 只接受回调队列的三字段引用，领取后再次核验配置，提交开始记录后才发起请求。保存、启用、出站均检查内网边界。出站固定已获准地址，禁用重定向。

通道回收、回调回收和父单结案各自记住扫描位置，每类每次最多处理 8 条。通道与回调按数据库时间取到期工作，同一到期时间用工作 ID 或任务 ID 排序。通道选取候选时跳过正被锁定的 Outbox 行，后面的可用行仍可进入当页。候选页事务先释放行锁，逐条回收时再按既有锁序核验授权、租约和调用证据。

逐条回收时，每次取锁最多等待 100 毫秒。调度角色对回调任务和父单只有列级读权限，由受限函数取锁。若函数报告锁冲突（`55P03`），同页下一条改用 1 毫秒的锁等待，连续冲突时沿用。成功、遇到其他错误或开始新页都恢复 100 毫秒。超时的事务回滚，任务保留待查。

派发器每轮最多使用 300 毫秒。剩余时间不足一次正常锁等待时，不再发起新的巡检事务，也不推进未尝试行的游标。下次从上次已尝试的位置继续。如果中断发生在回调扫描中，下次先检查待结案父单，反之亦然。扫到末页后回头检查暂缓项。进程重启可以从头复核，是否允许重新发布仍由数据库根据调用证据和租约决定。

## 本地检查

在已核实可销毁的隔离环境，从根目录运行以下命令。仅使用合成测试角色及内存传输替身。

```bash
bash scripts/verify_vendor_postgres_recovery.sh \
  tests/integration/test_notify_delivery_postgres.py \
  tests/integration/test_notify_callback_postgres.py \
  tests/integration/test_notify_recovery_postgres.py \
  tests/integration/test_notify_pipeline_postgres.py
```

再用[隔离开关](rest.md)和[控制域恢复步骤](pressure.md)核对代理、真实队列和 Mock 接收端。先测未开通应用，再开启一个合成应用。重放同一请求、停消费者、重启控制域、撤权、检查过期积压、关停新增入口。每次清点 `notify_outbox`、`notify_leg_attempt`、`notify_callback_task`、`sms_batch` 和 `usage_reservation`。单通道场景短信批次和费用增量均须为零。
