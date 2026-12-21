# D132 宿主签发协议 v1

范围为隔离环境的宿主与 API 互通夹具。真实宿主兼容性未验证。宿主在模型外解析受众和受信变量、重建计划并签发。模型、API 和所有 worker 都没有签名私钥。宿主进程在模型调用结束后填入 `auth_envelope`，禁止向模型提供令牌或原始变量。API 从认证的主体读取签发方和 Copilot 注册位。Agent 和 Copilot 只能以此方式发起 notice，全部待审。

## 固定编码

- 输入为 §${"mode":"host_intent_token","intent_token":"…"}`。令牌长度 16 至 8192 个 ASCII 字节，JWS Compact 三段均为无填充 Base64URL。只接受 §${"alg":"EdDSA","typ":"ql-intent+jwt","kid":"local-v1"}` 三个头字段，kid 是 1 到 64 个字母、数字或 `_.-`。API 用挂载的 `host_intent_verify_pubkeys` 按 `十进制应用号:注册签发方:kid` 精确查找标准 Base64 编码的 32 字节 Ed25519 公钥。拒绝自行指定公钥地址和额外头。
- 负载只含 `iss, aud, app_id, principal_id, credential_id, intent_id, purpose, jti, iat, exp, plan_digest, sealed`。应用号为十进制字符串，主体及凭据为规范小写 UUID，签发者与注册值相同，受众为 `qingluan-v2`，用途为 `incident_notice`。意图和 jti 各为不带个人信息的 1–64 字节不透明引用，宿主用随机唯一 jti。iat、exp 为整数秒。有效期大于零且至多 900 秒。数据库当前秒从 iat 前 60 秒起有效，到 exp 时失效。
- `sealed` 仅包含 `nonce,ciphertext,wrapped`，均为无填充 Base64URL，解码后分别为 12、17 至 4112 和 93 字节。沿用附录信封，第一段用 API 入站公钥，域为 `host-ingress`，AAD 为规范 JSON 数组 `[1,app_id,principal_id,intent_id,jti,purpose]`。密文内 JSON 上限 4096 字节，只含 `targets,variables,initiator_id,binding_key`。目标格式沿用直送模型。受信变量恰好覆盖授权模板的 host_injected 槽，不接受与模型变量重叠的键。发起人为在职同部门账号的十进制字符串，非 Copilot 必须为 null。binding_key 为宿主为该意图随机生成并在重签时保留的 32 字节承诺密钥，使用无填充 Base64URL。禁止在其他意图复用。
- API 独立按附录 25 字段重建计划。将 `[1,通道+".target",应用号,坐标]` 和 `[1,通道+".render",应用号,[渲染结果,合并变量]]` 分别规范化，短信渲染数组首位另加签名。按 binding_key 计算 HMAC-SHA256 小写十六进制。计划的 UTC 时间去掉零小数并以 Z 结尾。规范化统一 NFC，键按 UTF-16 码元排序，禁重复键、浮点、孤立代理项和不安全整数。以 SHA-256 小写十六进制核验 plan_digest。请求指纹为含 biz_id 和 plan_digest 两字段的规范对象的 SHA-256。第二段按附录的 channel-target 域、独立密钥与 12 元组 AAD 封装，绝不复用第一段密文。
- 同 biz_id、意图、当前授权和原计划重送原令牌返回原单。以全新 jti 和严格更晚的 iat、exp 续签，其余不变，重新密封。续签仅可令有效期延长至订单截止。单号、已建腿和预算保持原值。重复提交已生效的同一 jti 返回原单，不重复追加。过期、坐标调换、错误签发方、错误发起人和验签失败统一拒绝。策略拒绝 403，结构校验 422，认领冲突 409。验真失败不落业务记录。诊断、审计与回显均不返回原令牌、变量或坐标。

合成时间向量使用 iat=1000、exp=1900。数据库秒 940 和 1899 可用，939 与 1900 拒绝。独立宿主夹具见 `backend/tests/notify_host_fixture.py`，正常、错位、重放及授权撤销见对应单元与 PostgreSQL 测试。
