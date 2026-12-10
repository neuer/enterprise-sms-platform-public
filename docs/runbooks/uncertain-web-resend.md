# Web unknown 人工重发（system_effect）

`completed_unknown` 是批次状态，`unknown_terminal` 是分片状态。对终态未知分片，只能经双人处置创建
child，不得把旧分片改回 pending，也不得绕过 Usage Ledger。

## 主体

- API 来源：真实 source app + 源批次 `dept`。
- Web 来源：受控内部 app `system-uncertain-resend`（正数 ID、日配额 10000、
  `usage_subject_kind=system_effect`），部门额度仍用源批次 `dept`。
- 禁止 `app_id=-1`、禁止把固定字符串 `web` 当作部门。
- system app 不出现在应用管理列表，也不能用 API Key 外呼。

## 值班

1. 管理员 A 提案 `resend_new_batch`，管理员 B 确认。确认时固化 `source_dept`。
2. Outbox worker 锁定 resolution 后构造 `UncertainResendContext`；HTTP 不能传入
   usage subject。
3. child 的稳定 biz_id 由 `uncertain_resend_biz_id` 生成。十进制 `manual-resend:<resolution>:<generation>` 超过 32 字符时，改用完整十六进制的 `ur:<resolution>:<generation>`。Pipeline
   成功但 child 映射前崩溃时，按该键找回，不双扣额度。
4. 源应用停用、类别收回、部门缺失、双人账号失效：转入
   `manual_intervention_required`，不要无限重试。
5. PostgreSQL / Redis / 锁超时：`retryable_effect_error`，可重投 Outbox。

## 指标

查看 `sms_uncertain_effect`、`sms_uncertain_effect_usage_subject_error`、`sms_uncertain_effect_oldest_pending_seconds` 和 `sms_uncertain_effect_child_recovered`。这些指标聚合数据库处置状态、错误原因、待处理年龄和找回的子批次，不使用账号、resolution、batch_no 或手机号标签。[指标定义](../../backend/app/services/metrics.py)
