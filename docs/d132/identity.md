# 通知身份与受控开通

管理员在 API 容器的可信交互终端运行 `python -m app.notify_console`。每次只办理一个操作，命令行、环境和管道均不接收配置。终端关闭录屏、会话归档和回显。输入一行 JSON 后，按原登录方式认证，管理员另需绑定该笔参数的单次重认证。交接分别由两人独立登录。无管理员、应用、部门或人员时使用既有开户流程，本入口不会初始化管理员、授予角色或启用流量。

## 凭据和操作权限

| 入口 | 可用身份 | 可用权限 | 拒绝示例 |
| --- | --- | --- | --- |
| v1 | 现有应用 Key 或对应 Web 会话 | 原路由原权限 | 仅出示 v2 Key |
| REST v2 | 单个 X-Api-Key，服务或 Agent | 发现、模板、预览、发送、查询分别要求 `discover`、`templates`、`preview`、`send`、`query` | 旧 Key、Bearer、重复或混合头、错误来源 |
| MCP | 单个 Bearer，同一身份域，签发有效期最多 900 秒 | 五个工具采用同一组 scope，健康信息还需 `capabilities:health` | 长期凭据、混合头、模型自报授权方式 |
| 配置终端 | 当前管理员，交接限同部门在职审批人 | 经现有会话和数据库锁核实的指定操作 | 使用申请人身份自批、跨部门签认、同人二签、旧代次 |

上述权限还受版本、业务开关、部门、应用及模板约束。Agent 和 Copilot 必须提供外部宿主签名，凭据本身不能代签。未开通的传输保持关闭。策略和回调元数据的写入不会开启运行开关。

## 从空配置开通

使用真实存在的应用和账户 ID，每个主体、策略族和凭据各有独立 UUID。以下示例只说明字段和顺序。所有 ID 均为占位值，替换后逐条交互输入。不要把凭据或生产配置写入示例。

```json
{"op":"budget.advance","app_id":1,"version":1,"daily_segments":0}
{"op":"principal.create","app_id":1,"principal_id":"00000000-0000-4000-8000-000000000001","policy_id":"00000000-0000-4000-8000-000000000002","kind":"standard_service","name":"notice","owner_id":2,"channels":["wecom_app"],"categories":["notice"],"lanes":["bulk"],"free_limit":1,"max_recipients":1}
{"op":"template.create","app_id":1,"template_id":1,"version":1,"channel":"wecom_app","category":"notice","source":"处理单 {1} 已完成","variables":[{"name":"ticket","pos":1,"max_len":20,"source":"validated_id_regex"}]}
{"op":"credential.create","app_id":1,"principal_id":"00000000-0000-4000-8000-000000000001","owner_generation":1,"credential_id":"00000000-0000-4000-8000-000000000003","scopes":["discover","templates","preview","send","query"],"ttl_seconds":900}
```

新 Key 只在提交后向终端显示一次，立即移交既有密钥管理流程。丢失或提交结果未知时先查审计。数据库仅存前缀及独立 pepper 计算的 HMAC。严禁从数据库导出明文或盲重试。发起配置前校验版本号，写入后核对应用、事件、事务号和摘要。审批人登录时也会核验绑定的账号和部门。

- `policy.advance` 携原主体、策略族、当前负责人代次、下一版本和完整策略。预算只使用 `budget.advance` 推进一版。新增短信授权要求已审同部门模板与已审签名，提供 `sign_id` 和对齐原变量位置及长度的声明，不能输入短信正文。
- `credential.rotate` 携应用、凭据 ID、`expected` 当前版本和 `grace` 秒数，限制 1 到 900 秒。旧代宽限结束前再次轮换被拒绝。`credential.revoke` 只需应用和凭据 ID，提交后阻断当前代和所有宽限代。
- `handover.request` 和 `handover.confirm` 均携应用、主体、原代次和同一新负责人 `owner_id`。两次签认限 15 分钟。原负责人、新负责人均需回避，确认时复查首签人。代次只在确认成功后推进。`principal.disable` 需要应用、主体和原代次。
- `template.disable` 按应用、模板、版本及通道撤销。`callback.rotate` 按应用、下一版 `version`、`key_version` 和 `enabled` 绑定现有回调配置的摘要。密文变化必须同时增加密钥版本。禁止通过此入口提交 URL 或回调密钥。

## 数据库边界

`sms_auth` 负责校验摘要及调用 `notify_rotate`、`notify_revoke`。`sms_accept` 通过 `notify_configure` 写入，不能读取凭据摘要。该函数要求同一笔事务的实名签名审计，核对操作、应用、事务号和数据库计算的配置摘要。`notify_lock_admission` 负责锁定授权并复验当前代或仍在宽限期的凭据。写入失败与审计一起回滚。

受限函数的拥有者与列级授权见 [配置迁移](../../backend/migrations/d132/09_management.sql) 和 [凭据迁移](../../backend/migrations/d132/06_access.sql)。运行身份无配置表的通用写权限。禁止把迁移身份或通道解密私钥挂入 API。
