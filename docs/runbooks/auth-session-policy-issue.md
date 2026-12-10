# AD 会话策略签发世代与回滚

新建数据库从 `0001_schema_v16` 初始化权威策略行，`revision=1`、`min_accepted_policy_revision=1`。部署当前基线不会批量递增所有 AD 账号的安全版本。

## 签发与校验

1. 管理员修改 AD 完整认证期限时，配置事务更新期限并递增 `revision`，保留最低接受世代。
2. API 对账器读取 PostgreSQL 权威行，单调发布到 auth Redis，核对后更新进程内快照。认证请求只消费已验证且新鲜的快照。
3. AD Access/Refresh 必须携带有效的 `auth_policy_version`，且不低于最低接受世代。初始基线签发的世代 1 满足此条件。会话还须满足账号安全版本、原始 AD 认证时间及令牌截止时间等约束。

[策略初始化](../../schema.sql) · [配置事务](../../backend/app/services/admin_repository.py) · [对账器](../../backend/app/core/auth/session_policy_sync.py) · [令牌校验](../../backend/app/core/auth/jwt/__init__.py)

## 验收

- 当前策略 15 分钟时签发的会话，后来提高到 480 分钟，仍在原 15 分钟 Deadline 到期。
- 策略不可用时登录返回 `503 AUTH_SESSION_UNAVAILABLE`，响应不带 refresh Cookie。
- `auth_legacy_policy_fallback_total` 保持 0。

## 回滚

- 应用回滚到旧二进制前，不要 drop `min_accepted_policy_revision`。
- 回滚时保留已生效的世代、账号安全版本和撤销事实；已撤销的会话须重新登录。
- 禁止把 Redis 策略改回普通 `SET`，禁止在登录请求里发布或修复策略。
