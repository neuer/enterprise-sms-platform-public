-- ============================================================
-- 企业短信管理平台 schema.sql  (PostgreSQL 16)
-- 当前 Alembic 基线 0001_schema_v16 直接读取下列 DDL。下方 v1.x 条目是历史变更记录，
-- 其中编号不再作为现役迁移执行。当前隔离恢复探针检查 15 个密文字段。
-- v1.6.116  2026-11-14
-- v1.6.116：0139 删除已下线真实联调的五张专用表及其专属授权、序列。
--          历史审计与普通短信事实保留；恢复探针覆盖剩余 16 个密文字段。
-- v1.6.115  2026-10-23
-- v1.6.115：stat_daily.test_scope 区分 all/test/normal。历史混合行只标 all，
--          不得默认成 normal。stat_scope_day 与当日分层快照同事务写入，
--          空日也要有标记。先部署显式 test_scope 读取者，确认旧读取者退出后
--          才写入三层并按日补算；应用回退不能回到会把多层相加的版本。
-- v1.6.114  2026-10-15
-- v1.6.114：运行观测明细有界压缩，历史累计值由固定维度归档保留。
-- v1.6.113：回调按应用限制新发送，增加 active/dead 准入查询部分索引。
-- v1.6.112：准入容量滞回与有期限的恢复保持分别约束，不用原因码决定预算。
-- v1.6.111：Outbox 业务等待计龄锚点独立于基础设施退避；NULL 保守取创建时刻。
-- v1.6.110：业务事务内持有授权主体锁，连接故障不留下授权与业务的部分提交。
-- v1.6.109：发送事务失败的固定分类计数，最小只追加/聚合读取权限。
-- v1.6.108：轮询租约故障以固定原因记入 worker_lease_event。
-- v1.6.107：审计载荷仅允许对象，顶层 batch_no 严格验证类型与格式。
-- v1.6.106：受控联调恢复绑定请求指纹；生命周期事实最小权限。
-- v1.6.105：临时密码独立期限；历史未改密凭据迁移时一次性宽限 24 小时。
-- v1.6.104：目录映射按事务去重安全版本失效，保留直接 DML 触发保护。
-- v1.6.103：UAT 受理关联与自动日报非敏感发信配置投影。
-- v1.6.102：分片未受理确认事实绑定处置代次，旧事实保守保留待核验。
-- v1.6.101：幂等结果到期证明与生命周期批次锁。
-- v1.6.100：内部发送的应用 SELECT 限于业务策略列，排除 API Key 认证材料。
-- v1.6.99：密码喷洒失败信号阈值；升级时推进准入策略 revision。
-- v1.6.98：来源准入策略阈值及单调 revision，复用 sys_config 权限和审计。
-- v1.6.97  2026-09-07
-- v1.6.97：批次活跃消息计数惰性初始化，回执按锁内差值更新，终态无需逐条扫消息。
-- v1.6.96  2026-09-07
-- v1.6.96：uncertain child 保存事务来源证明；存量默认待核验，不自动认领。
-- v1.6.95  2026-09-07
-- v1.6.95：回执超时领取代际、退避及公平调度随批次持久化，跨任务共享。
-- v1.6.94  2026-09-06
-- v1.6.94：sms_chunk 增加 failover_pending，safe reject 后持久化下一跳；
--          无下一供应商时按失败合同收敛，禁止留下 rejected+submitting。
-- v1.6.93  2026-09-06
-- v1.6.93：本地回执超时扫描独立于 GetReport；到期 sent 消息按批次
--          SKIP LOCKED 有界领取，并增加与查询匹配的部分索引。
-- v1.6.92  2026-09-06
-- v1.6.92：认证 Transition 孤儿 Due 成员写入运维死信，禁止猜测锁定/封禁事实。
-- v1.6.91  2026-09-06
-- v1.6.91：send_admission_state 禁止 open+hold，recovery_hold 只能是 degraded。
-- v1.6.90  2026-09-05
-- v1.6.90：Web unknown 人工重发使用受控 system_effect 主体与源批次
--          dept，禁止 app_id=-1 / 固定部门 web；usage_reservation
--          记录 subject_kind，存量缺 dept 的 Web 处置转入人工介入。
-- v1.6.89  2026-09-05
-- v1.6.89：供应商动态拆分必须同步扩充在途预留；占用态由
--          send_chunk_occupying_states() 定义，容量不足进入
--          split_capacity_blocked，子分片以 parent/generation/ordinal 幂等。
-- v1.6.88  2026-09-05
-- v1.6.88：AD Token 签发绑定 auth_session_policy.revision，最低接受世代
--          min_accepted_policy_revision 拒绝修复前回退 480/revision=1 的会话。
-- v1.6.87  2026-09-05
-- v1.6.87：send_inflight_balance = SUM(active reservations)；明细与聚合必须
--          同事务更新，COMMIT 时由延迟约束触发器校验，对账按公式修复漂移。
-- v1.6.86  2026-09-05
-- v1.6.86：acceptance-failed 只能释放 reserved 且未绑定批次的在途预留；
--          已绑定/materialized 行由触发器与 CHECK 拒绝，对账可恢复误释放。
-- v1.6.85  2026-09-05
-- v1.6.85：idempotency_claim 增加 active/completed/released/expired 状态机，
--          expires_at 为 PostgreSQL 权威租约；完成态与 batch 同事务绑定。
-- v1.6.84  2026-09-05
-- v1.6.84：sms_vendor_attempt 增加 inconsistent，供已提交分片与 invoking
--          撕裂时人工隔离；恢复器不得把 submitted chunk 降为 uncertain。
-- v1.6.83  2026-09-05
-- v1.6.83：AD 会话策略以 auth_session_policy 单行 revision 为权威围栏，
--          Redis 只接受单调 CAS；认证热路径不回退默认 480。
-- v1.6.82  2026-09-04
-- v1.6.82：幂等 Claim 以 PostgreSQL generation 为权威围栏，Redis 只保存
--          token:fingerprint:generation 精确载荷。
-- v1.6.81  2026-09-04
-- v1.6.81：sms_vendor_attempt 改为每个 generation 一行，invoking 后禁止
--          自动切换；UNIQUE(chunk_id, generation) 保证跨任务单调。
-- v1.6.80  2026-09-04
-- v1.6.80：send_inflight_reservation 补齐 batch_bound/materialize/release
--          与批次指针，从活跃批次重建在途余额。
-- v1.6.79  2026-09-04
-- v1.6.79：认证专项第二轮：锁定/封禁审计使用 sms_auth；日常改密增加
--          单调 credential_version 与安全版本 CAS。
-- v1.6.78  2026-09-04
-- v1.6.78：人工 uncertain 处置改为可恢复 effect；chunk 级额度补偿、
--          在途原子预留与跨实例 admission epoch。
-- v1.6.77  2026-09-04
-- v1.6.77：API Key 摘要增加显式算法标识；未分类行不得静默当作 SHA-256。
-- v1.6.76  2026-09-04
-- v1.6.76：供应商路由与 attempt 账本；uncertain/submitted 禁止自动
--          切换供应商。sms_metrics 只读 attempt.outcome/created_at。
-- v1.6.75  2026-09-04
-- v1.6.75：sms_metrics 可读 outbox_event.created_at，供发送积压准入
--          暴露最老 active Outbox 年龄；不扩大 sys_config 授权。
-- v1.6.74  2026-09-03
-- v1.6.74：生产应用默认仅 notice、成本限流与可审计豁免；禁止未授权
--          verify/market、无限配额和空白名单。
-- v1.6.73  2026-09-03
-- v1.6.73：uncertain 超过最大生命周期进入保守终态 unknown_terminal /
--          completed_unknown，并产生一次幂等最终 Callback；禁止自动重发。
--          批次状态名用 completed_unknown（17）以适配 VARCHAR(20)，语义即
--          审查项中的 completed_with_unknown。迟到可信回执写入
--          late_evidence_at，不回退 completed_unknown，也不抹除原 Callback。
-- v1.6.72  2026-09-03
-- v1.6.72：发送分片改为 child Outbox；prepare_chunks 只规划元数据，
--          不再在批次长事务内解密手机号。
-- v1.6.71  2026-09-03
-- v1.6.71：API Key pepper 使用独立 keyring；app 记录摘要版本，
--          data_hmac_key 轮换不得使既有 Key 失效。
-- v1.6.70  2026-09-01
-- v1.6.70：登录锁定/IP 封禁由 Redis Lua 原子建立不可续期 UUID 状态并
-- 幂等写入最小系统审计；AD refresh family 增加可配置完整重新认证时限。
-- v1.6.69  2026-09-01
-- v1.6.69：首次改密令牌增加 processing 短租约与 UUID fencing；高成本
-- Argon2 只允许在数据库 claim 后执行，超时旧请求不得提交或释放新租约。
-- v1.6.68  2026-09-01
-- v1.6.68：Outbox 队列白名单增加 realtime-report，为独立报告轮询
-- worker 建立前向兼容数据库合同；本版本不切换 poll_report 路由。
-- v1.6.67  2026-08-28
-- v1.6.67：允许精确关联已有厂商签名的 Outbox 任务，并授权 realtime
--          vendor-state-sync 写入 sign_adopt 系统审计。
-- v1.6.66  2026-08-24
-- v1.6.66：sms_send+realtime 允许 system-reconcile/raw_replay 系统审计；
--          人工终态不得更新 system_replay_audit_state
-- v1.6.65  2026-08-24
-- v1.6.65：raw_vendor_log 增加 system_replay_audit_state，系统重放终态与
--          审计补写分离；processing lease 续租以 RAW_LEASE_SECONDS 为唯一合同
-- v1.6.64  2026-08-24
-- v1.6.64：raw_vendor_log 增加 processing_lease_id/epoch/expires_at，
--          初始 poll、自动/人工重放与 parser 重评估共用 fencing；
--          processed/parse_state/replay_eligibility 交叉 CHECK 拒绝矛盾组合
-- v1.6.63  2026-08-23
-- v1.6.63：raw_vendor_log 增加 parse_state 与 replay_eligibility，
--          自动重放只认 automatic；确定性 HTTP/编码/JSON/包络进入
--          manual/never；无法判定的历史行保守回填，不得默认 automatic
-- v1.6.62  2026-08-22
-- v1.6.62：pre-0072 存量 raw 按密文长度与错误类型分类；无法证明完整的
--          历史行记 unknown_legacy，禁止普通自动/人工重放直至人工提升。
--          不改写 protocol_invalid
-- v1.6.61  2026-08-22
-- v1.6.61：raw_vendor_log.capture_state 增加 protocol_invalid；畸形
--          consume-on-read 头仍须保全正文，且不得进入普通自动重放
-- v1.6.60  2026-08-22
-- v1.6.60：raw_vendor_log 增加 capture_state，区分完整、完整但超自动解析上限
--          与截断捕获；截断 raw 不得进入自动重放
-- v1.6.59  2026-08-19
-- v1.6.59：reply_event 增加 is_optout（打码后内容判定的退订语标记），
--          支撑回复查询处置筛选；存量行保持 FALSE
-- v1.6.58  2026-08-18
-- v1.6.58：释放事件允许 uncertain-retry；活跃预留唯一索引排除 release_requested；
--          raw_vendor_log 增加 replay_attempts 自动重放上限；
--          stat_dirty_date 记录晚到回执归属日，统计聚合不再限固定 5 天窗口
-- v1.6.57  2026-08-17
-- v1.6.57：usage_projection.version 唯一；app 幂等作用域绑定 app_id
-- v1.6.56  2026-08-12
-- v1.6.56：LDAP 授权部门映射、黑名单 HMAC 轮换别名与精确查询加固
-- v1.6.55  2026-08-11
-- v1.6.55：模板正文上下文加密、敏感元数据手机号兜底约束、主体隔离用量键
-- v1.6.54  2026-08-11
-- v1.6.54：短信/回复展示正文上下文加密、拉取 raw-first HTTP 状态与密钥化回复事件键
-- v1.6.53  2026-08-11
-- v1.6.53：版本化幂等 HMAC、失败重发唯一事实、生命周期保留、callback 列权限与日报配置版本绑定
-- v1.6.52  2026-08-10
-- v1.6.52：厂商签名/模板 Bind 与单模板同步改由 realtime worker 消费精确 Outbox；API 不持凭据
-- v1.6.51  2026-08-09
-- v1.6.51：自治审计 HMAC 按 API/realtime/bulk 部署生产者域隔离
-- v1.6.50  2026-08-09
-- v1.6.50：审计事务上下文 HMAC 绑定；WeCom 使用 API 公钥/callback 私钥信封
-- v1.6.49  2026-08-09
-- v1.6.49：审计主体必须匹配事务上下文；系统事件绑定数据库角色与动作白名单
-- v1.6.48  2026-08-09
-- v1.6.48：企业微信 webhook 使用上下文绑定 AES-GCM 密文，历史明文升级时失效
-- v1.6.47  2026-08-09
-- v1.6.47：实时审计从事务上下文绑定稳定主体与关联 ID，拒绝新增 legacy_unknown
-- v1.6.46  2026-08-09
-- v1.6.46：敏感 sys_config 行启用 RLS；export 授权元数据禁止运行角色更新；
--           回调目标、Secret、明细开关或应用状态撤销时同事务隔离旧任务
-- v1.6.45  2026-08-05
-- v1.6.45：安全日报自动投递请求表补充 sms_send 最小读写授权（bulk worker 自动路径）
-- v1.6.44  2026-08-05
-- v1.6.44：approval_scan_seconds/scheduled_scan_seconds 纳入系统参数注册表（beat 启动读取）
-- v1.6.43  2026-08-03
-- v1.6.43：应用来源 IP/CIDR 白名单（allowed_ips，空数组=不限，仅 API Key 路径强制）
-- v1.6.42  2026-08-02
-- v1.6.42：安全日报记录区分自动/手动生成来源，支持手动重生成并立即投递
-- v1.6.41  2026-08-02
-- v1.6.41：安全日报管理审计证据只读视图（sms_send 最小 SELECT，不含载荷列）
-- v1.6.39  2026-08-01
-- v1.6.39：安全日报脱敏事实、独立 mailer 投递控制与管理员查询页面
-- v1.6.38  2026-07-29
-- v1.6.38：API 手动任务触发经 PostgreSQL Outbox 跨越 broker 隔离边界
-- v1.6.37  2026-07-29
-- v1.6.37：raw 解析/重放处理租约，阻止并发重复消费
-- v1.6.36  2026-07-29
-- v1.6.36：metrics 独立抓取凭据、列级只读授权与有界快照
-- v1.6.35  2026-07-29
-- v1.6.35：callback 签名材料固化与 v2 上下文绑定密文/导出帧
-- v1.6.34：首次改密令牌指纹、主体绑定与密码更新使用同一 PostgreSQL 事务
-- v1.6.33：七个运行职责数据库角色、显式最小授权与旧 sms_app 永久停用
-- v1.6.32：HTTP/任务/Outbox/callback/审计统一关联 ID 与双层载荷防泄漏
-- v1.6.31：导入源密文暂存、异步分块解析、租约恢复与 worker 背压
-- v1.6.30：Web 导入包 ready/reserved/consumed 可恢复预留与唯一批次绑定
-- v1.6.29：不可变 report/reply 事件事实、数据库去重与单调报告投影
-- v1.6.28：callback/export UUID 租约、fencing、稳定回调事件 ID 与租约事件证据
-- v1.6.27：配额/频控 PostgreSQL 事实账本、可恢复补偿与版本化 Redis 投影
-- v1.6.26：事务性 Outbox、租约/fencing、dead-letter 与确定受理语义
-- v1.6.25：授权、所有权、职责分离与审计统一使用稳定主体 ID
-- v1.6.27-hotfix：保留 auth_version 兼容列并与 security_version 事务级同步
-- v1.6.24：数据库权威安全上下文、统一 security_version 与 refresh 轮换
-- v1.6.23：导出任务不可枚举 ID、稳定主体与固化部门授权范围
-- v1.6.22：真实 UAT pre-batch 有界租约与崩溃恢复
-- v1.6.21：真实联调配置重置 operation 约束
-- v1.6.20：审批来源默认值兼容升级前 writer
-- v1.6.19：审批单固化创建时阈值；不可重建的历史记录显式标记未知
-- v1.6.18：真实联调测试号码跨 HMAC key 版本索引投影
-- v1.6.17：真实联调控制操作仅记录安全整数厂商错误码
-- v1.6.16：真实联调页面加密测试号码与无敏感控制操作
-- v1.6.15：真实厂商受控联调每日100计费条证据账本
-- v1.6.14：主体/认证源/身份/本地凭据分层账号模型
-- v1.6.13：sys_user.auth_version（角色变更与强制下线的事务级 JWT 失效依据）
-- v1.6.12：sys_config 登录账号失败阈值与锁定时长运行参数
-- v1.6.11：callback_report_event + callback_task.event_keys（报告回调重放事件快照）
-- v1.6.10：sms_chunk.retry_not_before（持久化重试到期时间）
-- v1.6.9：sms_chunk.submitting_since（提交领取时间与停滞恢复索引）
-- v1.6.8：audit_log PII 约束排除允许的 batch_no 顶层引用
-- v1.6.7：audit_log JSON 载荷 PII 数据库约束
-- v1.6.6：sms_chunk.uncertain_since（结果未知停留时间）
-- v1.6.5：sys_user 目录来源组与最近同步时间快照
-- v1.6.4：export_task.started_at（异步导出 worker 租约）
-- v1.6.3：告警 SMTP 无认证内网 relay 非敏感路由配置
-- v1.6.2：sms_sign.vendor_sign_id（BindSign/GetSignState同步依据）
-- v1.6.1：sms_batch.send_content_enc（可靠重投且OTP不落明文）
-- v1.6：owner/app 双角色 / 可过期幂等记录 / raw完整报文加密 /
--       callback无PII引用 / import_phone三列存储 / 导出密文落盘
-- v1.5：job_run(任务健康) / anomaly 异常检测参数
-- v1.4：unmatched_report(无主报告,迁移期对账) / verify_otp_mask 参数
-- v1.3：sms_template.var_specs(变量长度声明,厂商{sN}转换依据)
-- v1.1：category 分类 / 手机号三列加密 / raw_vendor_log /
--       import_task / callback_task / 双Key轮换 / uncertain /
--       audit_log 只增权限 / resend_of
-- v1.2：计费条(segments/quota_cost) / 号码级频控(freq_override,removed_freq) /
--       测试发送(is_test) / 营销同意留痕(consent_confirmed) /
--       stat_daily 计费条 / sys_config 频控与合规参数
-- 手机号规范：phone_enc BYTEA(AES-256-GCM, 应用层加密)
--            + phone_hmac CHAR(64)(HMAC-SHA256 hex, 精确查询索引)
--            + phone_mask VARCHAR(11)(如 138****0000, 列表展示)
--            + key_version SMALLINT(密钥轮换预留)
-- ============================================================

-- ─────────────── 数据库角色（等保：审计只增） ───────────────
-- 由独立 sms_owner 执行；运行进程按职责使用七个非 owner/非超级用户角色。
-- deploy/initdb/01-create-app-role.sh 先创建 NOLOGIN 占位角色；
-- provision-db-roles 再从独立 Docker secrets 设置 LOGIN 密码。
-- 本文件末尾显式授权，且永久禁用历史广权限 sms_app。

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ─────────────── 用户与权限 ───────────────
CREATE TABLE user_account (
    id            BIGSERIAL PRIMARY KEY,
    display_name  VARCHAR(128) NOT NULL DEFAULT '',
    dept          VARCHAR(128) NOT NULL DEFAULT '',
    role          VARCHAR(16)  NOT NULL DEFAULT 'viewer'
                  CHECK (role IN ('admin','approver','operator','viewer')),
    role_override BOOLEAN      NOT NULL DEFAULT TRUE,
    status        SMALLINT     NOT NULL DEFAULT 1 CHECK (status IN (0,1)),
    last_login_at TIMESTAMPTZ,
    auth_version     BIGINT    NOT NULL DEFAULT 1 CHECK (auth_version > 0),
    security_version BIGINT    NOT NULL DEFAULT 1 CHECK (security_version > 0),
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE auth_provider (
    id               BIGSERIAL PRIMARY KEY,
    code             VARCHAR(64)  NOT NULL UNIQUE,
    name             VARCHAR(128) NOT NULL,
    kind             VARCHAR(32)  NOT NULL,
    enabled          BOOLEAN      NOT NULL DEFAULT FALSE,
    draft_config     JSONB        NOT NULL DEFAULT '{}'::jsonb
                     CHECK (jsonb_typeof(draft_config) = 'object'),
    active_config    JSONB
                     CHECK (active_config IS NULL OR jsonb_typeof(active_config) = 'object'),
    draft_version    BIGINT       NOT NULL DEFAULT 1 CHECK (draft_version > 0),
    tested_version   BIGINT       CHECK (tested_version IS NULL OR tested_version > 0),
    active_version   BIGINT       CHECK (active_version IS NULL OR active_version > 0),
    last_tested_at   TIMESTAMPTZ,
    last_test_status VARCHAR(16)
                     CHECK (last_test_status IS NULL OR last_test_status IN ('success','failed')),
    created_at       TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ  NOT NULL DEFAULT now()
);

INSERT INTO auth_provider (code, name, kind, enabled) VALUES
('local', '本地账号', 'local', TRUE),
('ad', 'AD 账号', 'ldap', FALSE);

CREATE TABLE auth_identity (
    id                    BIGSERIAL PRIMARY KEY,
    account_id            BIGINT       NOT NULL REFERENCES user_account(id) ON DELETE RESTRICT,
    provider_id           BIGINT       NOT NULL REFERENCES auth_provider(id) ON DELETE RESTRICT,
    login_name            VARCHAR(64)  NOT NULL,
    normalized_login_name VARCHAR(64)  NOT NULL,
    external_subject      VARCHAR(256) NOT NULL,
    status                SMALLINT     NOT NULL DEFAULT 1 CHECK (status IN (0,1)),
    source_groups         TEXT[]       NOT NULL DEFAULT '{}',
    last_synced_at        TIMESTAMPTZ,
    created_at            TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at            TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_auth_identity_id_account UNIQUE (id, account_id),
    UNIQUE (normalized_login_name),
    UNIQUE (provider_id, external_subject),
    CHECK (normalized_login_name = lower(btrim(login_name)))
);

CREATE INDEX idx_auth_identity_account ON auth_identity(account_id);
CREATE INDEX idx_auth_identity_provider ON auth_identity(provider_id);

CREATE TABLE local_credential (
    identity_id         BIGINT      PRIMARY KEY REFERENCES auth_identity(id) ON DELETE RESTRICT,
    password_hash       TEXT        NOT NULL,
    must_change_password BOOLEAN    NOT NULL DEFAULT TRUE,
    temporary_password_expires_at TIMESTAMPTZ,
    CONSTRAINT ck_local_temporary_password_expiry CHECK (
      (must_change_password AND temporary_password_expires_at IS NOT NULL)
      OR (NOT must_change_password AND temporary_password_expires_at IS NULL)
    ),
    credential_version  BIGINT      NOT NULL DEFAULT 1,
    CONSTRAINT ck_local_credential_version_positive CHECK (credential_version > 0),
    password_changed_at TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE password_change_token (
    id                      BIGSERIAL PRIMARY KEY,
    token_hash              CHAR(64)    NOT NULL UNIQUE
                            CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    account_id              BIGINT      NOT NULL REFERENCES user_account(id) ON DELETE RESTRICT,
    identity_id             BIGINT      NOT NULL,
    provider_code           VARCHAR(64) NOT NULL,
    purpose                 VARCHAR(32) NOT NULL CHECK (purpose IN ('initial_password')),
    normalized_login_name   VARCHAR(64) NOT NULL,
    issued_security_version BIGINT      NOT NULL CHECK (issued_security_version > 0),
    issued_credential_version BIGINT    NOT NULL DEFAULT 1,
    CONSTRAINT ck_password_change_issued_credential_version
      CHECK (issued_credential_version > 0),
    status                  VARCHAR(12) NOT NULL DEFAULT 'available',
    expires_at              TIMESTAMPTZ NOT NULL,
    consumed_at             TIMESTAMPTZ,
    processing_lease_id     UUID,
    processing_lease_expires_at TIMESTAMPTZ,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT fk_password_change_identity
      FOREIGN KEY (identity_id,account_id)
      REFERENCES auth_identity(id,account_id) ON DELETE RESTRICT,
    CONSTRAINT ck_password_change_consumed CHECK (
      (status='consumed' AND consumed_at IS NOT NULL)
      OR (status<>'consumed' AND consumed_at IS NULL)
    ),
    CONSTRAINT password_change_token_status_check CHECK (
      status IN ('available','processing','consumed','revoked','expired')
    ),
    CONSTRAINT ck_password_change_processing_lease CHECK (
      (
        status='processing'
        AND processing_lease_id IS NOT NULL
        AND processing_lease_expires_at IS NOT NULL
        AND consumed_at IS NULL
      )
      OR (
        status<>'processing'
        AND processing_lease_id IS NULL
        AND processing_lease_expires_at IS NULL
      )
    )
);
CREATE INDEX idx_password_change_account_available
    ON password_change_token(account_id,expires_at) WHERE status='available';
CREATE INDEX idx_password_change_processing_lease
    ON password_change_token(processing_lease_expires_at) WHERE status='processing';

CREATE TABLE external_role_mapping (
    id             BIGSERIAL PRIMARY KEY,
    provider_id    BIGINT       NOT NULL REFERENCES auth_provider(id) ON DELETE CASCADE,
    external_group VARCHAR(256) NOT NULL,
    role           VARCHAR(16)  NOT NULL
                   CHECK (role IN ('admin','approver','operator','viewer')),
    dept           VARCHAR(128),
    CONSTRAINT ck_external_role_mapping_dept CHECK (
      dept IS NULL OR length(btrim(dept)) BETWEEN 1 AND 128
    ),
    UNIQUE (provider_id, external_group)
);

CREATE FUNCTION bump_account_security_version()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.dept IS DISTINCT FROM OLD.dept
     OR NEW.role IS DISTINCT FROM OLD.role
     OR NEW.role_override IS DISTINCT FROM OLD.role_override
     OR NEW.status IS DISTINCT FROM OLD.status THEN
    IF NEW.security_version = OLD.security_version THEN
      NEW.security_version := OLD.security_version + 1;
    END IF;
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER trg_user_account_security_version
BEFORE UPDATE ON user_account
FOR EACH ROW EXECUTE FUNCTION bump_account_security_version();

CREATE FUNCTION sync_account_security_versions()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.security_version IS DISTINCT FROM OLD.security_version
     AND NEW.auth_version IS DISTINCT FROM OLD.auth_version
     AND NEW.security_version IS DISTINCT FROM NEW.auth_version THEN
    RAISE EXCEPTION 'account security versions diverged';
  ELSIF NEW.security_version IS DISTINCT FROM OLD.security_version THEN
    NEW.auth_version := NEW.security_version;
  ELSIF NEW.auth_version IS DISTINCT FROM OLD.auth_version THEN
    NEW.security_version := NEW.auth_version;
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER zz_trg_account_security_version_sync
BEFORE UPDATE ON user_account
FOR EACH ROW EXECUTE FUNCTION sync_account_security_versions();

CREATE FUNCTION bump_identity_security_version()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.account_id IS DISTINCT FROM OLD.account_id
     OR NEW.provider_id IS DISTINCT FROM OLD.provider_id
     OR NEW.login_name IS DISTINCT FROM OLD.login_name
     OR NEW.external_subject IS DISTINCT FROM OLD.external_subject
     OR NEW.status IS DISTINCT FROM OLD.status
     OR NEW.source_groups IS DISTINCT FROM OLD.source_groups THEN
    UPDATE user_account
    SET security_version=security_version+1,updated_at=now()
    WHERE id IN (OLD.account_id,NEW.account_id);
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER trg_auth_identity_security_version
AFTER UPDATE ON auth_identity
FOR EACH ROW EXECUTE FUNCTION bump_identity_security_version();

CREATE FUNCTION bump_provider_security_version()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.enabled IS DISTINCT FROM OLD.enabled
     OR NEW.active_version IS DISTINCT FROM OLD.active_version
     OR NEW.active_config IS DISTINCT FROM OLD.active_config THEN
    UPDATE user_account ua
    SET security_version=ua.security_version+1,updated_at=now()
    FROM auth_identity ai
    WHERE ai.account_id=ua.id AND ai.provider_id=NEW.id;
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER trg_auth_provider_security_version
AFTER UPDATE ON auth_provider
FOR EACH ROW EXECUTE FUNCTION bump_provider_security_version();

-- 每个 Provider 一行，由数据库事务编号去重；运行角色无直接读写权限。
CREATE TABLE role_mapping_invalidation (
    provider_id BIGINT PRIMARY KEY REFERENCES auth_provider(id) ON DELETE CASCADE,
    transaction_id xid8 NOT NULL
);
REVOKE ALL ON role_mapping_invalidation FROM PUBLIC;

CREATE FUNCTION bump_role_mapping_security_version()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public AS $$
DECLARE
  affected_provider BIGINT;
  claimed_provider BIGINT;
  affected_providers BIGINT[];
  claimed_providers BIGINT[] := ARRAY[]::BIGINT[];
BEGIN
  IF TG_OP='UPDATE' THEN
    IF (OLD.provider_id,OLD.external_group,OLD.role,OLD.dept)
       IS NOT DISTINCT FROM (NEW.provider_id,NEW.external_group,NEW.role,NEW.dept) THEN
      RETURN NEW;
    END IF;
    affected_providers := ARRAY[OLD.provider_id,NEW.provider_id];
  ELSIF TG_OP='DELETE' THEN
    -- Provider 删除引发的级联没有剩余身份；不得重建已级联删除的去重事实。
    IF NOT EXISTS (SELECT 1 FROM public.auth_provider WHERE id=OLD.provider_id) THEN
      RETURN OLD;
    END IF;
    affected_providers := ARRAY[OLD.provider_id];
  ELSE
    affected_providers := ARRAY[NEW.provider_id];
  END IF;
  FOR affected_provider IN
    SELECT DISTINCT item FROM unnest(affected_providers) AS item ORDER BY item
  LOOP
    claimed_provider := NULL;
    INSERT INTO public.role_mapping_invalidation(provider_id,transaction_id)
    VALUES(affected_provider,pg_current_xact_id())
    ON CONFLICT(provider_id) DO UPDATE SET transaction_id=EXCLUDED.transaction_id
      WHERE role_mapping_invalidation.transaction_id<>EXCLUDED.transaction_id
    RETURNING provider_id INTO claimed_provider;
    IF claimed_provider IS NOT NULL THEN
      claimed_providers := array_append(claimed_providers,claimed_provider);
    END IF;
  END LOOP;
  -- 移动映射时同一账号可同时属于新旧 Provider，合并集合后只更新一次。
  UPDATE public.user_account ua
  SET security_version=ua.security_version+1,updated_at=now()
  WHERE EXISTS (
    SELECT 1 FROM public.auth_identity ai
    WHERE ai.account_id=ua.id AND ai.provider_id=ANY(claimed_providers)
  );
  RETURN COALESCE(NEW,OLD);
END
$$;
REVOKE ALL ON FUNCTION bump_role_mapping_security_version() FROM PUBLIC;
CREATE TRIGGER trg_external_role_mapping_security_version
AFTER INSERT OR UPDATE OR DELETE ON external_role_mapping
FOR EACH ROW EXECUTE FUNCTION bump_role_mapping_security_version();

-- ─────────────── 接入应用 ───────────────
CREATE TABLE app (
    id                   BIGSERIAL PRIMARY KEY,
    name                 VARCHAR(64)  NOT NULL UNIQUE,
    dept                 VARCHAR(128) NOT NULL,
    api_key_hash         CHAR(64)     NOT NULL,           -- 当前Key摘要
    api_key_prefix       CHAR(8)      NOT NULL,
    api_key_hash_version SMALLINT,                        -- api_pepper 的 pepper 版本
    api_key_hash_algorithm VARCHAR(32),                   -- NULL=未分类，不得静默当 SHA-256
    api_key_hash_migrated_at TIMESTAMPTZ,
    api_key_prev_hash    CHAR(64),                        -- 轮换宽限期旧Key
    api_key_prev_prefix  CHAR(8),
    api_key_prev_hash_version SMALLINT,
    api_key_prev_hash_algorithm VARCHAR(32),
    api_key_prev_hash_migrated_at TIMESTAMPTZ,
    api_key_prev_expires TIMESTAMPTZ,                     -- 旧Key失效时间
    allowed_categories   VARCHAR(32)  NOT NULL DEFAULT 'notice',
    default_sign         VARCHAR(32),
    daily_quota          INTEGER      NOT NULL DEFAULT 0, -- 0=不限；生产须豁免
    rate_limit_per_min   INTEGER      NOT NULL DEFAULT 60,
    recipient_limit_per_min INTEGER NOT NULL DEFAULT 10000,
    segment_limit_per_min INTEGER NOT NULL DEFAULT 10000,
    max_in_flight_chunks INTEGER NOT NULL DEFAULT 200,
    allow_market_api_bulk BOOLEAN NOT NULL DEFAULT false,
    blacklist_check      BOOLEAN      NOT NULL DEFAULT TRUE, -- notice 类是否查黑名单
    freq_override        JSONB,                           -- 号码级频控应用覆盖,如 {"verify_per_minute":2,"verify_per_day":20,"market_per_day":2}
    allowed_ips          TEXT[]       NOT NULL DEFAULT '{}', -- 入站来源CIDR白名单;空仅开发或豁免
    ip_allowlist_exempt_until TIMESTAMPTZ,
    unlimited_quota_exempt_until TIMESTAMPTZ,
    admission_exempt_note VARCHAR(200),
    usage_subject_kind   VARCHAR(16)  NOT NULL DEFAULT 'api_app',
    callback_url         VARCHAR(256),                    -- 结果回调(内网CIDR白名单校验)
    callback_secret_enc  BYTEA,                           -- 回调签名密钥(加密存储)
    callback_report_enabled BOOLEAN   NOT NULL DEFAULT FALSE, -- 明细级回调开关
    status               SMALLINT     NOT NULL DEFAULT 1,
    created_by           VARCHAR(64)  NOT NULL,
    created_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT ck_app_api_key_hash_version
      CHECK (api_key_hash_version IS NULL
             OR api_key_hash_version BETWEEN 1 AND 32767),
    CONSTRAINT ck_app_api_key_prev_hash_version
      CHECK (api_key_prev_hash_version IS NULL
             OR api_key_prev_hash_version BETWEEN 1 AND 32767),
    CONSTRAINT ck_app_api_key_hash_algorithm
      CHECK (api_key_hash_algorithm IS NULL
             OR api_key_hash_algorithm IN ('legacy_sha256','api_pepper')),
    CONSTRAINT ck_app_api_key_prev_hash_algorithm
      CHECK (api_key_prev_hash_algorithm IS NULL
             OR api_key_prev_hash_algorithm IN ('legacy_sha256','api_pepper')),
    CONSTRAINT ck_app_api_key_algorithm_version
      CHECK (
        (api_key_hash_algorithm IS NULL AND api_key_hash_version IS NULL)
        OR (api_key_hash_algorithm='api_pepper'
            AND api_key_hash_version IS NOT NULL)
        OR (api_key_hash_algorithm='legacy_sha256'
            AND api_key_hash_version IS NULL)
      ),
    CONSTRAINT ck_app_api_key_prev_algorithm_version
      CHECK (
        (api_key_prev_hash_algorithm IS NULL
         AND api_key_prev_hash_version IS NULL)
        OR (api_key_prev_hash_algorithm='api_pepper'
            AND api_key_prev_hash_version IS NOT NULL)
        OR (api_key_prev_hash_algorithm='legacy_sha256'
            AND api_key_prev_hash_version IS NULL)
      ),
    CONSTRAINT ck_app_recipient_limit_per_min
      CHECK (recipient_limit_per_min BETWEEN 1 AND 100000000),
    CONSTRAINT ck_app_segment_limit_per_min
      CHECK (segment_limit_per_min BETWEEN 1 AND 100000000),
    CONSTRAINT ck_app_max_in_flight_chunks
      CHECK (max_in_flight_chunks BETWEEN 1 AND 100000),
    CONSTRAINT ck_app_usage_subject_kind
      CHECK (usage_subject_kind IN ('api_app','system_effect')),
    CONSTRAINT ck_app_system_effect_quota
      CHECK (usage_subject_kind <> 'system_effect' OR daily_quota > 0)
);
CREATE INDEX idx_app_key_prefix      ON app(api_key_prefix);
CREATE INDEX idx_app_prev_key_prefix ON app(api_key_prev_prefix)
    WHERE api_key_prev_prefix IS NOT NULL;
CREATE INDEX idx_app_usage_subject_kind ON app(usage_subject_kind)
    WHERE usage_subject_kind = 'system_effect';

-- 内部 uncertain 重发计费主体：合法正数 ID、有限配额、不可 API Key 外呼。
-- 固定高位 ID，避免占用 BIGSERIAL 的 1 与迁移探针/存量业务行冲突。
INSERT INTO app (
    id, name, dept, api_key_hash, api_key_prefix, allowed_categories,
    daily_quota, rate_limit_per_min, max_in_flight_chunks,
    blacklist_check, allowed_ips, usage_subject_kind, created_by
) VALUES (
    1000000001,
    'system-uncertain-resend',
    'system',
    '0000000000000000000000000000000000000000000000000000000000000000',
    'sysresnd',
    'verify,notice,market',
    10000,
    60,
    200,
    TRUE,
    '{}',
    'system_effect',
    'system'
);

CREATE TABLE dept_quota (
    dept        VARCHAR(128) PRIMARY KEY,
    daily_quota INTEGER NOT NULL DEFAULT 0
);

-- ─────────────── 批次 / 分片 / 消息 ───────────────
CREATE TABLE sms_batch (
    id                BIGSERIAL PRIMARY KEY,
    batch_no          CHAR(32)     NOT NULL UNIQUE,
    category          VARCHAR(8)   NOT NULL DEFAULT 'notice'
                      CHECK (category IN ('verify','notice','market')),
    channel           VARCHAR(8)   NOT NULL CHECK (channel IN ('api','web')),
    app_id            BIGINT       REFERENCES app(id),
    creator           VARCHAR(64),                         -- 仅展示快照，不参与授权
    creator_account_id BIGINT REFERENCES user_account(id) ON DELETE RESTRICT,
    creator_identity_id BIGINT,
    dept              VARCHAR(128) NOT NULL,
    content           VARCHAR(600) NOT NULL DEFAULT '[encrypted]', -- 固定非敏感标记
    display_content_enc BYTEA       NOT NULL,             -- 掩码展示正文：版本头+上下文 AES-GCM
    send_content_enc  BYTEA        NOT NULL,             -- 实际下发内容：版本头+上下文 AES-GCM
    sign_name         VARCHAR(32),
    template_id       BIGINT,
    biz_id            VARCHAR(32),
    resend_of         BIGINT,                             -- 失败重发溯源批次id
    is_test           BOOLEAN      NOT NULL DEFAULT FALSE, -- 测试发送(≤5号码,豁免营销时间窗)
    consent_confirmed BOOLEAN      NOT NULL DEFAULT FALSE, -- market Web渠道"已获用户同意"勾选留痕
    segments          SMALLINT     NOT NULL DEFAULT 1,     -- 单条消息计费条数(含签名与退订语)
    quota_cost        INTEGER      NOT NULL DEFAULT 0,     -- 本批次配额消耗 = accepted × segments
    status            VARCHAR(20)  NOT NULL DEFAULT 'queued'
        CHECK (status IN ('pending_approval','rejected','scheduled','queued',
                          'sending','completed','completed_unknown','cancelled',
                          'balance_blocked','expired')),
    deferred_reason   VARCHAR(64),                        -- 如 market_window
    total             INTEGER      NOT NULL DEFAULT 0,
    removed_duplicate INTEGER      NOT NULL DEFAULT 0,
    removed_blacklist INTEGER      NOT NULL DEFAULT 0,
    removed_freq      INTEGER      NOT NULL DEFAULT 0,     -- 号码级频控剔除数
    delivered         INTEGER      NOT NULL DEFAULT 0,
    failed            INTEGER      NOT NULL DEFAULT 0,
    unknown_cnt       INTEGER      NOT NULL DEFAULT 0,
    active_message_count INTEGER,                         -- NULL 表示待在批次锁内按事实初始化
    active_message_count_token UUID,          -- 每次计数维护换代；兼容旧 writer 自动失效
    report_timeout_last_attempt_at TIMESTAMPTZ,
    report_timeout_next_attempt_at TIMESTAMPTZ,
    report_timeout_generation BIGINT NOT NULL DEFAULT 0
      CONSTRAINT ck_batch_timeout_generation CHECK (report_timeout_generation>=0),
    report_timeout_failures INTEGER NOT NULL DEFAULT 0
      CONSTRAINT ck_batch_timeout_failures CHECK (report_timeout_failures BETWEEN 0 AND 16),
    scheduled_at      TIMESTAMPTZ,
    selected_vendor   VARCHAR(32)  NOT NULL DEFAULT 'zhihui',
    routing_reason    VARCHAR(64),
    route_policy_version SMALLINT NOT NULL DEFAULT 1,
    remark            VARCHAR(200),
    created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT fk_sms_batch_creator_identity
      FOREIGN KEY (creator_identity_id,creator_account_id)
      REFERENCES auth_identity(id,account_id) ON DELETE RESTRICT,
    CONSTRAINT ck_sms_batch_creator_principal_pair CHECK (
      (creator_account_id IS NULL AND creator_identity_id IS NULL)
      OR (creator_account_id IS NOT NULL AND creator_identity_id IS NOT NULL)
    ),
    CONSTRAINT ck_sms_batch_content_marker CHECK (content='[encrypted]'),
    CONSTRAINT ck_sms_batch_remark_no_phone CHECK (
      remark IS NULL OR remark !~ '(^|[^0-9])1[0-9]{10}([^0-9]|$)'
    ),
    CONSTRAINT ck_sms_batch_selected_vendor CHECK (
      selected_vendor ~ '^[a-z][a-z0-9_]{0,31}$'
    ),
    CONSTRAINT ck_sms_batch_route_policy_version CHECK (route_policy_version >= 1)
);
-- biz_id 只用于追踪；过期后允许复用，唯一性由 idempotency_record 管理。
CREATE INDEX idx_batch_app_biz ON sms_batch(app_id, biz_id)
    WHERE biz_id IS NOT NULL AND app_id IS NOT NULL;
CREATE INDEX idx_batch_created  ON sms_batch(created_at);
CREATE INDEX idx_batch_timeout_fairness
    ON sms_batch(report_timeout_last_attempt_at NULLS FIRST,id);
CREATE INDEX idx_batch_dept     ON sms_batch(dept, created_at);
CREATE INDEX idx_batch_app      ON sms_batch(app_id, created_at);
CREATE INDEX idx_batch_category ON sms_batch(category, created_at);
CREATE INDEX idx_sms_batch_creator_account
    ON sms_batch(creator_account_id, created_at DESC);
CREATE INDEX idx_batch_active   ON sms_batch(status)
    WHERE status IN ('scheduled','queued','sending','balance_blocked');

-- 旧应用版本仍会更新 D/F/U：未同步换代即令活跃计数失效，下一次在批次锁内重算。
CREATE OR REPLACE FUNCTION invalidate_legacy_batch_active_count()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.active_message_count_token IS NOT DISTINCT FROM OLD.active_message_count_token THEN
    NEW.active_message_count := NULL;
    NEW.active_message_count_token := NULL;
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION invalidate_legacy_batch_active_count() FROM PUBLIC;
CREATE TRIGGER trg_batch_invalidate_legacy_active_count
BEFORE UPDATE OF delivered,failed,unknown_cnt ON sms_batch
FOR EACH ROW EXECUTE FUNCTION invalidate_legacy_batch_active_count();

-- 失败重发一代一事实：历史重复子批次保留，但新请求只能原子认领一次。
CREATE TABLE sms_resend_action (
    source_batch_id BIGINT PRIMARY KEY REFERENCES sms_batch(id) ON DELETE RESTRICT,
    child_batch_id  BIGINT NOT NULL UNIQUE REFERENCES sms_batch(id) ON DELETE RESTRICT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    coverage_needs_review BOOLEAN NOT NULL DEFAULT false,
    CONSTRAINT ck_sms_resend_action_distinct CHECK (source_batch_id <> child_batch_id)
);

-- 幂等 DB 兜底：仅在同键 expires_at<=now() 且关联批次不再具有外部副作用时删除，
-- 再以同事务创建 batch+record；唯一冲突时回查仍受保护的原批次。
-- request_hash 是版本化 HMAC 指纹，生命周期至少覆盖批次活跃期和
-- scheduled_at + 安全窗口，避免明文摘要离线枚举与延迟任务重复发送。
-- scope_kind/scope_id：app=<app_id>；account=<account_id>:<identity_id>；
-- web-legacy/global 仅为迁移前 app_id IS NULL 旧记录的短期兼容作用域。
-- ck_idem_app_scope：仅 app 作用域要求 scope_id 绑定 app_id，不误伤其它 kind。
CREATE TABLE idempotency_record (
    id         BIGSERIAL PRIMARY KEY,
    app_id     BIGINT       REFERENCES app(id),
    scope_kind VARCHAR(16)  NOT NULL,
    scope_id   VARCHAR(64)  NOT NULL,
    biz_id     VARCHAR(32)  NOT NULL,
    request_hash VARCHAR(64),
    request_hash_key_version SMALLINT,
    fingerprint_format_version SMALLINT NOT NULL DEFAULT 1,
    batch_id   BIGINT       NOT NULL UNIQUE REFERENCES sms_batch(id),
    expires_at TIMESTAMPTZ  NOT NULL,
    created_at TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uk_idem_app_biz UNIQUE (scope_kind, scope_id, biz_id),
    CONSTRAINT ck_idem_app_scope CHECK (
      scope_kind <> 'app'
      OR (app_id IS NOT NULL AND scope_id = app_id::text)
    ),
    CONSTRAINT ck_idem_request_fingerprint CHECK (
      (request_hash IS NULL AND request_hash_key_version IS NULL)
      OR (
        request_hash ~ '^[0-9a-f]{64}$'
        AND request_hash_key_version BETWEEN 1 AND 32767
      )
    ),
    CONSTRAINT ck_idem_fingerprint_format CHECK (fingerprint_format_version IN (1, 2))
);
CREATE INDEX idx_idem_expire ON idempotency_record(expires_at);

CREATE TABLE idempotency_claim (
    id           BIGSERIAL PRIMARY KEY,
    scope_kind   VARCHAR(16)  NOT NULL,
    scope_id     VARCHAR(64)  NOT NULL,
    biz_id       VARCHAR(32)  NOT NULL,
    token        CHAR(32)     NOT NULL,
    fingerprint  VARCHAR(64)  NOT NULL DEFAULT '',
    fingerprint_format_version SMALLINT NOT NULL DEFAULT 1,
    generation   INTEGER      NOT NULL CHECK (generation >= 1),
    expires_at   TIMESTAMPTZ  NOT NULL,
    state        VARCHAR(16)  NOT NULL DEFAULT 'active',
    batch_id     BIGINT       REFERENCES sms_batch(id),
    completed_at TIMESTAMPTZ,
    result_expires_at TIMESTAMPTZ, -- 完成结果的可信到期时间，历史孤儿不猜测回填
    released_at  TIMESTAMPTZ,
    release_reason VARCHAR(32),
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uk_idempotency_claim_scope UNIQUE (scope_kind, scope_id, biz_id),
    CONSTRAINT ck_idempotency_claim_fingerprint_format
      CHECK (fingerprint_format_version IN (1, 2)),
    CONSTRAINT ck_idempotency_claim_state
      CHECK (state IN ('active','completed','released','expired')),
    CONSTRAINT ck_idempotency_claim_state_shape CHECK (
      (
        state='active'
        AND batch_id IS NULL
        AND completed_at IS NULL
        AND released_at IS NULL
        AND release_reason IS NULL
      )
      OR (
        state='completed'
        AND batch_id IS NOT NULL
        AND completed_at IS NOT NULL
        AND released_at IS NULL
      )
      OR (
        state='released'
        AND batch_id IS NULL
        AND released_at IS NOT NULL
        AND release_reason IS NOT NULL
      )
      OR (
        state='expired'
        AND batch_id IS NULL
      )
    )
);
CREATE INDEX idx_idempotency_claim_expire ON idempotency_claim(expires_at);
CREATE INDEX idx_idempotency_claim_active
    ON idempotency_claim (expires_at) WHERE state='active';

CREATE TABLE sms_chunk (
    id             BIGSERIAL PRIMARY KEY,
    batch_id       BIGINT      NOT NULL REFERENCES sms_batch(id),
    chunk_no       INTEGER     NOT NULL,
    custom_id      CHAR(32)    NOT NULL UNIQUE,           -- 批次前缀24+序号8
    vendor_task_id VARCHAR(64),
    phone_count    INTEGER     NOT NULL,
    status         VARCHAR(32) NOT NULL DEFAULT 'pending'
        CHECK (status IN (
          'pending','submitting','submitted','failed','retrying',
          'uncertain','unknown_terminal','split_capacity_blocked',
          'failover_pending'
        )),
    vendor_code    INTEGER,
    vendor_msg     VARCHAR(256),
    retry_count    SMALLINT    NOT NULL DEFAULT 0,
    vendor_attempt_count SMALLINT NOT NULL DEFAULT 0,
    retry_not_before TIMESTAMPTZ,
    submitted_at   TIMESTAMPTZ,
    submitting_since TIMESTAMPTZ,
    uncertain_since TIMESTAMPTZ,
    unknown_terminal_at TIMESTAMPTZ,
    late_evidence_at TIMESTAMPTZ,
    selected_vendor  VARCHAR(32) NOT NULL DEFAULT 'zhihui',
    route_generation INTEGER     NOT NULL DEFAULT 1,
    next_vendor      VARCHAR(32),
    route_policy_version SMALLINT NOT NULL DEFAULT 1,
    failover_from_attempt_id BIGINT,
    UNIQUE (batch_id, chunk_no),
    CONSTRAINT chk_chunk_vendor_attempt_count CHECK (vendor_attempt_count >= 0),
    CONSTRAINT ck_sms_chunk_selected_vendor CHECK (
      selected_vendor ~ '^[a-z][a-z0-9_]{0,31}$'
    ),
    CONSTRAINT ck_sms_chunk_route_generation CHECK (route_generation >= 1),
    CONSTRAINT ck_sms_chunk_next_vendor CHECK (
      next_vendor IS NULL OR next_vendor ~ '^[a-z][a-z0-9_]{0,31}$'
    ),
    CONSTRAINT ck_sms_chunk_route_policy_version CHECK (route_policy_version >= 1),
    CONSTRAINT ck_sms_chunk_vendor_task_pseudonym CHECK (
      vendor_task_id IS NULL OR vendor_task_id ~ '^[0-9a-f]{64}$'
    ),
    parent_chunk_id BIGINT REFERENCES sms_chunk(id) ON DELETE RESTRICT,
    split_generation INTEGER,
    child_ordinal SMALLINT,
    CONSTRAINT ck_sms_chunk_split_identity CHECK (
      (
        parent_chunk_id IS NULL
        AND split_generation IS NULL
        AND child_ordinal IS NULL
      ) OR (
        parent_chunk_id IS NOT NULL
        AND split_generation >= 1
        AND child_ordinal IN (1, 2)
      )
    )
);
CREATE INDEX idx_chunk_taskid    ON sms_chunk(vendor_task_id);
CREATE INDEX idx_chunk_retry_due ON sms_chunk(retry_not_before) WHERE status = 'retrying';
CREATE INDEX idx_chunk_failover_due ON sms_chunk(retry_not_before) WHERE status = 'failover_pending';
CREATE INDEX idx_chunk_unknown_terminal
    ON sms_chunk(unknown_terminal_at) WHERE status = 'unknown_terminal';
CREATE UNIQUE INDEX uk_sms_chunk_split_child
    ON sms_chunk(parent_chunk_id, split_generation, child_ordinal)
    WHERE parent_chunk_id IS NOT NULL;
CREATE INDEX idx_chunk_split_capacity_blocked
    ON sms_chunk(id) WHERE status = 'split_capacity_blocked';
CREATE OR REPLACE FUNCTION send_chunk_occupying_states()
RETURNS TEXT[] LANGUAGE sql IMMUTABLE AS $$
  SELECT ARRAY[
    'pending','submitting','retrying','submitted',
    'uncertain','split_capacity_blocked','failover_pending'
  ]::text[];
$$;

-- uncertain 保守终态后的双人处置；禁止把旧分片改回 pending。
CREATE TABLE sms_uncertain_resolution (
    id                   BIGSERIAL PRIMARY KEY,
    chunk_id             BIGINT      NOT NULL UNIQUE REFERENCES sms_chunk(id),
    batch_id             BIGINT      NOT NULL REFERENCES sms_batch(id),
    action               VARCHAR(24) NOT NULL
                         CHECK (action IN (
                           'confirm_accepted','confirm_not_accepted',
                           'keep_unknown','resend_new_batch'
                         )),
    state                VARCHAR(32) NOT NULL DEFAULT 'proposed'
                         CHECK (state IN (
                           'proposed','approved','effect_pending','applying',
                           'effect_applied','closed','approval_rejected',
                           'retryable_effect_error',
                           'manual_intervention_required',
                           'cancelled_before_effect'
                         )),
    proposer_account_id  BIGINT      NOT NULL REFERENCES user_account(id),
    confirmer_account_id BIGINT      REFERENCES user_account(id),
    child_batch_id       BIGINT      REFERENCES sms_batch(id),
    effect_generation    INTEGER     NOT NULL DEFAULT 1,
    CONSTRAINT ck_uncertain_resolution_effect_generation CHECK (effect_generation >= 1),
    effect_error         VARCHAR(128),
    source_app_id        BIGINT      REFERENCES app(id),
    source_channel       VARCHAR(8),
    source_category      VARCHAR(16),
    source_dept          VARCHAR(128),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    confirmed_at         TIMESTAMPTZ,
    approved_at          TIMESTAMPTZ,
    effect_applied_at    TIMESTAMPTZ,
    CONSTRAINT ck_uncertain_resolution_distinct CHECK (
      confirmer_account_id IS NULL
      OR proposer_account_id <> confirmer_account_id
    ),
    CONSTRAINT ck_uncertain_resolution_confirm_pair CHECK (
      (state='proposed' AND confirmer_account_id IS NULL AND confirmed_at IS NULL)
      OR (
        state IN (
          'approved','effect_pending','applying','effect_applied','closed',
          'retryable_effect_error','manual_intervention_required'
        )
        AND confirmer_account_id IS NOT NULL
        AND confirmed_at IS NOT NULL
      )
      OR state IN ('approval_rejected','cancelled_before_effect')
    )
);
CREATE TABLE sms_uncertain_child (
    resolution_id BIGINT PRIMARY KEY
      REFERENCES sms_uncertain_resolution(id) ON DELETE RESTRICT,
    child_batch_id BIGINT NOT NULL UNIQUE
      REFERENCES sms_batch(id) ON DELETE RESTRICT,
    generation INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1),
    recovered BOOLEAN NOT NULL DEFAULT false,
    provenance_verified BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE send_inflight_balance (
    app_id BIGINT PRIMARY KEY REFERENCES app(id) ON DELETE RESTRICT,
    reserved_chunks INTEGER NOT NULL DEFAULT 0 CHECK (reserved_chunks >= 0),
    conservation_blocked_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE send_inflight_reservation (
    id BIGSERIAL PRIMARY KEY,
    app_id BIGINT NOT NULL REFERENCES app(id) ON DELETE RESTRICT,
    batch_id BIGINT UNIQUE REFERENCES sms_batch(id),
    reserved_chunks INTEGER NOT NULL CHECK (reserved_chunks >= 1),
    materialized_chunks INTEGER,
    state VARCHAR(16) NOT NULL DEFAULT 'reserved',
    generation INTEGER NOT NULL DEFAULT 1,
    CONSTRAINT send_inflight_reservation_state_check
      CHECK (state IN ('reserved','batch_bound','materialized','released')),
    CONSTRAINT ck_send_inflight_reservation_generation CHECK (generation >= 1),
    CONSTRAINT ck_send_inflight_materialized_chunks
      CHECK (materialized_chunks IS NULL OR materialized_chunks >= 0),
    expires_at TIMESTAMPTZ,
    release_reason VARCHAR(32),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    bound_at TIMESTAMPTZ,
    materialized_at TIMESTAMPTZ,
    released_at TIMESTAMPTZ,
    CONSTRAINT ck_inflight_released_pair CHECK (
      (state = 'released') = (released_at IS NOT NULL AND release_reason IS NOT NULL)
    )
);
ALTER TABLE send_inflight_reservation
  ADD CONSTRAINT ck_send_inflight_acceptance_failed_unbound
  CHECK (
    release_reason IS DISTINCT FROM 'acceptance-failed'
    OR batch_id IS NULL
  ) NOT VALID;
CREATE OR REPLACE FUNCTION reject_bound_acceptance_failed()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,public AS $$
BEGIN
  IF NEW.release_reason IS NOT DISTINCT FROM 'acceptance-failed'
     AND (
       NEW.batch_id IS NOT NULL
       OR OLD.batch_id IS NOT NULL
       OR OLD.state IN ('batch_bound', 'materialized')
     ) THEN
    RAISE EXCEPTION
      'acceptance-failed cannot release a bound reservation'
      USING ERRCODE = '23514';
  END IF;
  RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION reject_bound_acceptance_failed() FROM PUBLIC;
CREATE TRIGGER trg_send_inflight_reject_bound_acceptance_failed
BEFORE UPDATE ON send_inflight_reservation
FOR EACH ROW
EXECUTE FUNCTION reject_bound_acceptance_failed();
CREATE INDEX idx_send_inflight_reservation_active
    ON send_inflight_reservation(app_id, state, expires_at)
    WHERE state <> 'released';
CREATE INDEX idx_send_inflight_misreleased_acceptance
    ON send_inflight_reservation (app_id)
    WHERE state='released'
      AND release_reason='acceptance-failed'
      AND batch_id IS NOT NULL;
CREATE OR REPLACE FUNCTION send_inflight_active_states()
RETURNS TEXT[] LANGUAGE sql IMMUTABLE AS $$
  SELECT ARRAY['reserved', 'batch_bound', 'materialized']::text[];
$$;
CREATE OR REPLACE FUNCTION check_send_inflight_balance_conservation()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,public AS $$
DECLARE
  target_app BIGINT;
  expected INTEGER;
  stored INTEGER;
BEGIN
  IF TG_TABLE_NAME = 'send_inflight_balance'
     AND TG_OP = 'UPDATE'
     AND NEW.reserved_chunks IS NOT DISTINCT FROM OLD.reserved_chunks THEN
    RETURN NULL;
  END IF;
  target_app := COALESCE(NEW.app_id, OLD.app_id);
  SELECT COALESCE(SUM(reserved_chunks), 0)::integer
    INTO expected
    FROM send_inflight_reservation
   WHERE app_id = target_app
     AND state = ANY (send_inflight_active_states());
  SELECT reserved_chunks
    INTO stored
    FROM send_inflight_balance
   WHERE app_id = target_app;
  IF stored IS NULL THEN
    IF expected <> 0 THEN
      RAISE EXCEPTION 'send_inflight balance missing'
        USING ERRCODE = '23514';
    END IF;
    RETURN NULL;
  END IF;
  IF stored <> expected THEN
    RAISE EXCEPTION 'send_inflight balance drift'
      USING ERRCODE = '23514';
  END IF;
  RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION check_send_inflight_balance_conservation() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER trg_send_inflight_reservation_conservation
AFTER INSERT OR UPDATE OR DELETE ON send_inflight_reservation
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW
EXECUTE FUNCTION check_send_inflight_balance_conservation();
CREATE CONSTRAINT TRIGGER trg_send_inflight_balance_conservation
AFTER INSERT OR UPDATE OR DELETE ON send_inflight_balance
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW
EXECUTE FUNCTION check_send_inflight_balance_conservation();
CREATE OR REPLACE FUNCTION check_send_inflight_chunk_occupancy()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,public AS $$
DECLARE
  target_batch BIGINT;
  reserved INTEGER;
  occupying INTEGER;
BEGIN
  IF TG_TABLE_NAME = 'sms_chunk' THEN
    IF TG_OP = 'UPDATE'
       AND NEW.status IS NOT DISTINCT FROM OLD.status
       AND NEW.batch_id IS NOT DISTINCT FROM OLD.batch_id THEN
      RETURN NULL;
    END IF;
    target_batch := COALESCE(NEW.batch_id, OLD.batch_id);
  ELSE
    IF TG_OP = 'DELETE' THEN
      RETURN NULL;
    END IF;
    IF TG_OP = 'UPDATE'
       AND NEW.reserved_chunks IS NOT DISTINCT FROM OLD.reserved_chunks
       AND NEW.state IS NOT DISTINCT FROM OLD.state
       AND NEW.batch_id IS NOT DISTINCT FROM OLD.batch_id THEN
      RETURN NULL;
    END IF;
    IF NOT (NEW.state = ANY (send_inflight_active_states())) THEN
      RETURN NULL;
    END IF;
    target_batch := NEW.batch_id;
  END IF;
  IF target_batch IS NULL THEN
    RETURN NULL;
  END IF;
  SELECT reserved_chunks
    INTO reserved
    FROM send_inflight_reservation
   WHERE batch_id = target_batch
     AND state = ANY (send_inflight_active_states());
  IF reserved IS NULL THEN
    RETURN NULL;
  END IF;
  SELECT COUNT(*)::integer
    INTO occupying
    FROM sms_chunk
   WHERE batch_id = target_batch
     AND status = ANY (send_chunk_occupying_states());
  IF occupying > reserved THEN
    RAISE EXCEPTION 'send_inflight occupancy exceeds reservation'
      USING ERRCODE = '23514';
  END IF;
  RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION check_send_inflight_chunk_occupancy() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER trg_sms_chunk_inflight_occupancy
AFTER INSERT OR UPDATE OR DELETE ON sms_chunk
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW
EXECUTE FUNCTION check_send_inflight_chunk_occupancy();
CREATE CONSTRAINT TRIGGER trg_send_inflight_reservation_occupancy
AFTER INSERT OR UPDATE OR DELETE ON send_inflight_reservation
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW
EXECUTE FUNCTION check_send_inflight_chunk_occupancy();
CREATE OR REPLACE FUNCTION check_sms_chunk_split_children_complete()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,public AS $$
DECLARE
  target_parent BIGINT;
  target_generation INTEGER;
  child_count INTEGER;
BEGIN
  target_parent := COALESCE(NEW.parent_chunk_id, OLD.parent_chunk_id);
  target_generation := COALESCE(NEW.split_generation, OLD.split_generation);
  IF target_parent IS NULL OR target_generation IS NULL THEN
    RETURN NULL;
  END IF;
  SELECT COUNT(*)::integer
    INTO child_count
    FROM sms_chunk
   WHERE parent_chunk_id = target_parent
     AND split_generation = target_generation;
  IF child_count <> 0 AND child_count <> 2 THEN
    RAISE EXCEPTION 'sms_chunk split children incomplete'
      USING ERRCODE = '23514';
  END IF;
  RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION check_sms_chunk_split_children_complete() FROM PUBLIC;
CREATE CONSTRAINT TRIGGER trg_sms_chunk_split_children_complete
AFTER INSERT OR UPDATE OR DELETE ON sms_chunk
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW
EXECUTE FUNCTION check_sms_chunk_split_children_complete();
CREATE TABLE send_inflight_reconcile_fact (
    id BIGSERIAL PRIMARY KEY,
    app_id BIGINT NOT NULL REFERENCES app(id) ON DELETE RESTRICT,
    stored_balance INTEGER,
    computed_active_sum INTEGER NOT NULL,
    delta INTEGER NOT NULL,
    active_reservation_count INTEGER NOT NULL,
    result VARCHAR(16) NOT NULL,
    CONSTRAINT ck_send_inflight_reconcile_result
      CHECK (result IN ('matched', 'repaired', 'blocked')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE OR REPLACE FUNCTION reconcile_send_inflight_app(p_app_id BIGINT)
RETURNS TEXT LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,public AS $$
DECLARE
  computed INTEGER;
  active_count INTEGER;
  stored INTEGER;
  prior_stored INTEGER;
  blocked_at TIMESTAMPTZ;
  dupes INTEGER;
  inserted_rows INTEGER := 0;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtextextended(p_app_id::text, 868632));
  SELECT reserved_chunks, conservation_blocked_at
    INTO stored, blocked_at
    FROM public.send_inflight_balance
   WHERE app_id = p_app_id
   FOR UPDATE;
  IF NOT FOUND THEN
    SELECT COUNT(*)::integer INTO dupes
      FROM (
        SELECT batch_id
          FROM public.send_inflight_reservation
         WHERE app_id = p_app_id
           AND state = ANY (public.send_inflight_active_states())
           AND batch_id IS NOT NULL
         GROUP BY batch_id
        HAVING COUNT(*) > 1
      ) d;
    SELECT COALESCE(SUM(reserved_chunks), 0)::integer, COUNT(*)::integer
      INTO computed, active_count
      FROM public.send_inflight_reservation
     WHERE app_id = p_app_id
       AND state = ANY (public.send_inflight_active_states());
    IF dupes = 0 AND computed = 0 THEN
      RETURN 'matched';
    END IF;
    INSERT INTO public.send_inflight_balance(app_id, reserved_chunks)
    VALUES (p_app_id, 0)
    ON CONFLICT (app_id) DO NOTHING;
    GET DIAGNOSTICS inserted_rows = ROW_COUNT;
    SELECT reserved_chunks, conservation_blocked_at
      INTO stored, blocked_at
      FROM public.send_inflight_balance
     WHERE app_id = p_app_id
     FOR UPDATE;
  END IF;

  SELECT COUNT(*)::integer INTO dupes
    FROM (
      SELECT batch_id
        FROM public.send_inflight_reservation
       WHERE app_id = p_app_id
         AND state = ANY (public.send_inflight_active_states())
         AND batch_id IS NOT NULL
       GROUP BY batch_id
      HAVING COUNT(*) > 1
    ) d;
  SELECT COALESCE(SUM(reserved_chunks), 0)::integer, COUNT(*)::integer
    INTO computed, active_count
    FROM public.send_inflight_reservation
   WHERE app_id = p_app_id
     AND state = ANY (public.send_inflight_active_states());

  prior_stored := CASE WHEN inserted_rows > 0 THEN NULL ELSE stored END;

  IF dupes > 0 THEN
    IF inserted_rows > 0 THEN
      UPDATE public.send_inflight_balance
         SET reserved_chunks = computed,
             conservation_blocked_at = COALESCE(conservation_blocked_at, now()),
             updated_at = now()
       WHERE app_id = p_app_id;
    ELSE
      UPDATE public.send_inflight_balance
         SET conservation_blocked_at = COALESCE(conservation_blocked_at, now()),
             updated_at = now()
       WHERE app_id = p_app_id;
    END IF;
    INSERT INTO public.send_inflight_reconcile_fact(
      app_id, stored_balance, computed_active_sum, delta,
      active_reservation_count, result
    ) VALUES (
      p_app_id, prior_stored, computed, computed - COALESCE(prior_stored, 0),
      active_count, 'blocked'
    );
    RETURN 'blocked';
  END IF;

  IF prior_stored IS NOT NULL AND prior_stored = computed THEN
    IF blocked_at IS NOT NULL THEN
      UPDATE public.send_inflight_balance
         SET conservation_blocked_at = NULL,
             updated_at = now()
       WHERE app_id = p_app_id;
    END IF;
    RETURN 'matched';
  END IF;

  IF prior_stored IS NULL AND computed = 0 THEN
    RETURN 'matched';
  END IF;

  UPDATE public.send_inflight_balance
     SET reserved_chunks = computed,
         conservation_blocked_at = NULL,
         updated_at = now()
   WHERE app_id = p_app_id;
  INSERT INTO public.send_inflight_reconcile_fact(
    app_id, stored_balance, computed_active_sum, delta,
    active_reservation_count, result
  ) VALUES (
    p_app_id, prior_stored, computed, computed - COALESCE(prior_stored, 0),
    active_count, 'repaired'
  );
  RETURN 'repaired';
END;
$$;
REVOKE ALL ON FUNCTION reconcile_send_inflight_app(BIGINT) FROM PUBLIC;
CREATE TABLE send_admission_state (
    scope VARCHAR(16) PRIMARY KEY,
    state VARCHAR(16) NOT NULL CHECK (state IN ('open','degraded','closed')),
    reason_code VARCHAR(32) NOT NULL,
    state_epoch BIGINT NOT NULL DEFAULT 1 CHECK (state_epoch >= 1),
    hold_until TIMESTAMPTZ,
    valid_until TIMESTAMPTZ NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_send_admission_open_without_hold
      CHECK (state <> 'open' OR hold_until IS NULL),
    CONSTRAINT ck_send_admission_recovery_hold_state
      CHECK (reason_code <> 'recovery_hold' OR (state = 'degraded' AND hold_until IS NOT NULL)),
    CONSTRAINT ck_send_admission_hysteresis_state
      CHECK (reason_code <> 'capacity_hysteresis' OR state IN ('closed','degraded'))
);
CREATE TABLE send_runtime_heartbeat (
    component VARCHAR(32) PRIMARY KEY,
    generation BIGINT NOT NULL DEFAULT 1 CHECK (generation >= 1),
    last_heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_success_at TIMESTAMPTZ,
    lease_until TIMESTAMPTZ NOT NULL
);
CREATE INDEX idx_uncertain_resolution_batch
    ON sms_uncertain_resolution(batch_id, created_at DESC);
CREATE INDEX idx_chunk_submitting ON sms_chunk(submitting_since) WHERE status = 'submitting';
CREATE INDEX idx_chunk_uncertain ON sms_chunk(status) WHERE status = 'uncertain';

-- 每次供应商副作用；同一 chunk 最多一次不可逆提交（submitted/uncertain）。
CREATE TABLE sms_vendor_attempt (
    id                 BIGSERIAL PRIMARY KEY,
    chunk_id           BIGINT      NOT NULL REFERENCES sms_chunk(id),
    vendor_id          VARCHAR(32) NOT NULL
                       CHECK (vendor_id ~ '^[a-z][a-z0-9_]{0,31}$'),
    generation         INTEGER     NOT NULL CHECK (generation >= 1),
    outcome            VARCHAR(24) NOT NULL
                       CONSTRAINT sms_vendor_attempt_outcome_check
                       CHECK (outcome IN (
                         'not_invoked','rejected','submitted','uncertain','failed',
                         'retry_scheduled','delayed','paused','stale',
                         'invoking','cancelled_before_invoke','inconsistent'
                       )),
    adapter_id         VARCHAR(32) NOT NULL DEFAULT 'zhihui'
                       CONSTRAINT ck_sms_vendor_attempt_adapter_id
                       CHECK (adapter_id ~ '^[a-z][a-z0-9_]{0,31}$'),
    routing_reason     VARCHAR(64),
    safe_to_failover   BOOLEAN     NOT NULL DEFAULT FALSE,
    vendor_code        INTEGER,
    invoke_started_at  TIMESTAMPTZ,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uk_sms_vendor_attempt_generation UNIQUE (chunk_id, generation),
    CONSTRAINT uk_sms_vendor_attempt_vendor_generation UNIQUE (chunk_id, vendor_id, generation)
);
CREATE UNIQUE INDEX uk_sms_vendor_attempt_irreversible
    ON sms_vendor_attempt (chunk_id)
    WHERE outcome IN ('submitted','uncertain','invoking');
CREATE INDEX idx_sms_vendor_attempt_chunk
    ON sms_vendor_attempt (chunk_id, created_at DESC);

-- 消息明细（按月分区，保留12个月）
CREATE TABLE sms_message (
    id             BIGSERIAL,
    batch_id       BIGINT      NOT NULL,
    chunk_id       BIGINT,
    phone_enc      BYTEA       NOT NULL,
    phone_hmac     CHAR(64)    NOT NULL,
    phone_mask     VARCHAR(11) NOT NULL,
    key_version    SMALLINT    NOT NULL DEFAULT 1,
    status         VARCHAR(10) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','sent','delivered','failed','unknown','other')),
    report_status  SMALLINT,
    report_desc    VARCHAR(128),
    report_time    TIMESTAMPTZ,
    report_event_key CHAR(64),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (id, created_at)
) PARTITION BY RANGE (created_at);

CREATE INDEX idx_msg_batch  ON sms_message(batch_id);
CREATE INDEX idx_msg_hmac   ON sms_message(phone_hmac, created_at);
CREATE INDEX idx_msg_active ON sms_message(status) WHERE status IN ('pending','sent');
CREATE INDEX idx_msg_sent_timeout
    ON sms_message(batch_id, chunk_id, id, created_at)
    WHERE status = 'sent';
CREATE INDEX idx_chunk_submitted_timeout
    ON sms_chunk(submitted_at)
    WHERE submitted_at IS NOT NULL;

-- 显式补发只认领尚未覆盖的原消息。不含手机号明文。
CREATE TABLE sms_resend_supplement (
    id              UUID PRIMARY KEY,
    source_batch_id BIGINT NOT NULL REFERENCES sms_batch(id) ON DELETE RESTRICT,
    child_batch_id  BIGINT UNIQUE REFERENCES sms_batch(id) ON DELETE RESTRICT,
    state           VARCHAR(16) NOT NULL DEFAULT 'preview'
                    CHECK (state IN ('preview','submitted','rejected')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    submitted_at    TIMESTAMPTZ,
    CONSTRAINT ck_resend_supplement_submit CHECK (
      (state='submitted' AND child_batch_id IS NOT NULL AND submitted_at IS NOT NULL)
      OR (state<>'submitted' AND child_batch_id IS NULL AND submitted_at IS NULL)
    )
);
CREATE INDEX idx_resend_supplement_source
    ON sms_resend_supplement(source_batch_id, state);

CREATE TABLE sms_resend_supplement_member (
    source_batch_id BIGINT NOT NULL,
    source_message_id BIGINT NOT NULL,
    source_message_created_at TIMESTAMPTZ NOT NULL,
    supplement_id UUID REFERENCES sms_resend_supplement(id) ON DELETE RESTRICT,
    child_batch_id BIGINT REFERENCES sms_batch(id) ON DELETE RESTRICT,
    generation INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1),
    claim_state VARCHAR(16) NOT NULL
                CHECK (claim_state IN ('frozen','submitted','released','needs_review')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_batch_id, source_message_id, source_message_created_at),
    FOREIGN KEY (source_message_id, source_message_created_at)
      REFERENCES sms_message(id, created_at) ON DELETE RESTRICT
);
CREATE INDEX idx_resend_member_supplement
    ON sms_resend_supplement_member(supplement_id);
REVOKE ALL ON sms_resend_supplement, sms_resend_supplement_member FROM PUBLIC;

-- 下发前剔除。只保存消息引用和原因，不含手机号。
CREATE TABLE sms_dispatch_exclusion (
    message_id BIGINT NOT NULL,
    message_created_at TIMESTAMPTZ NOT NULL,
    batch_id BIGINT NOT NULL REFERENCES sms_batch(id) ON DELETE RESTRICT,
    reason VARCHAR(32) NOT NULL,
    decision_generation BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (message_id, message_created_at, reason),
    FOREIGN KEY (message_id, message_created_at)
      REFERENCES sms_message(id, created_at) ON DELETE RESTRICT
);
CREATE INDEX idx_dispatch_exclusion_batch ON sms_dispatch_exclusion(batch_id);
REVOKE ALL ON sms_dispatch_exclusion FROM PUBLIC;

-- 上行回复（按月分区，保留12个月）
CREATE TABLE sms_reply (
    id             BIGSERIAL,
    event_key      CHAR(64)    NOT NULL,
    vendor_task_id VARCHAR(64),
    batch_id       BIGINT,
    phone_enc      BYTEA       NOT NULL,
    phone_hmac     CHAR(64)    NOT NULL,
    phone_mask     VARCHAR(11) NOT NULL,
    key_version    SMALLINT    NOT NULL DEFAULT 1,
    ext_code       VARCHAR(8) NOT NULL DEFAULT '',
    content        VARCHAR(500) NOT NULL DEFAULT '[encrypted]',
    reply_time     TIMESTAMPTZ,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (id, created_at),
    CONSTRAINT ck_sms_reply_content_marker CHECK (content='[encrypted]'),
    CONSTRAINT ck_sms_reply_vendor_task_pseudonym CHECK (
      vendor_task_id IS NULL OR vendor_task_id ~ '^[0-9a-f]{64}$'
    ),
    CONSTRAINT ck_sms_reply_ext_code_redacted CHECK (ext_code='')
) PARTITION BY RANGE (created_at);
CREATE INDEX idx_reply_hmac ON sms_reply(phone_hmac, created_at);
CREATE INDEX idx_reply_event ON sms_reply(event_key);

-- ─────────────── 厂商原始报文落地（拉走即消费的兜底） ───────────────
CREATE TABLE raw_vendor_log (
    id             BIGSERIAL PRIMARY KEY,
    source         VARCHAR(8)  NOT NULL CHECK (source IN ('report','reply')),
    vendor_id      VARCHAR(32) NOT NULL DEFAULT 'zhihui',
    payload_enc    BYTEA       NOT NULL, -- 完整原始响应字节的 AES-256-GCM 密文
    payload_sha256 CHAR(64)    NOT NULL, -- 密文落库前对原始字节计算，重放校验完整性
    key_version    SMALLINT    NOT NULL DEFAULT 1,
    http_status    SMALLINT    NOT NULL DEFAULT 200,
    content_encoding VARCHAR(16) NOT NULL DEFAULT 'identity',
    custom_ids     TEXT[]      NOT NULL DEFAULT '{}', -- 只含 customId，不含 phone/content
    item_count     INTEGER     NOT NULL DEFAULT 0,
    processed      BOOLEAN     NOT NULL DEFAULT FALSE,
    processing_started_at TIMESTAMPTZ,
    processing_lease_id UUID,
    processing_lease_epoch BIGINT NOT NULL DEFAULT 0
                   CHECK (processing_lease_epoch >= 0),
    processing_lease_expires_at TIMESTAMPTZ,
    error          VARCHAR(256),
    -- 自动重放消耗的认领次数；达到上限即退出自动重放，仅保留人工入口
    replay_attempts INTEGER    NOT NULL DEFAULT 0 CHECK (replay_attempts>=0),
    -- complete=完整可自动解析；complete_too_large=完整但超自动解析上限，仅人工；
    -- truncated=超过恢复上限的截断捕获；protocol_invalid=畸形 consume-on-read
    -- 头仍保全正文；unknown_legacy=升级前无法证明完整性的历史行，仅人工盘点后提升；
    -- 后三者不得当作正常可重放 raw
    capture_state  VARCHAR(24) NOT NULL DEFAULT 'complete',
    -- unattempted=尚未判定解析；transient_failure=依赖暂态；
    -- protocol_invalid=确定性 HTTP/编码/JSON/包络；processed=业务投影已固化
    parse_state    VARCHAR(24) NOT NULL DEFAULT 'unattempted',
    -- automatic=自动重放可认领；manual=仅人工；never=禁止普通重放。
    -- 默认 manual：无法判定的历史行不得默认进入 automatic
    replay_eligibility VARCHAR(16) NOT NULL DEFAULT 'manual',
    -- NULL=轮询/人工路径不欠系统审计；pending=系统重放已写终态待补审计；
    -- completed=该 lease epoch 的系统审计已落库
    system_replay_audit_state VARCHAR(16)
                   CHECK (system_replay_audit_state IN ('pending','completed')),
    fetched_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_raw_vendor_http_status CHECK (http_status BETWEEN 100 AND 599),
    CONSTRAINT ck_raw_vendor_content_encoding
      CHECK (content_encoding IN ('identity','unsupported')),
    CONSTRAINT ck_raw_vendor_capture_state
      CHECK (capture_state IN ('complete','complete_too_large','truncated','protocol_invalid','unknown_legacy')),
    CONSTRAINT ck_raw_vendor_parse_state
      CHECK (parse_state IN ('unattempted','transient_failure','protocol_invalid','processed')),
    CONSTRAINT ck_raw_vendor_replay_eligibility
      CHECK (replay_eligibility IN ('automatic','manual','never')),
    CONSTRAINT ck_raw_vendor_log_vendor_id
      CHECK (vendor_id ~ '^[a-z][a-z0-9_]{0,31}$'),
    CONSTRAINT ck_raw_vendor_processed_consistency
      CHECK (
        (processed = FALSE AND parse_state <> 'processed')
        OR (
          processed = TRUE
          AND parse_state = 'processed'
          AND replay_eligibility = 'never'
        )
      )
);
CREATE INDEX idx_raw_unprocessed ON raw_vendor_log(processed, fetched_at)
    WHERE processed = FALSE;
CREATE INDEX idx_raw_processing_lease ON raw_vendor_log(processing_started_at, id)
    WHERE processed = FALSE;
CREATE INDEX idx_raw_processing_lease_epoch ON raw_vendor_log(processing_lease_expires_at, id)
    WHERE processed = FALSE AND processing_lease_id IS NOT NULL;
CREATE INDEX idx_raw_auto_replay ON raw_vendor_log(replay_attempts, id)
    WHERE processed = FALSE AND replay_eligibility = 'automatic';
CREATE INDEX idx_raw_system_replay_audit_pending ON raw_vendor_log(id)
    WHERE processed = TRUE AND system_replay_audit_state = 'pending';
CREATE INDEX idx_raw_fetched ON raw_vendor_log(fetched_at);
-- GIN 索引支持 uncertain 分片按无PII customId 元数据比对
CREATE INDEX idx_raw_custom_ids ON raw_vendor_log USING GIN (custom_ids);

CREATE OR REPLACE FUNCTION enforce_raw_vendor_custom_ids()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path=pg_catalog,public AS $$
DECLARE candidate TEXT;
BEGIN
  FOREACH candidate IN ARRAY NEW.custom_ids LOOP
    IF candidate IS NULL
       OR candidate !~ '^[A-Za-z0-9]{32}$'
       OR NOT EXISTS (
         SELECT 1 FROM public.sms_chunk c
         WHERE c.custom_id = CAST(candidate AS char(32))
       ) THEN
      RAISE EXCEPTION 'raw vendor customId is not a known platform identifier'
        USING ERRCODE='23514';
    END IF;
  END LOOP;
  RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION enforce_raw_vendor_custom_ids() FROM PUBLIC;
CREATE TRIGGER trg_raw_vendor_custom_ids
BEFORE INSERT OR UPDATE OF custom_ids ON raw_vendor_log
FOR EACH ROW EXECUTE FUNCTION enforce_raw_vendor_custom_ids();

-- ─────────────── 厂商事件事实与单调投影（v1.6.29） ───────────────
-- 两张 event 表只追加；raw_id=NULL 仅用于升级时从历史投影回填的兼容事实。
CREATE TABLE report_event (
    event_key       CHAR(64) PRIMARY KEY
                    CHECK (event_key ~ '^[0-9a-f]{64}$'),
    raw_id          BIGINT, -- raw 90天清理后允许成为仅审计用历史引用
    vendor_task_id  VARCHAR(64) NOT NULL,
    custom_id       VARCHAR(64) NOT NULL,
    phone_enc       BYTEA       NOT NULL,
    phone_hmac      CHAR(64)    NOT NULL
                    CHECK (phone_hmac ~ '^[0-9a-f]{64}$'),
    phone_mask      VARCHAR(11) NOT NULL,
    key_version     SMALLINT    NOT NULL CHECK (key_version>0),
    report_status   SMALLINT    NOT NULL,
    message_status  VARCHAR(10) NOT NULL
                    CHECK (message_status IN ('delivered','failed','unknown','other')),
    report_desc     VARCHAR(128) NOT NULL DEFAULT '',
    report_time     TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_report_event_vendor_task_pseudonym
      CHECK (vendor_task_id ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_report_event_custom_pseudonym
      CHECK (custom_id ~ '^[0-9a-f]{64}$')
);
CREATE INDEX idx_report_event_raw ON report_event(raw_id);
CREATE INDEX idx_report_event_custom ON report_event(custom_id,report_time);

CREATE TABLE report_event_projection (
    event_key          CHAR(64) PRIMARY KEY
                       REFERENCES report_event(event_key) ON DELETE RESTRICT,
    batch_id           BIGINT NOT NULL,
    message_id         BIGINT NOT NULL,
    message_created_at TIMESTAMPTZ NOT NULL,
    projection_changed BOOLEAN NOT NULL,
    projected_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY(message_id,message_created_at)
      REFERENCES sms_message(id,created_at) ON DELETE RESTRICT
);
CREATE INDEX idx_report_projection_message
    ON report_event_projection(message_id,message_created_at,projected_at);

CREATE TABLE reply_event (
    event_key       CHAR(64) PRIMARY KEY
                    CHECK (event_key ~ '^[0-9a-f]{64}$'),
    event_key_version SMALLINT NOT NULL,
    raw_id          BIGINT, -- raw 90天清理后允许成为仅审计用历史引用
    vendor_task_id  VARCHAR(64) NOT NULL,
    custom_id       VARCHAR(64),
    phone_enc       BYTEA       NOT NULL,
    phone_hmac      CHAR(64)    NOT NULL
                    CHECK (phone_hmac ~ '^[0-9a-f]{64}$'),
    phone_mask      VARCHAR(11) NOT NULL,
    key_version     SMALLINT    NOT NULL CHECK (key_version>0),
    ext_code        VARCHAR(8) NOT NULL DEFAULT '',
    content         VARCHAR(500) NOT NULL DEFAULT '[encrypted]',
    content_enc     BYTEA NOT NULL,
    is_optout       BOOLEAN NOT NULL DEFAULT FALSE,
    reply_time      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_reply_event_content_marker CHECK (content='[encrypted]'),
    CONSTRAINT ck_reply_event_key_version CHECK (event_key_version>0),
    CONSTRAINT ck_reply_event_vendor_task_pseudonym
      CHECK (vendor_task_id ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_reply_event_custom_pseudonym
      CHECK (custom_id IS NULL OR custom_id ~ '^[0-9a-f]{64}$'),
    CONSTRAINT ck_reply_event_ext_code_redacted CHECK (ext_code='')
);
CREATE INDEX idx_reply_event_raw ON reply_event(raw_id);
CREATE INDEX idx_reply_event_time ON reply_event(reply_time);

ALTER TABLE sms_message ADD CONSTRAINT fk_message_report_event
  FOREIGN KEY(report_event_key) REFERENCES report_event(event_key) ON DELETE RESTRICT;
ALTER TABLE sms_reply ADD CONSTRAINT fk_reply_event
  FOREIGN KEY(event_key) REFERENCES reply_event(event_key) ON DELETE RESTRICT;

-- ─────────────── 无主报告（并行迁移期，v1.4） ───────────────
-- customId 匹配不到平台分片的报告：不丢弃，供未迁移直连系统人工对账
CREATE TABLE unmatched_report (
    id            BIGSERIAL PRIMARY KEY,
    event_key     CHAR(64) NOT NULL,
    vendor_task_id VARCHAR(64),
    custom_id     VARCHAR(64),
    phone_enc     BYTEA       NOT NULL,
    phone_hmac    CHAR(64)    NOT NULL,
    phone_mask    VARCHAR(11) NOT NULL,
    key_version   SMALLINT    NOT NULL DEFAULT 1,
    report_status SMALLINT,
    report_desc   VARCHAR(128),
    report_time   TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uk_unmatched_report_event UNIQUE(event_key),
    CONSTRAINT fk_unmatched_report_event
      FOREIGN KEY(event_key) REFERENCES report_event(event_key) ON DELETE RESTRICT,
    CONSTRAINT ck_unmatched_vendor_task_pseudonym CHECK (
      vendor_task_id IS NULL OR vendor_task_id ~ '^[0-9a-f]{64}$'
    ),
    CONSTRAINT ck_unmatched_custom_pseudonym CHECK (
      custom_id IS NULL OR custom_id ~ '^[0-9a-f]{64}$'
    )
);
CREATE INDEX idx_unmatched_hmac ON unmatched_report(phone_hmac, created_at);
CREATE INDEX idx_unmatched_time ON unmatched_report(created_at);
CREATE INDEX idx_unmatched_report_time ON unmatched_report(report_time, id)
    WHERE report_time IS NOT NULL;

-- ─────────────── 后台任务健康（v1.5） ───────────────
CREATE TABLE job_run (
    id          BIGSERIAL PRIMARY KEY,
    job_name    VARCHAR(48)  NOT NULL,      -- poll_report / reconcile / anomaly_scan ...
    started_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    duration_ms INTEGER,
    status      VARCHAR(10)  NOT NULL DEFAULT 'running'
        CHECK (status IN ('running','success','failed')),
    items       INTEGER      NOT NULL DEFAULT 0,   -- 本次处理条数
    error       VARCHAR(512)
);
CREATE INDEX idx_job_name_time ON job_run(job_name, started_at DESC);
CREATE INDEX idx_job_failed ON job_run(status, started_at) WHERE status = 'failed';

-- ─────────────── Web 导入任务 ───────────────
CREATE TABLE import_task (
    id           BIGSERIAL PRIMARY KEY,
    import_id    UUID        NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    creator      VARCHAR(64) NOT NULL,                    -- 事件时登录名快照
    creator_account_id BIGINT REFERENCES user_account(id) ON DELETE RESTRICT,
    creator_identity_id BIGINT,
    filename     VARCHAR(256) NOT NULL,
    valid_cnt    INTEGER     NOT NULL DEFAULT 0,
    invalid_cnt  INTEGER     NOT NULL DEFAULT 0,
    dup_cnt      INTEGER     NOT NULL DEFAULT 0,
    black_cnt    INTEGER     NOT NULL DEFAULT 0,
    invalid_file VARCHAR(256),                            -- 仅phone_mask+原行号+原因的CSV
    parse_status VARCHAR(12) NOT NULL DEFAULT 'ready',
    parse_error  VARCHAR(32),
    source_file  VARCHAR(256),                            -- SMSI1 分帧 AES-GCM 密文
    source_size  INTEGER,
    parse_lease_id UUID,
    parse_started_at TIMESTAMPTZ,
    parse_lease_expires_at TIMESTAMPTZ,
    parse_attempts SMALLINT NOT NULL DEFAULT 0,
    used         BOOLEAN     NOT NULL DEFAULT FALSE,    -- 滚动升级兼容列；新代码不再读写
    state        VARCHAR(10) NOT NULL DEFAULT 'ready',
    reservation_id UUID,
    reserved_by_account_id BIGINT,
    reserved_at  TIMESTAMPTZ,
    reservation_expires_at TIMESTAMPTZ,
    consumed_batch_id BIGINT,
    consumed_at  TIMESTAMPTZ,
    payload_purged_at TIMESTAMPTZ,                       -- 过期后仅保留无PII消费绑定
    expires_at   TIMESTAMPTZ NOT NULL,                    -- 创建+24h
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT fk_import_task_creator_identity
      FOREIGN KEY (creator_identity_id,creator_account_id)
      REFERENCES auth_identity(id,account_id) ON DELETE RESTRICT,
    CONSTRAINT fk_import_reserved_account
      FOREIGN KEY (reserved_by_account_id)
      REFERENCES user_account(id) ON DELETE RESTRICT,
    CONSTRAINT fk_import_consumed_batch
      FOREIGN KEY (consumed_batch_id)
      REFERENCES sms_batch(id) ON DELETE RESTRICT,
    CONSTRAINT uk_import_reservation_id UNIQUE (reservation_id),
    CONSTRAINT uk_import_consumed_batch UNIQUE (consumed_batch_id),
    CONSTRAINT ck_import_task_canonical_filename
      CHECK (filename IN ('upload.csv','upload.xlsx')),
    CONSTRAINT ck_import_task_state
      CHECK (state IN ('ready','reserved','consumed')),
    CONSTRAINT ck_import_parse_status
      CHECK (parse_status IN ('staging','pending','processing','ready','failed')),
    CONSTRAINT ck_import_source_size
      CHECK (source_size IS NULL OR source_size>=0),
    CONSTRAINT ck_import_parse_source CHECK (
      parse_status NOT IN ('staging','pending','processing')
      OR (source_file IS NOT NULL AND source_size IS NOT NULL)
    ),
    CONSTRAINT ck_import_parse_attempts
      CHECK (parse_attempts>=0 AND parse_attempts<=3),
    CONSTRAINT ck_import_parse_error
      CHECK (
        parse_error IS NULL OR parse_error IN (
          'IMPORT_STAGE_FAILED','IMPORT_QUEUE_UNAVAILABLE',
          'IMPORT_RETRY_PENDING','IMPORT_FORMAT_INVALID',
          'IMPORT_TOO_LARGE','IMPORT_PARSE_FAILED'
        )
      ),
    CONSTRAINT ck_import_parse_lease CHECK (
      (
        parse_status='processing'
        AND parse_lease_id IS NOT NULL
        AND parse_lease_expires_at IS NOT NULL
      )
      OR (
        parse_status<>'processing'
        AND parse_lease_id IS NULL
        AND parse_lease_expires_at IS NULL
      )
    ),
    CONSTRAINT ck_import_task_creator_principal_pair CHECK (
      (creator_account_id IS NULL AND creator_identity_id IS NULL)
      OR (creator_account_id IS NOT NULL AND creator_identity_id IS NOT NULL)
    ),
    CONSTRAINT ck_import_task_reservation_state CHECK (
      (
        state='ready'
        AND reservation_id IS NULL
        AND reserved_by_account_id IS NULL
        AND reserved_at IS NULL
        AND reservation_expires_at IS NULL
        AND consumed_batch_id IS NULL
        AND consumed_at IS NULL
      )
      OR (
        state='reserved'
        AND reservation_id IS NOT NULL
        AND reserved_by_account_id IS NOT NULL
        AND reserved_at IS NOT NULL
        AND reservation_expires_at IS NOT NULL
        AND consumed_batch_id IS NULL
        AND consumed_at IS NULL
      )
      OR (
        state='consumed'
        AND reservation_id IS NOT NULL
        AND reserved_by_account_id IS NOT NULL
        AND reserved_at IS NOT NULL
        AND reservation_expires_at IS NOT NULL
        AND consumed_batch_id IS NOT NULL
        AND consumed_at IS NOT NULL
      )
    )
);
CREATE INDEX idx_import_expire ON import_task(expires_at);
CREATE INDEX idx_import_creator_account
    ON import_task(creator_account_id, created_at DESC);
CREATE INDEX idx_import_reservation_expiry
    ON import_task(state, reservation_expires_at)
    WHERE state='reserved';
CREATE INDEX idx_import_parse_due
    ON import_task(parse_status, parse_lease_expires_at, created_at)
    WHERE parse_status IN ('pending','processing');

CREATE TABLE import_phone (
    id             BIGSERIAL PRIMARY KEY,
    import_task_id BIGINT      NOT NULL REFERENCES import_task(id) ON DELETE CASCADE,
    phone_enc      BYTEA       NOT NULL,
    phone_hmac     CHAR(64)    NOT NULL,
    phone_mask     VARCHAR(11) NOT NULL,
    key_version    SMALLINT    NOT NULL DEFAULT 1,
    source_row     INTEGER     NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uk_import_phone UNIQUE (import_task_id, phone_hmac)
);
CREATE INDEX idx_import_phone_task ON import_phone(import_task_id);

-- ─────────────── 审批 ───────────────
CREATE TABLE approval (
    id         BIGSERIAL PRIMARY KEY,
    batch_id   BIGINT      NOT NULL UNIQUE REFERENCES sms_batch(id),
    applicant  VARCHAR(64) NOT NULL,      -- 事件时登录名快照，不参与回避判断
    applicant_account_id BIGINT REFERENCES user_account(id) ON DELETE RESTRICT,
    applicant_identity_id BIGINT,
    dept       VARCHAR(128) NOT NULL,
    trigger_threshold INTEGER,
    trigger_threshold_source VARCHAR(16) NOT NULL DEFAULT 'legacy_unknown',
    status     VARCHAR(10) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','approved','rejected','expired')),
    approver   VARCHAR(64),               -- 事件时登录名快照
    approver_account_id BIGINT REFERENCES user_account(id) ON DELETE RESTRICT,
    approver_identity_id BIGINT,
    reason     VARCHAR(256),
    decided_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    generation INTEGER NOT NULL DEFAULT 1,
    CONSTRAINT chk_approval_trigger_threshold_source
        CHECK (trigger_threshold_source IN ('snapshot','legacy_unknown')),
    CONSTRAINT chk_approval_trigger_threshold CHECK (
        (trigger_threshold_source='snapshot' AND trigger_threshold > 0)
        OR (trigger_threshold_source='legacy_unknown' AND trigger_threshold IS NULL)
    ),
    CONSTRAINT fk_approval_applicant_identity
      FOREIGN KEY (applicant_identity_id,applicant_account_id)
      REFERENCES auth_identity(id,account_id) ON DELETE RESTRICT,
    CONSTRAINT fk_approval_approver_identity
      FOREIGN KEY (approver_identity_id,approver_account_id)
      REFERENCES auth_identity(id,account_id) ON DELETE RESTRICT,
    CONSTRAINT ck_approval_applicant_principal_pair CHECK (
      (applicant_account_id IS NULL AND applicant_identity_id IS NULL)
      OR (applicant_account_id IS NOT NULL AND applicant_identity_id IS NOT NULL)
    ),
    CONSTRAINT ck_approval_approver_principal_pair CHECK (
      (approver_account_id IS NULL AND approver_identity_id IS NULL)
      OR (approver_account_id IS NOT NULL AND approver_identity_id IS NOT NULL)
    ),
    CONSTRAINT chk_no_self_approve CHECK (
      approver_account_id IS NULL
      OR applicant_account_id IS NULL
      OR approver_account_id <> applicant_account_id
    ),
    CONSTRAINT ck_approval_reason_no_phone CHECK (
      reason IS NULL OR reason !~ '(^|[^0-9])1[0-9]{10}([^0-9]|$)'
    ),
    CONSTRAINT ck_approval_generation_positive CHECK (generation >= 1)
);
CREATE INDEX idx_approval_status ON approval(status, created_at);
CREATE INDEX idx_approval_applicant_account
    ON approval(applicant_account_id, created_at DESC);
CREATE INDEX idx_approval_approver_account
    ON approval(approver_account_id, decided_at DESC);

-- ─────────────── 模板与签名 ───────────────
CREATE TABLE sms_template (
    id                   BIGSERIAL PRIMARY KEY,
    name                 VARCHAR(64)  NOT NULL DEFAULT '[encrypted]', -- 固定非敏感标记
    name_enc             BYTEA        NOT NULL,           -- 模板 ID 绑定 AES-GCM
    content              VARCHAR(500) NOT NULL DEFAULT '[encrypted]', -- 固定非敏感标记
    content_enc          BYTEA        NOT NULL,           -- 模板定义：版本头+上下文 AES-GCM
    var_specs            JSONB,                           -- 变量声明,如 [{"pos":1,"max_len":10},{"pos":2,"max_len":6}]
                                                          -- 提交厂商时按序转为 {s<max_len>}；渲染时校验参数长度
    dept                 VARCHAR(128) NOT NULL,
    vendor_template_id   VARCHAR(64),
    vendor_state         VARCHAR(10)  NOT NULL DEFAULT 'draft'
        CHECK (vendor_state IN ('draft','pending','approved','rejected')),
    vendor_reject_reason VARCHAR(256),
    created_by           VARCHAR(64)  NOT NULL,
    created_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT ck_sms_template_content_marker CHECK (content='[encrypted]'),
    CONSTRAINT ck_sms_template_name_marker CHECK (name='[encrypted]'),
    CONSTRAINT ck_sms_template_reject_reason_no_phone CHECK (
      vendor_reject_reason IS NULL
      OR vendor_reject_reason !~ '(^|[^0-9])1[0-9]{10}([^0-9]|$)'
    )
);

CREATE TABLE sms_sign (
    id                   BIGSERIAL PRIMARY KEY,
    name                 VARCHAR(32) NOT NULL UNIQUE,
    vendor_sign_id       VARCHAR(64),
    vendor_state         VARCHAR(10) NOT NULL DEFAULT 'pending'
        CHECK (vendor_state IN ('pending','approved','rejected')),
    vendor_reject_reason VARCHAR(256),
    created_by           VARCHAR(64) NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_sms_sign_reject_reason_no_phone CHECK (
      vendor_reject_reason IS NULL
      OR vendor_reject_reason !~ '(^|[^0-9])1[0-9]{10}([^0-9]|$)'
    )
);

-- ─────────────── 管控 ───────────────
CREATE TABLE blacklist (
    phone_hmac  CHAR(64)    PRIMARY KEY,
    phone_enc   BYTEA       NOT NULL,
    phone_mask  VARCHAR(11) NOT NULL,
    key_version SMALLINT    NOT NULL DEFAULT 1,
    source      VARCHAR(16) NOT NULL DEFAULT 'manual'
        CHECK (source IN ('manual','reply_optout','import')),
    remark      VARCHAR(128),
    created_by  VARCHAR(64) NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_blacklist_remark_no_phone CHECK (
      remark IS NULL OR remark !~ '(^|[^0-9])1[0-9]{10}([^0-9]|$)'
    )
);

CREATE TABLE blacklist_hmac_alias (
    blacklist_digest CHAR(64) NOT NULL,
    hmac_key_version     SMALLINT NOT NULL
        CONSTRAINT ck_blacklist_hmac_alias_version
        CHECK (hmac_key_version BETWEEN 1 AND 32767),
    hmac_digest          CHAR(64) NOT NULL
        CONSTRAINT ck_blacklist_hmac_alias_digest
        CHECK (hmac_digest ~ '^[0-9a-f]{64}$'),
    CONSTRAINT pk_blacklist_hmac_alias
      PRIMARY KEY (hmac_key_version,hmac_digest),
    CONSTRAINT uq_blacklist_hmac_alias_owner_version
      UNIQUE (blacklist_digest,hmac_key_version)
);
ALTER TABLE blacklist_hmac_alias
  ADD CONSTRAINT fk_blacklist_hmac_alias_owner
  FOREIGN KEY(blacklist_digest) REFERENCES blacklist(phone_hmac)
  ON UPDATE CASCADE ON DELETE CASCADE;

-- 黑名单写入递增代际。发送授权只比较这一行，不在厂商 HTTP 期间持锁。
CREATE TABLE blacklist_policy_generation (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    generation BIGINT NOT NULL CHECK (generation >= 1)
);
INSERT INTO blacklist_policy_generation(id, generation) VALUES (1, 1);
REVOKE ALL ON blacklist_policy_generation FROM PUBLIC;

CREATE OR REPLACE FUNCTION bump_blacklist_policy_generation()
RETURNS bigint
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
  next_generation bigint;
BEGIN
  UPDATE blacklist_policy_generation
  SET generation = generation + 1
  WHERE id = 1
  RETURNING generation INTO next_generation;
  IF next_generation IS NULL THEN
    RAISE EXCEPTION 'blacklist policy generation unavailable';
  END IF;
  RETURN next_generation;
END
$$;
REVOKE ALL ON FUNCTION bump_blacklist_policy_generation() FROM PUBLIC;

CREATE TABLE sensitive_word (
    id         BIGSERIAL PRIMARY KEY,
    word       VARCHAR(64) NOT NULL UNIQUE,
    created_by VARCHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ─────────────── 结果回调任务 ───────────────
CREATE TABLE callback_report_event (
    event_key          CHAR(64) PRIMARY KEY,
    batch_id           BIGINT NOT NULL REFERENCES sms_batch(id),
    message_id         BIGINT NOT NULL,
    message_created_at TIMESTAMPTZ NOT NULL,
    message_status     VARCHAR(10) NOT NULL,
    report_desc        VARCHAR(128) NOT NULL DEFAULT '',
    report_time        TIMESTAMPTZ NOT NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_cb_report_event_batch ON callback_report_event(batch_id,created_at);
CREATE INDEX idx_cb_report_event_created ON callback_report_event(created_at);

CREATE TABLE callback_task (
    id            BIGSERIAL PRIMARY KEY,
    event_id      UUID NOT NULL DEFAULT gen_random_uuid(),
    correlation_id UUID NOT NULL DEFAULT gen_random_uuid(),
    app_id        BIGINT      NOT NULL REFERENCES app(id),
    event         VARCHAR(24) NOT NULL,   -- batch.finished / message.report
    batch_id      BIGINT,
    source_report_event_key CHAR(64),
    message_ids   BIGINT[]    NOT NULL DEFAULT '{}', -- message.report引用，严禁phone/body
    message_times TIMESTAMPTZ[] NOT NULL DEFAULT '{}', -- 消息分区created_at，与message_ids复合定位
    event_keys    CHAR(64)[] NOT NULL DEFAULT '{}', -- 无PII报告事件SHA-256，与message_ids等长
    url           VARCHAR(256) NOT NULL,
    callback_secret_enc BYTEA NOT NULL, -- 创建时固化；仅当前配置仍匹配时允许重试
    callback_secret_key_version SMALLINT NOT NULL
      CONSTRAINT chk_callback_secret_key_version CHECK (callback_secret_key_version > 0),
    signature_version SMALLINT NOT NULL DEFAULT 1
      CONSTRAINT chk_callback_signature_version CHECK (signature_version = 1),
    status        VARCHAR(10) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','retrying','done','dead')),
    retry_count   SMALLINT    NOT NULL DEFAULT 0,
    next_retry_at TIMESTAMPTZ,
    lease_id      UUID,
    lease_expires_at TIMESTAMPTZ,
    takeover_count INTEGER NOT NULL DEFAULT 0,
    last_http_code INTEGER,
    last_error    VARCHAR(256),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ,
    CONSTRAINT chk_cb_message_refs CHECK (
      cardinality(message_ids) = cardinality(message_times)
      AND cardinality(message_ids) = cardinality(event_keys)
    ),
    CONSTRAINT chk_cb_lease_pair CHECK (
      (lease_id IS NULL AND lease_expires_at IS NULL)
      OR (lease_id IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CONSTRAINT chk_cb_lease_state CHECK (
      lease_id IS NULL OR status='retrying'
    ),
    CONSTRAINT chk_cb_takeover_count CHECK (
      takeover_count>=0
    ),
    CONSTRAINT fk_cb_source_report_event
      FOREIGN KEY(source_report_event_key)
      REFERENCES report_event(event_key) ON DELETE RESTRICT
);
CREATE UNIQUE INDEX uk_callback_task_event_id ON callback_task(event_id);
CREATE INDEX idx_callback_correlation ON callback_task(correlation_id,created_at);
CREATE UNIQUE INDEX uk_cb_batch_source_event
    ON callback_task(batch_id,source_report_event_key)
    WHERE event='batch.finished' AND source_report_event_key IS NOT NULL;
CREATE INDEX idx_cb_pending ON callback_task(status, next_retry_at)
    WHERE status IN ('pending','retrying');
CREATE INDEX idx_cb_app_admission ON callback_task(app_id,status)
    WHERE status IN ('pending','retrying','dead');
CREATE INDEX idx_cb_lease_expiry ON callback_task(lease_expires_at,id)
    WHERE lease_id IS NOT NULL;
CREATE INDEX idx_cb_event_keys ON callback_task USING GIN(event_keys);

-- batch.finished 入队时冻结的汇总。不含手机号、正文或回调 body。
-- 运行角色没有 UPDATE。终态清理随 callback_task 级联删除。
CREATE TABLE callback_batch_event (
    id BIGSERIAL PRIMARY KEY,
    task_id BIGINT NOT NULL UNIQUE,
    batch_id BIGINT NOT NULL,
    source_report_event_key CHAR(64),
    recovered_from_task_id BIGINT UNIQUE,
    batch_no CHAR(32) NOT NULL,
    biz_id VARCHAR(32),
    category VARCHAR(8) NOT NULL,
    status VARCHAR(20),
    total INTEGER,
    delivered INTEGER,
    failed INTEGER,
    unknown_cnt INTEGER,
    manual_resolution_required BOOLEAN,
    finished_at TIMESTAMPTZ NOT NULL,
    legacy_unavailable BOOLEAN NOT NULL DEFAULT false,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT fk_cbe_task FOREIGN KEY (task_id)
      REFERENCES callback_task(id) ON DELETE CASCADE,
    CONSTRAINT fk_cbe_batch FOREIGN KEY (batch_id)
      REFERENCES sms_batch(id) ON DELETE RESTRICT,
    CONSTRAINT fk_cbe_recovered_from FOREIGN KEY (recovered_from_task_id)
      REFERENCES callback_task(id) ON DELETE RESTRICT,
    CONSTRAINT fk_cbe_source_report FOREIGN KEY (source_report_event_key)
      REFERENCES report_event(event_key) ON DELETE RESTRICT,
    CONSTRAINT ck_cbe_recovery_identity CHECK (
      recovered_from_task_id IS NULL OR recovered_from_task_id <> task_id
    ),
    CONSTRAINT ck_cbe_payload CHECK (
      (
        legacy_unavailable
        AND status IS NULL
        AND total IS NULL
        AND delivered IS NULL
        AND failed IS NULL
        AND unknown_cnt IS NULL
        AND manual_resolution_required IS NULL
        AND recovered_from_task_id IS NULL
      )
      OR (
        NOT legacy_unavailable
        AND status IN (
          'completed','completed_unknown','cancelled','expired','rejected'
        )
        AND category IN ('verify','notice','market')
        AND total IS NOT NULL AND total >= 0
        AND delivered IS NOT NULL AND delivered >= 0
        AND failed IS NOT NULL AND failed >= 0
        AND unknown_cnt IS NOT NULL AND unknown_cnt >= 0
        AND manual_resolution_required = (status = 'completed_unknown')
      )
    )
);
COMMENT ON TABLE callback_batch_event IS
  'batch.finished 创建时冻结的汇总，不含手机号、正文或回调 body';
CREATE INDEX idx_cbe_batch ON callback_batch_event(batch_id);
CREATE UNIQUE INDEX uk_cbe_batch_source
  ON callback_batch_event(batch_id, source_report_event_key)
  WHERE source_report_event_key IS NOT NULL;
CREATE OR REPLACE FUNCTION reject_callback_batch_event_update()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog
AS $$
BEGIN
  RAISE EXCEPTION 'callback_batch_event is immutable';
END
$$;
REVOKE ALL ON FUNCTION reject_callback_batch_event_update() FROM PUBLIC;
DROP TRIGGER IF EXISTS trg_cbe_no_update ON callback_batch_event;
CREATE TRIGGER trg_cbe_no_update
BEFORE UPDATE ON callback_batch_event
FOR EACH ROW EXECUTE FUNCTION reject_callback_batch_event_update();
REVOKE ALL ON callback_batch_event FROM PUBLIC;

CREATE TABLE callback_authority_lease (
    app_id      BIGINT PRIMARY KEY REFERENCES app(id) ON DELETE CASCADE,
    task_id     BIGINT NOT NULL UNIQUE REFERENCES callback_task(id) ON DELETE CASCADE,
    lease_id    UUID NOT NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
REVOKE ALL ON callback_authority_lease FROM PUBLIC;

-- 回调配置撤销与旧任务隔离必须和 app 更新处于同一数据库事务；
-- SECURITY DEFINER 只由触发器调用，避免给 sms_accept callback_task UPDATE 权限。
CREATE OR REPLACE FUNCTION revoke_callback_tasks_on_app_change()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
BEGIN
  IF OLD.callback_url IS DISTINCT FROM NEW.callback_url
     OR OLD.callback_secret_enc IS DISTINCT FROM NEW.callback_secret_enc
     OR (
       OLD.callback_report_enabled=true
       AND NEW.callback_report_enabled=false
     )
     OR (OLD.status=1 AND NEW.status<>1)
  THEN
    UPDATE public.callback_task SET status='dead',retry_count=0,
      next_retry_at=NULL,lease_id=NULL,lease_expires_at=NULL,
      last_http_code=NULL,last_error='CallbackConfigRevoked',
      finished_at=now()
    WHERE app_id=NEW.id AND status IN ('pending','retrying')
      AND (
        OLD.callback_url IS DISTINCT FROM NEW.callback_url
        OR OLD.callback_secret_enc IS DISTINCT FROM NEW.callback_secret_enc
        OR (OLD.status=1 AND NEW.status<>1)
        OR (
          OLD.callback_report_enabled=true
          AND NEW.callback_report_enabled=false
          AND event='message.report'
        )
      );
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION revoke_callback_tasks_on_app_change() FROM PUBLIC;

CREATE TRIGGER trg_app_revoke_callback_tasks
AFTER UPDATE OF callback_url,callback_secret_enc,
  callback_report_enabled,status ON app
FOR EACH ROW EXECUTE FUNCTION revoke_callback_tasks_on_app_change();

-- worker 的无 PII 租约事实；运行角色只追加，过期明细仅由受限清理函数删除。poll_report/poll_reply 的 task_id=1 表示单例轮询源。
CREATE TABLE worker_lease_event (
    id          BIGSERIAL PRIMARY KEY,
    task_kind   VARCHAR(16) NOT NULL
                CHECK (task_kind IN ('callback','export','raw','poll_report','poll_reply')),
    task_id     BIGINT NOT NULL CHECK (task_id>0),
    event_type  VARCHAR(24) NOT NULL
                CHECK (event_type IN (
                  'acquired','takeover','heartbeat_lost',
                  'fencing_miss','dead','manual_retry',
                  'extend_rejected','owner_lost','renewal_unavailable',
                  'release_unavailable','deadline_elapsed'
                )),
    lease_id    UUID,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_worker_lease_event_metrics
    ON worker_lease_event(task_kind,event_type,created_at);
CREATE INDEX idx_worker_lease_event_retention ON worker_lease_event(created_at,id);

-- 发送失败观测不含 SQL、参数、厂商内容或凭据；紧凑维度计数表（最多 10 行），业务失败回读不依赖它。
CREATE TABLE send_db_failure_event (
    phase VARCHAR(16) NOT NULL CHECK (phase IN ('claim','finalize')),
    reason VARCHAR(24) NOT NULL CHECK (reason IN (
        'cas_lost','db_deadlock','db_timeout','db_connection','unexpected'
    )),
    event_count BIGINT NOT NULL CHECK (event_count >= 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (phase, reason)
);

CREATE FUNCTION record_send_db_failure(p_phase text, p_reason text)
RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF p_phase IS NULL OR p_phase NOT IN ('claim','finalize')
       OR p_reason IS NULL OR p_reason NOT IN (
           'cas_lost','db_deadlock','db_timeout','db_connection','unexpected'
       ) THEN
        RAISE EXCEPTION 'invalid send database event' USING ERRCODE = '22023';
    END IF;
    INSERT INTO public.send_db_failure_event(phase, reason, event_count, updated_at)
    VALUES (p_phase, p_reason, 1, now())
    ON CONFLICT (phase, reason) DO UPDATE
    SET event_count = public.send_db_failure_event.event_count + 1,
        updated_at = now();
END
$$;

CREATE FUNCTION compact_runtime_events(
            p_stream text, p_cutoff timestamptz, p_limit integer
        ) RETURNS bigint
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE
            retention_text text;
            retention_days integer;
            expiry timestamptz;
            affected bigint;
        BEGIN
            IF p_stream IS NULL OR p_stream <> 'worker_lease'
               OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 1000
               OR p_cutoff IS NULL OR NOT isfinite(p_cutoff)
               OR p_cutoff>clock_timestamp() THEN
                RAISE EXCEPTION 'invalid runtime event compaction request' USING ERRCODE='22023';
            END IF;
            SELECT value INTO retention_text FROM public.sys_config
            WHERE key='runtime_event_retention_days';
            IF retention_text IS NULL OR retention_text !~ '^[0-9]{1,3}$' THEN
                RAISE EXCEPTION 'invalid runtime event retention policy' USING ERRCODE='22023';
            END IF;
            retention_days := retention_text::integer;
            IF retention_days NOT BETWEEN 1 AND 365 THEN
                RAISE EXCEPTION 'invalid runtime event retention policy' USING ERRCODE='22023';
            END IF;
            expiry := p_cutoff-make_interval(days=>retention_days);
            WITH due AS MATERIALIZED (
                SELECT id FROM public.worker_lease_event WHERE created_at<expiry
                ORDER BY created_at,id LIMIT p_limit FOR UPDATE SKIP LOCKED
            ), removed AS (
                DELETE FROM public.worker_lease_event e USING due
                WHERE e.id=due.id RETURNING e.id
            )
            SELECT count(*) INTO affected FROM removed;
            RETURN affected;
        END
        $$;

CREATE FUNCTION compact_lifecycle_ledgers(
            p_stream text, p_cutoff timestamptz, p_limit integer
        ) RETURNS bigint
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE
            retention_text text;
            retention_days integer;
            affected bigint;
            batch_ids bigint[];
            claim_ids bigint[];
            bound_affected bigint := 0;
            unbound_affected bigint := 0;
            remaining_limit integer;
        BEGIN
            IF p_stream IS NULL
               OR p_stream NOT IN ('usage_chunk_allocation', 'idempotency_claim')
               OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 1000
               OR p_cutoff IS NULL OR NOT isfinite(p_cutoff)
               OR p_cutoff>clock_timestamp() THEN
                RAISE EXCEPTION 'invalid lifecycle ledger compaction request' USING ERRCODE='22023';
            END IF;
            IF p_stream = 'usage_chunk_allocation' THEN
                SELECT value INTO retention_text FROM public.sys_config
                WHERE key='usage_ledger_retention_days';
                IF retention_text IS NULL OR retention_text !~ '^[0-9]{1,4}$' THEN
                    RAISE EXCEPTION 'invalid usage ledger retention policy' USING ERRCODE='22023';
                END IF;
                retention_days := retention_text::integer;
                IF retention_days NOT BETWEEN 1 AND 3650 THEN
                    RAISE EXCEPTION 'invalid usage ledger retention policy' USING ERRCODE='22023';
                END IF;
                WITH due AS MATERIALIZED (
                    SELECT a.chunk_id
                    FROM public.usage_chunk_allocation a
                    LEFT JOIN public.usage_reservation r ON r.id=a.reservation_id
                    JOIN public.sms_batch b ON b.id=a.batch_id
                    WHERE (
                        (
                          a.reservation_id IS NULL
                          AND b.created_at <= p_cutoff - make_interval(days => retention_days)
                        )
                        OR (
                          a.reservation_id IS NOT NULL
                          AND r.id IS NOT NULL
                          AND r.usage_date < ((p_cutoff AT TIME ZONE 'Asia/Shanghai')::date - retention_days)
                          AND r.state IN ('released','committed')
                          AND NOT EXISTS (
                            SELECT 1 FROM public.usage_quota_entry q
                            WHERE q.reservation_id=r.id AND q.expires_at>p_cutoff
                          )
                          AND NOT EXISTS (
                            SELECT 1 FROM public.usage_frequency_entry f
                            WHERE f.reservation_id=r.id AND f.expires_at>p_cutoff
                          )
                        )
                      )
                      AND b.status IN ('completed','completed_unknown','rejected','expired','cancelled')
                      AND NOT EXISTS (
                        SELECT 1 FROM public.sms_chunk c
                        WHERE c.batch_id=a.batch_id
                          AND c.status NOT IN ('submitted','failed','unknown_terminal')
                      )
                      AND NOT EXISTS (
                        SELECT 1 FROM public.sms_chunk c
                        WHERE c.batch_id=a.batch_id AND c.status='unknown_terminal'
                          AND NOT EXISTS (
                            SELECT 1 FROM public.sms_uncertain_resolution ur
                            WHERE ur.chunk_id=c.id AND ur.state='closed'
                          )
                      )
                    ORDER BY a.chunk_id LIMIT p_limit FOR UPDATE OF a SKIP LOCKED
                ), removed AS (
                    DELETE FROM public.usage_chunk_allocation a USING due
                    WHERE a.chunk_id=due.chunk_id RETURNING a.chunk_id
                )
                SELECT count(*) INTO affected FROM removed;
                RETURN affected;
            END IF;

            SELECT value INTO retention_text FROM public.sys_config
            WHERE key='job_history_days';
            IF retention_text IS NULL OR retention_text !~ '^[0-9]{1,4}$' THEN
                RAISE EXCEPTION 'invalid idempotency claim retention policy' USING ERRCODE='22023';
            END IF;
            retention_days := retention_text::integer;
            IF retention_days NOT BETWEEN 1 AND 3650 THEN
                RAISE EXCEPTION 'invalid idempotency claim retention policy' USING ERRCODE='22023';
            END IF;

            -- 遵照 sms_batch -> idempotency_claim 锁序串行化，并在持锁后的新语句快照重验保护条件。
            SELECT ARRAY(
                SELECT b.id
                FROM public.idempotency_claim q
                JOIN public.sms_batch b ON b.id=q.batch_id
                WHERE q.batch_id IS NOT NULL
                  AND (
                    (
                      q.state='completed'
                      AND q.result_expires_at IS NOT NULL
                      AND q.result_expires_at <= p_cutoff - make_interval(days => retention_days)
                    )
                    OR (
                      q.state IN ('released','expired')
                      AND q.expires_at <= p_cutoff - make_interval(days => retention_days)
                      AND (q.result_expires_at IS NULL OR q.result_expires_at <= p_cutoff)
                    )
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM public.idempotency_record i
                    WHERE i.scope_kind=q.scope_kind AND i.scope_id=q.scope_id AND i.biz_id=q.biz_id
                  )
                  AND b.status IN ('completed','rejected','expired','cancelled')
                  AND NOT (
                    b.status='completed' AND b.total>0
                    AND NOT EXISTS (SELECT 1 FROM public.sms_chunk c WHERE c.batch_id=b.id)
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM public.sms_chunk c
                    WHERE c.batch_id=b.id AND c.status NOT IN ('submitted','failed')
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM public.callback_task t
                    WHERE t.batch_id=b.id AND t.status NOT IN ('done','dead')
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM public.callback_batch_event e
                    JOIN public.callback_task snapshot_task ON snapshot_task.id=e.task_id
                    WHERE e.batch_id=b.id AND snapshot_task.status NOT IN ('done','dead')
                  )
                ORDER BY b.id, q.id
                LIMIT p_limit
                FOR UPDATE OF b SKIP LOCKED
            ) INTO batch_ids;

            IF coalesce(cardinality(batch_ids), 0) > 0 THEN
                SELECT ARRAY(
                    SELECT q.id
                    FROM public.idempotency_claim q
                    WHERE q.batch_id = ANY(batch_ids)
                      AND (
                        (
                          q.state='completed'
                          AND q.batch_id IS NOT NULL
                          AND q.result_expires_at IS NOT NULL
                          AND q.result_expires_at <= p_cutoff - make_interval(days => retention_days)
                        )
                        OR (
                          q.state IN ('released','expired')
                          AND q.expires_at <= p_cutoff - make_interval(days => retention_days)
                          AND (q.result_expires_at IS NULL OR q.result_expires_at <= p_cutoff)
                        )
                      )
                    ORDER BY q.id
                    LIMIT p_limit
                    FOR UPDATE OF q SKIP LOCKED
                ) INTO claim_ids;

                IF coalesce(cardinality(claim_ids), 0) > 0 THEN
                    WITH removed_bound AS (
                        DELETE FROM public.idempotency_claim q
                        USING public.sms_batch b
                        WHERE q.id = ANY(claim_ids)
                          AND b.id = q.batch_id
                          AND b.id = ANY(batch_ids)
                          AND (
                            (
                              q.state='completed'
                              AND q.batch_id IS NOT NULL
                              AND q.result_expires_at IS NOT NULL
                              AND q.result_expires_at <= p_cutoff - make_interval(days => retention_days)
                            )
                            OR (
                              q.state IN ('released','expired')
                              AND q.expires_at <= p_cutoff - make_interval(days => retention_days)
                              AND (q.result_expires_at IS NULL OR q.result_expires_at <= p_cutoff)
                            )
                          )
                          AND NOT EXISTS (
                            SELECT 1 FROM public.idempotency_record i
                            WHERE i.scope_kind=q.scope_kind
                              AND i.scope_id=q.scope_id
                              AND i.biz_id=q.biz_id
                          )
                          AND b.status IN ('completed','rejected','expired','cancelled')
                          AND NOT (
                            b.status='completed' AND b.total>0
                            AND NOT EXISTS (
                              SELECT 1 FROM public.sms_chunk c WHERE c.batch_id=b.id
                            )
                          )
                          AND NOT EXISTS (
                            SELECT 1 FROM public.sms_chunk c
                            WHERE c.batch_id=b.id AND c.status NOT IN ('submitted','failed')
                          )
                          AND NOT EXISTS (
                            SELECT 1 FROM public.callback_task t
                            WHERE t.batch_id=b.id AND t.status NOT IN ('done','dead')
                          )
                          AND NOT EXISTS (
                            SELECT 1 FROM public.callback_batch_event e
                            JOIN public.callback_task snapshot_task ON snapshot_task.id=e.task_id
                            WHERE e.batch_id=b.id AND snapshot_task.status NOT IN ('done','dead')
                          )
                        RETURNING q.id
                    )
                    SELECT count(*) INTO bound_affected FROM removed_bound;
                END IF;
            END IF;

            remaining_limit := p_limit - bound_affected::integer;
            IF remaining_limit > 0 THEN
                SELECT ARRAY(
                    SELECT q.id
                    FROM public.idempotency_claim q
                    WHERE q.batch_id IS NULL
                      AND q.state IN ('released','expired')
                      AND q.expires_at <= p_cutoff - make_interval(days => retention_days)
                      AND (q.result_expires_at IS NULL OR q.result_expires_at <= p_cutoff)
                      AND NOT EXISTS (
                        SELECT 1 FROM public.idempotency_record i
                        WHERE i.scope_kind=q.scope_kind
                          AND i.scope_id=q.scope_id
                          AND i.biz_id=q.biz_id
                      )
                    ORDER BY q.id
                    LIMIT remaining_limit
                    FOR UPDATE OF q SKIP LOCKED
                ) INTO claim_ids;

                IF coalesce(cardinality(claim_ids), 0) > 0 THEN
                    WITH removed_unbound AS (
                        DELETE FROM public.idempotency_claim q
                        WHERE q.id = ANY(claim_ids)
                          AND q.batch_id IS NULL
                          AND q.state IN ('released','expired')
                          AND q.expires_at <= p_cutoff - make_interval(days => retention_days)
                          AND (q.result_expires_at IS NULL OR q.result_expires_at <= p_cutoff)
                          AND NOT EXISTS (
                            SELECT 1 FROM public.idempotency_record i
                            WHERE i.scope_kind=q.scope_kind
                              AND i.scope_id=q.scope_id
                              AND i.biz_id=q.biz_id
                          )
                        RETURNING q.id
                    )
                    SELECT count(*) INTO unbound_affected FROM removed_unbound;
                END IF;
            END IF;

            affected := bound_affected + unbound_affected;
            RETURN affected;
        END
        $$;

-- ─────────────── 余额 / 告警 ───────────────
CREATE TABLE balance_snapshot (
    id         BIGSERIAL PRIMARY KEY,
    balance    INTEGER     NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_balance_time ON balance_snapshot(fetched_at);

CREATE TABLE alert_log (
    id         BIGSERIAL PRIMARY KEY,
    alert_type VARCHAR(32) NOT NULL,
    level      VARCHAR(8)  NOT NULL DEFAULT 'warn' CHECK (level IN ('info','warn','crit')),
    title      VARCHAR(128) NOT NULL,
    detail     JSONB,       -- 禁止phone/mobile/mobiles及任何号码列表
    channels   VARCHAR(64) NOT NULL,
    dedup_key  VARCHAR(128),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_alert_dedup ON alert_log(dedup_key, created_at);

-- ─────────────── 事务性 Outbox ───────────────
-- args 只能保存稳定引用和无 PII 元数据；Celery task_id 固定为 id。
CREATE TABLE outbox_event (
    id             UUID PRIMARY KEY,
    correlation_id UUID NOT NULL DEFAULT gen_random_uuid(),
    dedup_key      VARCHAR(192) NOT NULL UNIQUE,
    event_type     VARCHAR(64)  NOT NULL,
    aggregate_type VARCHAR(32)  NOT NULL,
    aggregate_id   VARCHAR(128) NOT NULL,
    task_name      VARCHAR(128) NOT NULL
                   CONSTRAINT ck_outbox_task_name
                   CHECK (task_name IN (
                     'app.tasks.bind_sign',
                     'app.tasks.bind_template',
                     'app.tasks.adopt_sign',
                     'app.tasks.sync_template',
                     'app.tasks.process_import',
                     'app.tasks.send.process_batch',
                     'app.tasks.send.process_chunk',
                     'app.tasks.deliver_callback',
                     'app.tasks.outbox.compensate_quota',
                     'app.tasks.outbox.deliver_alert',
                     'app.tasks.outbox.release_usage',
                     'app.tasks.outbox.publish_usage_projection',
                     'app.tasks.outbox.trigger_job',
                     'app.tasks.outbox.apply_uncertain_effect'
                   )),
    queue          VARCHAR(16)  NOT NULL
                   CONSTRAINT ck_outbox_queue
                   CHECK (queue IN (
                     'realtime','realtime-report','bulk','callback'
                   )),
    args           JSONB        NOT NULL DEFAULT '[]'::jsonb
                   CHECK (jsonb_typeof(args)='array')
                   CONSTRAINT ck_outbox_args_scalar_refs CHECK (
                     NOT (
                       args @? '$[*] ? (
                         @.type() != "string" && @.type() != "number"
                       )'
                     )
                   ),
    state          VARCHAR(16)  NOT NULL DEFAULT 'pending'
                   CHECK (state IN (
                     'pending','leased','published','processing','completed','dead'
                   )),
    attempts       SMALLINT     NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    failure_count  INTEGER      NOT NULL DEFAULT 0 CHECK (failure_count >= 0),
    max_attempts   SMALLINT     NOT NULL DEFAULT 12
                   CHECK (max_attempts BETWEEN 1 AND 100),
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    capacity_eligible_at TIMESTAMPTZ
      CONSTRAINT ck_outbox_capacity_clock CHECK (
        capacity_eligible_at IS NULL OR (
          capacity_eligible_at >= created_at
          AND event_type IN ('callback.ready','chunk.ready')
        )
      ),
    lease_id       UUID,
    lease_expires_at TIMESTAMPTZ,
    published_at   TIMESTAMPTZ,
    completed_at   TIMESTAMPTZ,
    last_error     VARCHAR(64),
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT ck_outbox_lease_pair CHECK (
      (lease_id IS NULL AND lease_expires_at IS NULL)
      OR (lease_id IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CONSTRAINT ck_outbox_args_no_pii CHECK (
      (
        args::text !~ '(^|[^0-9])1[0-9]{10}([^0-9]|$)'
        OR (
          task_name IN (
            'app.tasks.bind_sign',
            'app.tasks.bind_template',
            'app.tasks.sync_template'
          )
          AND jsonb_array_length(args)=1
          AND jsonb_typeof(args->0)='number'
          AND args->>0 ~ '^[1-9][0-9]*$'
        )
        OR (
          task_name='app.tasks.adopt_sign'
          AND jsonb_array_length(args)=2
          AND jsonb_typeof(args->0)='number'
          AND args->>0 ~ '^[1-9][0-9]*$'
          AND jsonb_typeof(args->1)='number'
          AND args->>1 ~ '^[1-9][0-9]*$'
          AND (args->>1)::bigint <= 2147483647
        )
        OR (
          task_name='app.tasks.send.process_batch'
          AND jsonb_array_length(args)=1
          AND jsonb_typeof(args->0)='string'
          AND args->>0 ~ '^[0-9a-f]{32}$'
        )
            OR (
              task_name IN (
                'app.tasks.send.process_chunk',
                'app.tasks.outbox.apply_uncertain_effect'
              )
              AND jsonb_array_length(args)=1
              AND jsonb_typeof(args->0)='number'
              AND args->>0 ~ '^[1-9][0-9]*$'
            )
        OR (
          task_name='app.tasks.deliver_callback'
          AND jsonb_array_length(args)=1
          AND jsonb_typeof(args->0)='number'
          AND args->>0 ~ '^[0-9]+$'
        )
        OR (
          task_name='app.tasks.outbox.deliver_alert'
          AND jsonb_array_length(args)=2
          AND jsonb_typeof(args->0)='number'
          AND args->>0 ~ '^[0-9]+$'
          AND args->>1 IN ('wecom','smtp')
        )
        OR (
          task_name='app.tasks.outbox.compensate_quota'
          AND jsonb_array_length(args)=6
          AND jsonb_typeof(args->0)='number'
          AND args->>0 ~ '^[0-9]+$'
          AND jsonb_typeof(args->1)='string'
          AND args->>1 !~ '(^|[^0-9])1[0-9]{10}([^0-9]|$)'
          AND args->>2 IN ('verify','notice','market')
          AND args->>3 ~ '^[0-9]{8}$'
          AND jsonb_typeof(args->4)='number'
          AND args->>4 ~ '^[0-9]+$'
          AND args->>5 ~ (
            '^(batch[:][0-9a-f]{32}[:]cancelled|'
            || 'approval[:][1-9][0-9]*[:](rejected|expired))$'
          )
        )
        OR (
          task_name IN (
            'app.tasks.process_import',
            'app.tasks.outbox.release_usage',
            'app.tasks.outbox.publish_usage_projection'
          )
          AND jsonb_array_length(args)=1
          AND jsonb_typeof(args->0)='string'
          AND args->>0 ~ (
            '^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-'
            || '[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
          )
        )
        OR (
          task_name='app.tasks.outbox.trigger_job'
          AND (
            (
              jsonb_array_length(args)=1
              AND jsonb_typeof(args->0)='string'
              AND args->>0 ~ '^app[.]tasks[.][a-z][a-z0-9_]{0,63}$'
            )
            OR (
              jsonb_array_length(args)=2
              AND args->>0='app.tasks.sync_signs'
              AND jsonb_typeof(args->1)='number'
              AND args->>1 ~ '^[1-9][0-9]*$'
            )
          )
        )
      )
      AND args::text !~ (
        '"(phone|phones|mobile|mobiles|phone_enc|phone_hmac|'
        || 'content|body|secret|password)"[[:space:]]*:'
      )
    ),
    CONSTRAINT ck_outbox_refs_no_pii CHECK (
      (
        aggregate_id !~ '(^|[^0-9])1[0-9]{10}([^0-9]|$)'
        OR (
          task_name IN (
            'app.tasks.bind_sign',
            'app.tasks.bind_template',
            'app.tasks.adopt_sign',
            'app.tasks.sync_template',
            'app.tasks.outbox.apply_uncertain_effect'
          )
          AND aggregate_id ~ '^[1-9][0-9]*$'
        )
        OR (
          task_name='app.tasks.send.process_batch'
          AND aggregate_id ~ '^[0-9a-f]{32}$'
        )
        OR (
          task_name='app.tasks.send.process_chunk'
          AND aggregate_id ~ '^[1-9][0-9]*$'
        )
        OR (
          task_name='app.tasks.outbox.compensate_quota'
          AND aggregate_id ~ '^([0-9a-f]{32}|[0-9]+)$'
        )
        OR (
          task_name IN (
            'app.tasks.deliver_callback',
            'app.tasks.outbox.deliver_alert'
          )
          AND aggregate_id ~ '^[0-9]+$'
        )
        OR (
          task_name IN (
            'app.tasks.process_import',
            'app.tasks.outbox.release_usage',
            'app.tasks.outbox.publish_usage_projection'
          )
          AND aggregate_id ~ (
            '^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-'
            || '[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
          )
        )
        OR (
          task_name='app.tasks.outbox.trigger_job'
          AND aggregate_id ~ '^([a-z][a-z0-9_]{0,63}|[1-9][0-9]*)$'
        )
      )
      AND (
        dedup_key !~ '(^|[^0-9])1[0-9]{10}([^0-9]|$)'
        OR dedup_key ~ (
          '^(batch[.]ready[:][0-9a-f]{32}|'
              || 'chunk[.]ready[:][1-9][0-9]*|'
              || 'uncertain[.]effect[:][1-9][0-9]*[:][1-9][0-9]*|'
          || 'scheduled[:][0-9a-f]{32}[:]ready|'
          || 'batch[:][0-9a-f]{32}[:]cancelled|'
          || 'approval[:][1-9][0-9]*[:](approved|rejected|expired)|'
          || 'callback[:][1-9][0-9]*[:]attempt[:][0-9]+|'
          || 'callback[:][1-9][0-9]*[:]authority-busy[:][0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}|'
          || 'alert[:][1-9][0-9]*[:](wecom|smtp)|'
          || 'template[.]sync[:][1-9][0-9]*[:][1-9][0-9]*|'
          || '(template[.]bind|sign[.]bind|sign[.]adopt)[:][1-9][0-9]*[:]'
          || '[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-'
          || '[89ab][0-9a-f]{3}-[0-9a-f]{12}|'
          || 'import[.]parse[:][0-9a-f]{8}-[0-9a-f]{4}-'
          || '[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-'
          || '[0-9a-f]{12}|'
          || 'job[.]trigger[:][a-z][a-z0-9_]{0,63}[:][0-9a-f]{8}-[0-9a-f]{4}-'
          || '[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-'
          || '[0-9a-f]{12}|'
          || 'job[.]trigger[:]sync_signs[:][1-9][0-9]*[:][1-9][0-9]*|'
          || 'usage[.]release[:][0-9a-f]{8}-[0-9a-f]{4}-'
          || '[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-'
          || '[0-9a-f]{12}|'
          || 'usage[.]projection[:][0-9a-f]{8}-[0-9a-f]{4}-'
          || '[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-'
          || '[0-9a-f]{12}[:][1-9][0-9]*[:][1-9][0-9]*)$'
        )
      )
    )
);
CREATE INDEX idx_outbox_correlation ON outbox_event(correlation_id,created_at);
CREATE INDEX idx_outbox_dispatch_due
    ON outbox_event(next_attempt_at,created_at)
    WHERE state IN ('pending','leased','published');
CREATE INDEX idx_outbox_processing_lease
    ON outbox_event(lease_expires_at)
    WHERE state='processing';
CREATE INDEX idx_outbox_backlog
    ON outbox_event(state,created_at)
    WHERE state<>'completed';
CREATE INDEX idx_outbox_completed_cleanup
    ON outbox_event(completed_at, id)
    WHERE state='completed';

-- ─────────────── 配额/频控事实账本 ───────────────
-- PostgreSQL 是唯一事实源；Redis 只保存带版本的绝对值投影。
CREATE SEQUENCE usage_projection_version_seq;

CREATE TABLE usage_reservation (
    id              UUID PRIMARY KEY,
    request_key     VARCHAR(192) NOT NULL,
    app_id          BIGINT NOT NULL CHECK (app_id>=0),
    subject_kind    VARCHAR(16) NOT NULL DEFAULT 'api_app',
    dept            VARCHAR(128) NOT NULL,
    category        VARCHAR(8) NOT NULL
                    CHECK (category IN ('verify','notice','market')),
    usage_date      DATE NOT NULL,
    state           VARCHAR(20) NOT NULL DEFAULT 'reserved'
                    CHECK (state IN (
                      'reserved','committed','release_requested',
                      'released','uncertain'
                    )),
    quota_cost      INTEGER NOT NULL DEFAULT 0 CHECK (quota_cost>=0),
    app_limit       INTEGER NOT NULL DEFAULT 0 CHECK (app_limit>=0),
    dept_limit      INTEGER NOT NULL DEFAULT 0 CHECK (dept_limit>=0),
    release_event_id VARCHAR(192) UNIQUE,
    last_error      VARCHAR(64),
    reserved_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    committed_at    TIMESTAMPTZ,
    release_requested_at TIMESTAMPTZ,
    released_at     TIMESTAMPTZ,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_usage_reservation_subject_kind
      CHECK (subject_kind IN ('api_app','system_effect')),
    CONSTRAINT ck_usage_reservation_system_effect_app
      CHECK (subject_kind <> 'system_effect' OR app_id >= 1),
    CONSTRAINT ck_usage_request_key_no_pii CHECK (
      request_key ~ (
        '^(acceptance[:](v2[:][0-9a-f]{64}[:][0-9]{8}|'
        ||'[0-9]+[:][0-9a-f]{64}[:][0-9]{8}|'
        ||'[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-'
        ||'[89ab][0-9a-f]{3}-[0-9a-f]{12})|'
        ||'legacy[:]batch[:][0-9a-f]{32})$'
      )
    ),
    CONSTRAINT ck_usage_release_event_no_pii CHECK (
      release_event_id IS NULL
      OR release_event_id ~ (
        '^(batch[:][0-9a-f]{32}[:]cancelled|'
        ||'approval[:][1-9][0-9]*[:](rejected|expired)|usage[:]'
        ||'[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-'
        ||'[89ab][0-9a-f]{3}-[0-9a-f]{12}[:]'
        ||'(acceptance-failed|all-filtered|idempotent-reuse|'
        ||'orphan-recovery|uncertain-retry|uncertain-unused))$'
      )
    )
);
-- release_requested 仅排水（等待 outbox apply_release），排除出活跃唯一
-- 空间使同 request_key 可在释放完成前重建预留（v1.6.58）。
CREATE UNIQUE INDEX uk_usage_reservation_active_request
    ON usage_reservation(request_key)
    WHERE state NOT IN ('released','release_requested');
CREATE INDEX idx_usage_reservation_recovery
    ON usage_reservation(updated_at)
    WHERE state IN ('reserved','uncertain','release_requested');
CREATE INDEX idx_usage_reservation_retention
    ON usage_reservation(usage_date,state);

CREATE TABLE usage_chunk_allocation (
    chunk_id BIGINT PRIMARY KEY REFERENCES sms_chunk(id) ON DELETE RESTRICT,
    batch_id BIGINT NOT NULL REFERENCES sms_batch(id) ON DELETE RESTRICT,
    reservation_id UUID REFERENCES usage_reservation(id),
    recipient_count INTEGER NOT NULL CHECK (recipient_count >= 0),
    segment_count INTEGER NOT NULL CHECK (segment_count >= 0),
    request_count INTEGER NOT NULL DEFAULT 0 CHECK (request_count >= 0),
    app_id BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_usage_chunk_allocation_reservation
    ON usage_chunk_allocation(reservation_id)
    WHERE reservation_id IS NOT NULL;
CREATE TABLE usage_chunk_release (
    effect_generation INTEGER CHECK (effect_generation > 0),
    resolution_id BIGINT PRIMARY KEY
      REFERENCES sms_uncertain_resolution(id) ON DELETE RESTRICT,
    chunk_id BIGINT NOT NULL REFERENCES sms_chunk(id) ON DELETE RESTRICT,
    reservation_id UUID,
    recipient_count INTEGER NOT NULL CHECK (recipient_count >= 0),
    segment_count INTEGER NOT NULL CHECK (segment_count >= 0),
    request_count INTEGER NOT NULL CHECK (request_count >= 0),
    release_event_id VARCHAR(80) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_usage_chunk_release_event CHECK (
      release_event_id ~ '^resolution[:][1-9][0-9]*[:]not-accepted$'
    )
);

CREATE TABLE usage_frequency_subject (
    id              UUID PRIMARY KEY,
    projection_hmac CHAR(64) NOT NULL UNIQUE
                    CHECK (projection_hmac ~ '^[0-9a-f]{64}$'),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE usage_frequency_alias (
    subject_id  UUID NOT NULL
                REFERENCES usage_frequency_subject(id) ON DELETE CASCADE,
    key_version SMALLINT NOT NULL CHECK (key_version>0),
    phone_hmac  CHAR(64) NOT NULL UNIQUE
                CHECK (phone_hmac ~ '^[0-9a-f]{64}$'),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY(subject_id,key_version)
);

CREATE TABLE usage_quota_entry (
    reservation_id UUID NOT NULL
                   REFERENCES usage_reservation(id) ON DELETE CASCADE,
    dimension_kind VARCHAR(8) NOT NULL
                   CHECK (dimension_kind IN ('app','dept','volume')),
    dimension_value VARCHAR(160) NOT NULL,
    usage_date     DATE NOT NULL,
    amount         INTEGER NOT NULL CHECK (amount>=0),
    projection_key VARCHAR(256) NOT NULL,
    expires_at     TIMESTAMPTZ NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY(reservation_id,dimension_kind),
    CONSTRAINT ck_usage_quota_projection_key CHECK (
      projection_key ~ '^quota:(app|dept|volume:app):'
    )
);
CREATE INDEX idx_usage_quota_dimension
    ON usage_quota_entry(projection_key,usage_date);

CREATE TABLE usage_frequency_entry (
    reservation_id UUID NOT NULL
                   REFERENCES usage_reservation(id) ON DELETE CASCADE,
    subject_id     UUID NOT NULL
                   REFERENCES usage_frequency_subject(id) ON DELETE RESTRICT,
    app_id         BIGINT,
    category       VARCHAR(8) NOT NULL CHECK (category IN ('verify','market')),
    window_kind    VARCHAR(8) NOT NULL CHECK (window_kind IN ('minute','day')),
    window_key     VARCHAR(16) NOT NULL,
    usage_date     DATE NOT NULL,
    projection_key VARCHAR(256) NOT NULL,
    counted        BOOLEAN NOT NULL,
    expires_at     TIMESTAMPTZ NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY(reservation_id,subject_id,window_kind),
    CONSTRAINT ck_usage_frequency_scope CHECK (
      (category='verify' AND app_id IS NULL)
      OR (category='market' AND app_id IS NOT NULL AND window_kind='day')
    ),
    CONSTRAINT ck_usage_frequency_projection_key CHECK (
      projection_key ~ '^freq:(v|m):[0-9a-f:]+'
    )
);
CREATE INDEX idx_usage_frequency_dimension
    ON usage_frequency_entry(projection_key,usage_date) WHERE counted;
CREATE INDEX idx_usage_frequency_subject_window
    ON usage_frequency_entry(
      subject_id,category,app_id,window_kind,window_key
    ) WHERE counted;

CREATE TABLE usage_projection (
    dimension_key VARCHAR(256) PRIMARY KEY,
    kind          VARCHAR(16) NOT NULL CHECK (kind IN ('quota','frequency')),
    usage_date    DATE NOT NULL,
    window_key    VARCHAR(24) NOT NULL,
    value         BIGINT NOT NULL DEFAULT 0 CHECK (value>=0),
    version       BIGINT NOT NULL DEFAULT nextval('usage_projection_version_seq')
                  CHECK (version>0),
    expires_at    TIMESTAMPTZ NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uk_usage_projection_version UNIQUE (version)
);
CREATE INDEX idx_usage_projection_rebuild
    ON usage_projection(usage_date,expires_at);

CREATE TABLE usage_projection_drift (
    kind                  VARCHAR(16) PRIMARY KEY
                          CHECK (kind IN ('quota','frequency')),
    mismatched_dimensions INTEGER NOT NULL DEFAULT 0
                          CHECK (mismatched_dimensions>=0),
    absolute_delta        BIGINT NOT NULL DEFAULT 0 CHECK (absolute_delta>=0),
    checked_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO usage_projection_drift(kind) VALUES('quota'),('frequency');

ALTER TABLE sms_batch ADD COLUMN usage_reservation_id UUID
    REFERENCES usage_reservation(id) ON DELETE SET NULL;
CREATE UNIQUE INDEX uk_sms_batch_usage_reservation
    ON sms_batch(usage_reservation_id)
    WHERE usage_reservation_id IS NOT NULL;
ALTER TABLE sms_batch ADD COLUMN send_inflight_reservation_id BIGINT
    REFERENCES send_inflight_reservation(id) ON DELETE RESTRICT;
CREATE UNIQUE INDEX uk_sms_batch_send_inflight_reservation
    ON sms_batch(send_inflight_reservation_id)
    WHERE send_inflight_reservation_id IS NOT NULL;

-- ─────────────── 统计 ───────────────
CREATE TABLE stat_daily (
    stat_date   DATE         NOT NULL,
    dim_type    VARCHAR(8)   NOT NULL CHECK (dim_type IN ('app','dept','all')),
    dim_value   VARCHAR(128) NOT NULL DEFAULT '',
    category    VARCHAR(8)   NOT NULL DEFAULT 'all'
                CHECK (category IN ('verify','notice','market','all')),
    test_scope  VARCHAR(8)   NOT NULL DEFAULT 'all',
    total       INTEGER      NOT NULL DEFAULT 0,
    total_segments INTEGER   NOT NULL DEFAULT 0,   -- 计费条汇总(与厂商账单对账)
    delivered   INTEGER      NOT NULL DEFAULT 0,
    failed      INTEGER      NOT NULL DEFAULT 0,
    unknown_cnt INTEGER      NOT NULL DEFAULT 0,
    PRIMARY KEY (stat_date, dim_type, dim_value, category, test_scope),
    CONSTRAINT ck_stat_daily_test_scope CHECK (test_scope IN ('all','test','normal'))
);

-- 晚到回执/人工修复触达的消息归属日脏集；聚合任务在固定近 5 天窗口
-- 之外补算这些日期后删除行（v1.6.58）。
CREATE TABLE stat_dirty_date (
    stat_date  DATE PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 某一上海自然日的 test_scope 分层已在同一事务写完。无消息的日期也必须有标记；
-- 过滤请求遇到没有当前版本标记的日期要返回未就绪，不能把缺层当成 0。
-- 版本 1 表示 all/test/normal。只有 all 的历史行在补算前没有标记。
CREATE TABLE stat_scope_day (
    stat_date            DATE NOT NULL PRIMARY KEY,
    aggregation_version  INTEGER NOT NULL,
    completed_at         TIMESTAMPTZ NOT NULL,
    CONSTRAINT ck_stat_scope_day_version CHECK (aggregation_version >= 1)
);

-- ─────────────── 服务器安全日报 ───────────────
-- payload 只允许 render_security_daily_report.py 契约定义的脱敏 JSON；
-- Resend Key 与收件地址由安全日报管理员页面维护，独立 mailer 只读取同步配置。
-- v1.6.43：日报记录逐条保留；自动路径每天仅一条（部分唯一索引），
-- 手动“立即生成”每次新增记录，历史记录不覆盖。
CREATE TABLE security_daily_report (
    id                BIGSERIAL PRIMARY KEY,
    report_date       DATE NOT NULL,
    period_start      TIMESTAMPTZ NOT NULL,
    period_end        TIMESTAMPTZ NOT NULL,
    status             VARCHAR(16) NOT NULL
                      CHECK (status IN ('normal','attention','high')),
    generation_status  VARCHAR(16) NOT NULL DEFAULT 'unavailable'
                      CHECK (generation_status IN ('pending','ready','failed','unavailable')),
    generation_source  VARCHAR(8)  NOT NULL DEFAULT 'auto'
                      CHECK (generation_source IN ('auto','manual')),
    delivery_status    VARCHAR(16) NOT NULL DEFAULT 'not_sent'
                      CHECK (delivery_status IN ('not_sent','pending','sending','sent','failed','unknown')),
    payload            JSONB,
    generated_at       TIMESTAMPTZ,
    delivered_at       TIMESTAMPTZ,
    recipient_count    SMALLINT NOT NULL DEFAULT 0
                      CHECK (recipient_count BETWEEN 0 AND 3),
    retry_count        SMALLINT NOT NULL DEFAULT 0 CHECK (retry_count >= 0),
    delivery_generation BIGINT NOT NULL DEFAULT 1,
    last_error         VARCHAR(256),
    last_error_at      TIMESTAMPTZ,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_security_daily_period CHECK (period_start < period_end),
    CONSTRAINT ck_security_daily_payload_ready CHECK (
      generation_status <> 'ready' OR payload IS NOT NULL
    ),
    CONSTRAINT ck_security_daily_report_delivery_generation
      CHECK (delivery_generation >= 1)
);
CREATE INDEX idx_security_daily_report_status
    ON security_daily_report(status,report_date DESC);
CREATE INDEX idx_security_daily_report_delivery
    ON security_daily_report(delivery_status,report_date DESC);
CREATE UNIQUE INDEX security_daily_report_report_date_key
    ON security_daily_report(report_date)
    WHERE generation_source='auto';

CREATE TABLE security_daily_delivery_request (
    request_id       UUID PRIMARY KEY,
    report_id        BIGINT NOT NULL
                     REFERENCES security_daily_report(id) ON DELETE RESTRICT,
    report_date      DATE NOT NULL,
    action           VARCHAR(8) NOT NULL CHECK (action IN ('send','retry')),
    state            VARCHAR(8) NOT NULL DEFAULT 'pending'
                     CHECK (state IN ('pending','sent','failed','unknown')),
    dedup_key        VARCHAR(192) NOT NULL UNIQUE,
    requested_by     VARCHAR(64) NOT NULL,
    config_version   BIGINT NOT NULL,
    delivery_generation BIGINT NOT NULL DEFAULT 1,
    recipient_set_digest VARCHAR(64) NOT NULL DEFAULT '',
    requested_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at     TIMESTAMPTZ,
    error            VARCHAR(256),
    CONSTRAINT ck_security_daily_request_config_version CHECK (config_version > 0),
    CONSTRAINT ck_security_daily_request_completion CHECK (
      (state='pending' AND completed_at IS NULL)
      OR (state IN ('sent','failed','unknown') AND completed_at IS NOT NULL)
    ),
    CONSTRAINT ck_security_daily_request_delivery_generation
      CHECK (delivery_generation >= 1),
    CONSTRAINT ck_security_daily_request_recipient_digest
      CHECK (recipient_set_digest = '' OR recipient_set_digest ~ '^[0-9a-f]{64}$')
);
CREATE INDEX idx_security_daily_request_pending
    ON security_daily_delivery_request(state,requested_at)
    WHERE state='pending';
CREATE INDEX idx_security_daily_request_report
    ON security_daily_delivery_request(report_id,requested_at DESC);

CREATE TABLE security_daily_recipient (
    position    SMALLINT PRIMARY KEY CHECK (position BETWEEN 1 AND 3),
    address     VARCHAR(254) NOT NULL CHECK (address <> ''),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX uq_security_daily_recipient_address
    ON security_daily_recipient (lower(address));

-- ─────────────── 系统配置 / 审计 ───────────────
CREATE TABLE sys_config (
    key         VARCHAR(64) PRIMARY KEY,
    value       VARCHAR(512) NOT NULL,
    value_type  VARCHAR(8)  NOT NULL DEFAULT 'str' CHECK (value_type IN ('str','int','bool','json')),
    description VARCHAR(256),
    updated_by  VARCHAR(64),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO sys_config (key, value, value_type, description) VALUES
('local_temporary_password_ttl_hours', '24', 'int', '临时密码有效期(小时)，1–168；仅影响新建和重置'),
('approval_threshold',        '100',   'int',  'Web通知类触发审批的号码数阈值'),
('market_approval_threshold', '50',    'int',  'Web营销类触发审批的号码数阈值(独立)'),
('approval_expire_hours',     '24',    'int',  '审批单过期时长(小时)'),
('market_send_window',        '08:00-21:00', 'str', '营销类发送时间窗,窗外自动转次日窗口起点定时'),
('vendor_batch_size',         '500',   'int',  '单次厂商Send的号码分片大小'),
('vendor_qps',                '5',     'int',  '对厂商的全局调用QPS上限'),
('reserved_realtime_qps',     '2',     'int',  '为realtime队列(验证码/通知)预留的QPS'),
('report_poll_seconds',       '60',    'int',  'GetReport轮询间隔(秒)'),
('reply_poll_seconds',        '300',   'int',  'GetReply轮询间隔(秒)'),
('balance_poll_seconds',      '600',   'int',  'GetBalance巡检间隔(秒)'),
('balance_alert_threshold',   '10000', 'int',  '余额低告警阈值(条)'),
('fail_rate_threshold',       '20',    'int',  '批次失败率告警阈值(%)'),
('fail_rate_min_total',       '50',    'int',  '失败率告警的最小批量'),
('report_timeout_hours',      '48',    'int',  '无报告置unknown的时长(小时)'),
-- v1.6.93 新增
('report_timeout_scan_seconds','60',   'int',  '本地回执超时扫描间隔(秒,重启beat生效)'),
('report_timeout_batch_limit','50',    'int',  '每轮回执超时扫描最多领取批次数'),
('report_timeout_message_limit','200', 'int',  '单批回执超时扫描最多更新消息数'),
('report_timeout_round_seconds','20',  'int',  '回执超时扫描单轮时间预算(秒)'),
('report_timeout_statement_ms','5000', 'int',  '回执超时扫描语句超时(毫秒)'),
('report_timeout_lock_ms',    '1000',  'int',  '回执超时扫描锁等待超时(毫秒)'),
('uncertain_alert_hours',     '24',    'int',  'uncertain分片转人工告警时长(小时)'),
('uncertain_max_lifetime_hours','72',  'int',  'uncertain无证据后进入保守终态的时长(小时)'),
('reconcile_interval_min',    '5',     'int',  '对账任务间隔(分钟)'),
('msg_retention_months',      '12',    'int',  '消息/回复保留月数'),
('audit_retention_months',    '36',    'int',  '审计日志保留月数'),
('raw_log_retention_days',    '90',    'int',  '厂商原始报文保留天数'),
('import_expire_hours',       '24',    'int',  '导入任务与号码包有效期(小时)'),
('export_retention_days',     '7',     'int',  '导出文件保留天数'),
('sensitive_hit_action',      'block', 'str',  '敏感词命中策略: block/audit'),
('key_grace_hours',           '72',    'int',  'APIKey轮换旧Key宽限期(小时)'),
('auth_admission_policy', '{"version":1,"shared_burst":100,"shared_window":200,"shared_refill_ms":1000,"global_burst":8,"global_refill_ms":250,"global_concurrent":4,"source_concurrent":2,"spray_failures":12,"spray_sources":4,"spray_delay_ms":250}', 'json', '登录来源准入阈值；可信出口由部署文件批准'),
('login_fail_limit',          '5',     'int',  '同账号15分钟内失败次数上限'),
('login_lock_minutes',        '15',    'int',  '账号锁定时长(分钟)'),
('login_ip_fail_limit',       '20',    'int',  '同IP5分钟内失败次数上限'),
('login_ip_ban_minutes',      '15',    'int',  'IP封禁时长(分钟)'),
('ad_session_max_age_minutes','480',   'int',  'AD会话完整重新认证时限(分钟,15-10080)'),
('callback_timeout_seconds',  '5',     'int',  '回调HTTP超时(秒)'),
('callback_retry_schedule',   '60,300,900,3600,3600', 'str', '回调重试间隔(秒,逗号分隔)'),
('callback_allow_cidrs',      '10.0.0.0/8,172.16.0.0/12,192.168.0.0/16', 'str', '回调地址内网白名单'),
('alert_wecom_webhook',       '',      'str',  '企业微信机器人Webhook'),
('alert_mail_to',             '',      'str',  '告警邮件收件人,逗号分隔'),
('alert_smtp_host',           'smtp',  'str',  '告警邮件内网relay主机'),
('alert_smtp_port',           '25',    'int',  '告警邮件内网relay端口'),
('alert_mail_from',           'sms-platform@localhost', 'str', '告警邮件发件人'),
-- v1.2 新增
('unsubscribe_suffix',        '回T退订', 'str', '营销退订语'),
('unsubscribe_auto_append',   'true',  'bool', '营销内容缺退订语时自动追加'),
('verify_freq_per_minute',    '1',     'int',  '验证码同号码每分钟条数上限(全局跨应用)'),
('verify_freq_per_day',       '10',    'int',  '验证码同号码每日条数上限(全局跨应用)'),
('market_freq_per_day',       '1',     'int',  '营销同号码同应用每日条数上限'),
('import_max_mb',             '10',    'int',  'Web导入单文件大小上限(MB)'),
('import_max_rows',           '50000', 'int',  'Web导入号码数上限'),
('test_send_max',             '5',     'int',  '测试发送号码数上限'),
-- v1.4 新增
('verify_otp_mask',           'true',  'bool', 'verify类内容入库前对4-8位连续数字等长打码'),
('unmatched_retention_days',  '90',    'int',  '无主报告保留天数(并行迁移期对账)'),
-- v1.5 新增
('anomaly_enabled',           'true',  'bool', '发送量异常检测开关'),
('anomaly_multiplier',        '3',     'int',  '异常倍数阈值(当日量>基线×N)'),
('anomaly_min_total',         '500',   'int',  '异常检测最小绝对量(双条件防小基数误报)'),
('anomaly_scan_minutes',      '60',    'int',  '异常扫描间隔(分钟)'),
('job_history_days',          '30',    'int',  'job_run 任务运行记录保留天数'),
('runtime_event_retention_days','30',  'int',  'worker 租约观测事件明细保留天数'),
-- v1.6.27 新增
('usage_projection_reconcile_seconds','300','int','配额/频控投影漂移巡检间隔(重启beat生效)'),
('usage_ledger_retention_days','90',   'int',  '已过期配额/频控事实账本保留天数'),
-- v1.6.44 新增
('approval_scan_seconds',   '300',   'int',  '审批过期扫描间隔(秒,重启beat生效)'),
('scheduled_scan_seconds',  '60',    'int',  '定时批次扫描间隔(秒,重启beat生效)'),
-- v1.6.39 新增
('security_daily_enabled','false','bool','服务器安全日报生成与手动投递开关'),
('security_daily_recipient_count','0','int','独立 mailer 当前收件人数，仅保存数量'),
('security_daily_resend_configured','false','bool','独立 mailer Resend Key 与收件人配置状态'),
('security_daily_recipient_set_digest','e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855','str','安全日报收件集合不可逆摘要'),
('security_daily_config_version','1','int','安全日报发信配置单调版本'),
('security_daily_config_publish_state','file_committed','str','安全日报配置发布状态'),
('security_daily_config_file_version','1','int','安全日报已发布到 mailer 文件的配置版本'),
('security_daily_config_operation_id','','str','安全日报最近一次配置发布操作标识'),
-- v1.6.40 新增：安全日报配置页允许管理员维护 Resend Key。
('security_daily_resend_api_key','','str','安全日报 Resend API Key（管理员配置页）'),
-- v1.6.77 新增
('api_key_unclassified_algorithms','','str','未分类历史 API Key 摘要允许的候选算法，逗号分隔；空则不得验证未分类行');

-- v1.6.49：API 只持公钥封装，只有 callback worker 持私钥解封。
ALTER TABLE sys_config ADD CONSTRAINT ck_sys_config_wecom_ciphertext
CHECK (
  key<>'alert_wecom_webhook'
  OR btrim(value)=''
  OR value LIKE 'sealed:v1:%'
);

-- v1.6.83 / v1.6.88：AD 会话策略权威行。revision 只在管理员配置事务内递增；
-- min_accepted_policy_revision 只升不降，用于作废修复前错误签发世代。
CREATE TABLE auth_session_policy (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    revision BIGINT NOT NULL CHECK (revision >= 1),
    ad_session_max_age_minutes INTEGER NOT NULL
        CHECK (ad_session_max_age_minutes BETWEEN 15 AND 10080),
    min_accepted_policy_revision BIGINT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_by VARCHAR(64),
    CONSTRAINT ck_auth_session_policy_min_accepted
        CHECK (min_accepted_policy_revision >= 1
           AND min_accepted_policy_revision <= revision)
);
INSERT INTO auth_session_policy (
    id, revision, ad_session_max_age_minutes, min_accepted_policy_revision
)
SELECT 1, 1, CAST(value AS INTEGER), 1
FROM sys_config
WHERE key = 'ad_session_max_age_minutes';

-- v1.6.46：两类 reusable notification credential 不再随 sys_config 全表权限横向暴露。
ALTER TABLE sys_config ENABLE ROW LEVEL SECURITY;
CREATE POLICY sys_config_accept_all ON sys_config
    FOR ALL TO sms_accept USING (true) WITH CHECK (true);
CREATE POLICY sys_config_callback_select ON sys_config
    FOR SELECT TO sms_callback
    USING (key <> 'security_daily_resend_api_key');
CREATE POLICY sys_config_nonsecret_select ON sys_config
    FOR SELECT TO sms_auth, sms_send, sms_export, sms_scheduler
    USING (key NOT IN ('alert_wecom_webhook','security_daily_resend_api_key'));

CREATE FUNCTION alert_channel_availability()
RETURNS TABLE(wecom_configured boolean, smtp_configured boolean)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
  SELECT
    EXISTS(
      SELECT 1 FROM public.sys_config
      WHERE key='alert_wecom_webhook' AND btrim(value)<>''
    ),
    EXISTS(
      SELECT 1 FROM public.sys_config
      WHERE key='alert_mail_to' AND btrim(value)<>''
    )
$$;
REVOKE ALL ON FUNCTION alert_channel_availability() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION alert_channel_availability() TO
    sms_auth, sms_accept, sms_send, sms_callback, sms_export, sms_scheduler;

CREATE TABLE audit_log (
    id          BIGSERIAL PRIMARY KEY,
    correlation_id UUID NOT NULL DEFAULT COALESCE(
                NULLIF(current_setting('sms.correlation_id', TRUE),'')::uuid,
                gen_random_uuid()
              ),
    actor       VARCHAR(64)  NOT NULL,
    actor_subject_kind VARCHAR(16) NOT NULL DEFAULT 'legacy_unknown'
                CHECK (actor_subject_kind IN ('human','api_app','system','legacy_unknown')),
    actor_account_id BIGINT REFERENCES user_account(id) ON DELETE RESTRICT,
    actor_identity_id BIGINT,
    actor_app_id BIGINT REFERENCES app(id) ON DELETE RESTRICT,
    role        VARCHAR(16),
    ip          INET,
    action      VARCHAR(48)  NOT NULL,
    object_type VARCHAR(32),
    object_id   VARCHAR(64),
    before_val  JSONB,      -- 禁止任何手机号（明文/密文/HMAC）列表
    after_val   JSONB,      -- 只允许号码数量与batch_no引用
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT fk_audit_actor_identity
      FOREIGN KEY (actor_identity_id,actor_account_id)
      REFERENCES auth_identity(id,account_id) ON DELETE RESTRICT,
    CONSTRAINT ck_audit_actor_subject CHECK (
      (
        actor_subject_kind='human'
        AND actor_account_id IS NOT NULL
        AND actor_app_id IS NULL
      )
      OR (
        actor_subject_kind='api_app'
        AND actor_account_id IS NULL
        AND actor_identity_id IS NULL
        AND actor_app_id IS NOT NULL
      )
      OR (
        actor_subject_kind IN ('system','legacy_unknown')
        AND actor_account_id IS NULL
        AND actor_identity_id IS NULL
        AND actor_app_id IS NULL
      )
    ),
    CONSTRAINT ck_audit_payload_shape CHECK (
      CASE WHEN before_val IS NULL THEN TRUE
        WHEN jsonb_typeof(before_val) <> 'object' THEN FALSE
        WHEN NOT (before_val ? 'batch_no') THEN TRUE
        WHEN before_val->'batch_no' = 'null'::jsonb THEN TRUE
        ELSE COALESCE(jsonb_typeof(before_val->'batch_no') = 'string'
          AND (before_val->>'batch_no') ~ '^[0-9a-f]{32}$', FALSE) END
      AND
      CASE WHEN after_val IS NULL THEN TRUE
        WHEN jsonb_typeof(after_val) <> 'object' THEN FALSE
        WHEN NOT (after_val ? 'batch_no') THEN TRUE
        WHEN after_val->'batch_no' = 'null'::jsonb THEN TRUE
        ELSE COALESCE(jsonb_typeof(after_val->'batch_no') = 'string'
          AND (after_val->>'batch_no') ~ '^[0-9a-f]{32}$', FALSE) END
    ),
    CONSTRAINT ck_audit_payload_no_pii CHECK (
      (COALESCE((before_val - 'batch_no')::text,'') ||
       COALESCE((after_val - 'batch_no')::text,''))
        !~ '(^|[^0-9])1[0-9]{10}([^0-9]|$)'
      AND (COALESCE(before_val::text,'') || COALESCE(after_val::text,''))
        !~* '"(phones?|mobiles?|phone_enc|phone_hmac|phone_list|mobile_list|'
             '[^"]*_(enc|hmac)|[^"]*token[^"]*|[^"]*secret[^"]*|'
             '[^"]*password[^"]*|body|request|request_body|content|'
             'ciphertext|encrypted(_list)?)"[[:space:]]*:'
    )
);
-- 历史导出曾合法写入 batch_no:null；只保留既存证据，新写入严格拒绝。
CREATE OR REPLACE FUNCTION enforce_new_audit_payload_shape()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (NEW.before_val ? 'batch_no' AND NEW.before_val->'batch_no' = 'null'::jsonb)
     OR (NEW.after_val ? 'batch_no' AND NEW.after_val->'batch_no' = 'null'::jsonb) THEN
    RAISE EXCEPTION 'invalid audit batch reference'
      USING ERRCODE = '23514', CONSTRAINT = 'ck_audit_payload_shape';
  END IF;
  RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION enforce_new_audit_payload_shape() FROM PUBLIC;
CREATE TRIGGER trg_audit_payload_shape
BEFORE INSERT OR UPDATE ON audit_log
FOR EACH ROW EXECUTE FUNCTION enforce_new_audit_payload_shape();

CREATE INDEX idx_audit_actor  ON audit_log(actor, created_at);
CREATE INDEX idx_audit_actor_account ON audit_log(actor_account_id, created_at DESC);
CREATE INDEX idx_audit_correlation ON audit_log(correlation_id, created_at DESC);
CREATE INDEX idx_audit_action ON audit_log(action, created_at);
CREATE INDEX idx_audit_time   ON audit_log(created_at);
CREATE UNIQUE INDEX idx_audit_raw_replay_system_epoch
    ON audit_log (object_id, ((after_val->>'lease_epoch')))
    WHERE action = 'raw_replay'
      AND actor_subject_kind = 'system'
      AND object_type = 'raw_vendor_log';
CREATE UNIQUE INDEX idx_audit_auth_security_transition
    ON audit_log(action, object_id)
    WHERE action IN ('auth_account_locked','auth_ip_banned');

CREATE TABLE auth_transition_dead_letter (
    id              BIGSERIAL PRIMARY KEY,
    transition_hmac VARCHAR(64) NOT NULL,
    reason          VARCHAR(32) NOT NULL,
    field_class     VARCHAR(32) NOT NULL,
    discovered_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    build_version   VARCHAR(64) NOT NULL,
    CONSTRAINT ck_auth_transition_dl_reason CHECK (reason IN (
        'missing_hash','incomplete_envelope','id_mismatch'
    )),
    CONSTRAINT ck_auth_transition_dl_hmac CHECK (transition_hmac ~ '^[0-9a-f]{64}$'),
    CONSTRAINT uq_auth_transition_dl_hmac UNIQUE (transition_hmac)
);

-- 仅 sms_owner 可读；业务角色只提交绑定 txid/session_user 的 HMAC，不能读取 key。
CREATE TABLE audit_context_signing_key (
    key_kind text PRIMARY KEY CHECK (key_kind IN (
      'principal','system:api','system:realtime','system:bulk',
      'legacy-system-disabled'
    )),
    key_material bytea NOT NULL CHECK (octet_length(key_material)=32),
    updated_at timestamptz NOT NULL DEFAULT now()
);
REVOKE ALL ON audit_context_signing_key FROM PUBLIC;

CREATE OR REPLACE FUNCTION enforce_live_audit_principal()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
DECLARE
  context_kind text := NULLIF(current_setting('sms.audit_subject_kind', TRUE),'');
  context_actor text := NULLIF(current_setting('sms.audit_actor_name', TRUE),'');
  context_account bigint := NULLIF(
    current_setting('sms.audit_account_id', TRUE),''
  )::bigint;
  context_identity bigint := NULLIF(
    current_setting('sms.audit_identity_id', TRUE),''
  )::bigint;
  context_app bigint := NULLIF(current_setting('sms.audit_app_id', TRUE),'')::bigint;
  context_correlation text := NULLIF(
    current_setting('sms.correlation_id', TRUE),''
  );
  context_signature text := NULLIF(
    current_setting('sms.audit_context_signature', TRUE),''
  );
  context_action text := NULLIF(current_setting('sms.audit_action', TRUE),'');
  context_domain text := NULLIF(
    current_setting('sms.audit_producer_domain', TRUE),''
  );
  audit_key bytea;
  expected_signature text;
  signature_payload text;
  stable_context boolean := FALSE;
  system_allowed boolean := FALSE;
BEGIN
  stable_context := (
    context_actor IS NOT NULL
    AND context_correlation IS NOT NULL
    AND (
      (context_kind='human' AND context_account IS NOT NULL
       AND context_identity IS NOT NULL AND context_app IS NULL)
      OR
      (context_kind='api_app' AND context_account IS NULL
       AND context_identity IS NULL AND context_app IS NOT NULL)
    )
  );

  IF stable_context THEN
    IF session_user<>'sms_owner' THEN
      SELECT key_material INTO audit_key
      FROM public.audit_context_signing_key WHERE key_kind='principal';
      IF audit_key IS NULL THEN
        RAISE EXCEPTION 'audit context signing key is unavailable'
          USING ERRCODE='23514';
      END IF;
      signature_payload := concat_ws(E'\n',
        'v2',txid_current()::text,
        encode(convert_to(session_user,'UTF8'),'hex'),
        encode(convert_to(context_correlation,'UTF8'),'hex'),
        encode(convert_to(context_kind,'UTF8'),'hex'),
        encode(convert_to(context_actor,'UTF8'),'hex'),
        coalesce(context_account::text,''),
        coalesce(context_identity::text,''),
        coalesce(context_app::text,'')
      );
      expected_signature := encode(
        public.hmac(convert_to(signature_payload,'UTF8'),audit_key,'sha256'),
        'hex'
      );
      IF context_signature IS NULL
         OR length(context_signature)<>64
         OR context_signature IS DISTINCT FROM expected_signature
      THEN
        RAISE EXCEPTION 'audit context signature is invalid'
          USING ERRCODE='23514';
      END IF;
    END IF;
    IF NEW.actor_subject_kind<>'legacy_unknown'
       AND (
         NEW.actor_subject_kind IS DISTINCT FROM context_kind
         OR NEW.actor IS DISTINCT FROM context_actor
         OR NEW.actor_account_id IS DISTINCT FROM context_account
         OR NEW.actor_identity_id IS DISTINCT FROM context_identity
         OR NEW.actor_app_id IS DISTINCT FROM context_app
       )
    THEN
      RAISE EXCEPTION 'audit subject does not match authenticated context'
        USING ERRCODE='23514';
    END IF;
    NEW.correlation_id := context_correlation::uuid;
    NEW.actor_subject_kind := context_kind;
    NEW.actor := context_actor;
    NEW.actor_account_id := context_account;
    NEW.actor_identity_id := context_identity;
    NEW.actor_app_id := context_app;
    RETURN NEW;
  END IF;

  IF NEW.actor_subject_kind IN ('human','api_app','legacy_unknown') THEN
    RAISE EXCEPTION 'live audit event has no authenticated actor context'
      USING ERRCODE='23514';
  END IF;

  IF NEW.actor_subject_kind='system' THEN
    IF NEW.actor_account_id IS NOT NULL OR NEW.actor_identity_id IS NOT NULL
       OR NEW.actor_app_id IS NOT NULL
    THEN
      RAISE EXCEPTION 'system audit event cannot name a stable user or app'
        USING ERRCODE='23514';
    END IF;

    IF context_kind IS DISTINCT FROM 'system'
       OR context_actor IS DISTINCT FROM NEW.actor
       OR context_action IS DISTINCT FROM NEW.action
       OR context_domain NOT IN ('api','realtime','bulk')
       OR context_correlation IS NULL
    THEN
      RAISE EXCEPTION 'system audit event has no authenticated producer context'
        USING ERRCODE='23514';
    END IF;

    IF session_user<>'sms_owner' THEN
      SELECT key_material INTO audit_key
      FROM public.audit_context_signing_key
      WHERE key_kind='system:' || context_domain;
      IF audit_key IS NULL THEN
        RAISE EXCEPTION 'system audit signing key is unavailable'
          USING ERRCODE='23514';
      END IF;
      signature_payload := concat_ws(E'\n',
        'system-v2',txid_current()::text,
        encode(convert_to(session_user,'UTF8'),'hex'),
        encode(convert_to(context_correlation,'UTF8'),'hex'),
        encode(convert_to(context_domain,'UTF8'),'hex'),
        encode(convert_to(context_actor,'UTF8'),'hex'),
        encode(convert_to(context_action,'UTF8'),'hex')
      );
      expected_signature := encode(
        public.hmac(convert_to(signature_payload,'UTF8'),audit_key,'sha256'),
        'hex'
      );
      IF context_signature IS NULL
         OR length(context_signature)<>64
         OR context_signature IS DISTINCT FROM expected_signature
      THEN
        RAISE EXCEPTION 'system audit context signature is invalid'
          USING ERRCODE='23514';
      END IF;
    END IF;

    system_allowed := session_user='sms_owner'
      OR (context_domain='api' AND (
          (session_user='sms_auth' AND NEW.actor='auth-system'
           AND NEW.action IN (
             'account_source_conflict','auth_account_locked','auth_ip_banned'))
          OR (session_user='sms_accept' AND (
            (NEW.actor='security-report-collector' AND NEW.action IN (
              'security_daily_generated','security_daily_generation_unavailable'))
            OR (NEW.actor='security-report-mailer'
                AND NEW.action='security_daily_delivery_result')
            OR (NEW.actor='security-daily-config'
                AND NEW.action='security_daily_config_update')
            OR (NEW.actor IN (
                  'system:usage-projection','system:usage-projection-auto',
                  'operator:usage-projection-cli')
                AND NEW.action='usage_projection_rebuild')))))
      OR (context_domain='realtime' AND session_user='sms_send' AND (
          (NEW.action='sensitive_hit' AND NEW.object_type='sms_uncertain_resolution'
           AND NEW.actor ~ '^system_resend:[1-9][0-9]*$'
           AND jsonb_typeof(NEW.after_val->'hit_count')='number'
           AND EXISTS (
             SELECT 1 FROM sms_uncertain_resolution r
             JOIN sms_chunk c ON c.id=r.chunk_id AND c.batch_id=r.batch_id
             JOIN sms_batch b ON b.id=r.batch_id
             JOIN user_account proposer ON proposer.id=r.proposer_account_id
             JOIN user_account confirmer ON confirmer.id=r.confirmer_account_id
             WHERE NEW.actor='system_resend:' || r.id::text
               AND NEW.object_id=r.id::text
               AND NEW.after_val->>'effect_generation'=r.effect_generation::text
               AND r.action='resend_new_batch'
               AND r.state IN ('approved','effect_pending','applying','retryable_effect_error')
               AND r.proposer_account_id<>r.confirmer_account_id
               AND proposer.status=1 AND proposer.role='admin'
               AND confirmer.status=1 AND confirmer.role='admin'
               AND c.status='unknown_terminal'
               AND b.channel=r.source_channel AND b.category=r.source_category
               AND b.dept=r.source_dept
               AND b.app_id IS NOT DISTINCT FROM r.source_app_id
           ))
          OR
          (NEW.action='message_send' AND NEW.object_type='batch'
           AND NEW.actor ~ '^system_resend:[1-9][0-9]*$'
           AND NEW.after_val @> '{"uncertain_resend": true}'::jsonb
           AND EXISTS (
             SELECT 1 FROM sms_uncertain_resolution r
             JOIN sms_uncertain_child uc ON uc.resolution_id=r.id
             JOIN sms_batch child ON child.id=uc.child_batch_id
             WHERE NEW.actor='system_resend:' || r.id::text
               AND NEW.object_id=trim(child.batch_no)
               AND uc.provenance_verified AND r.child_batch_id=child.id
               AND uc.generation=r.effect_generation
               AND NEW.after_val->>'effect_generation'=r.effect_generation::text
               AND r.action='resend_new_batch'
               AND r.state IN ('approved','effect_pending','applying','retryable_effect_error')
               AND r.proposer_account_id<>r.confirmer_account_id
           ))
          OR
          (NEW.actor='vendor-state-sync'
           AND NEW.action IN ('template_sync','sign_sync','sign_adopt'))
          OR (NEW.actor='system-reconcile' AND NEW.action='raw_replay')
          OR (NEW.actor IN ('system:usage-projection','system:usage-projection-auto')
              AND NEW.action='usage_projection_rebuild')
          OR (NEW.actor='dispatch-blacklist' AND NEW.action='dispatch_excluded')))
      OR (context_domain='bulk' AND session_user='sms_send' AND (
          (NEW.actor='security-report-collector' AND NEW.action IN (
            'security_daily_generated','security_daily_generation_unavailable'))
          OR (NEW.actor='import-parser' AND NEW.action='message_import')
          OR (NEW.actor='security-report-scheduler'
              AND NEW.action IN ('security_daily_send','security_daily_retry'))
          OR (NEW.actor='security-report-mailer'
              AND NEW.action='security_daily_delivery_result')
          OR (NEW.actor IN ('system:usage-projection','system:usage-projection-auto')
              AND NEW.action='usage_projection_rebuild')
          OR (NEW.actor='dispatch-blacklist' AND NEW.action='dispatch_excluded')));

    IF NOT system_allowed THEN
      RAISE EXCEPTION 'system audit producer/action is not authorized for database role'
        USING ERRCODE='23514';
    END IF;
    NEW.correlation_id := context_correlation::uuid;
    RETURN NEW;
  END IF;

  RAISE EXCEPTION 'unsupported live audit subject kind'
    USING ERRCODE='23514';
END
$$;
REVOKE ALL ON FUNCTION enforce_live_audit_principal() FROM PUBLIC;
CREATE TRIGGER trg_audit_require_live_principal
BEFORE INSERT ON audit_log
FOR EACH ROW EXECUTE FUNCTION enforce_live_audit_principal();

-- v1.6.41：日报采集器不获得审计主表访问权；只读视图只暴露非载荷列，
-- 且仅对生成日报的 sms_send 角色授 SELECT。
CREATE VIEW security_daily_audit_evidence AS
SELECT created_at, actor, actor_subject_kind, role, ip, action, object_type, object_id
FROM audit_log;
GRANT SELECT ON security_daily_audit_evidence TO sms_send;
GRANT SELECT ON security_daily_audit_evidence TO sms_accept;

-- v1.6.96：历史 uncertain child 核验只读内部创建证据，不开放审计正文。
CREATE VIEW uncertain_resend_creation_evidence AS
SELECT actor, object_id
FROM audit_log
WHERE action='message_send' AND object_type='batch'
  AND actor_subject_kind='system' AND after_val @> '{"uncertain_resend": true}'::jsonb;
GRANT SELECT ON uncertain_resend_creation_evidence TO sms_send;

-- ─────────────── 导出任务 ───────────────
CREATE TABLE export_task (
    id          BIGSERIAL PRIMARY KEY,
    public_id   UUID NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    creator     VARCHAR(64) NOT NULL,                 -- 仅展示/兼容，不参与授权
    creator_account_id BIGINT REFERENCES user_account(id) ON DELETE RESTRICT,
    creator_identity_id BIGINT,
    scope_dept  VARCHAR(128),                         -- NULL仅表示已确认的管理员全局范围
    scope_resolved BOOLEAN NOT NULL DEFAULT FALSE,    -- 历史范围不明时禁止读取/下载
    filters     JSONB       NOT NULL,                  -- 规范化过滤条件；phone仅存phone_hmac，禁明文
    decrypted   BOOLEAN     NOT NULL DEFAULT FALSE,  -- 是否含明文手机号(审计关注)
    status      VARCHAR(10) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','running','done','failed')),
    file_path   VARCHAR(256),                         -- AES-GCM密文文件；下载时流式解密
    row_count   INTEGER,
    started_at  TIMESTAMPTZ,                          -- 兼容/观测；不再用作 fencing token
    lease_id    UUID,
    lease_expires_at TIMESTAMPTZ,
    takeover_count INTEGER NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    CONSTRAINT chk_export_lease_pair CHECK (
      (lease_id IS NULL AND lease_expires_at IS NULL)
      OR (lease_id IS NOT NULL AND lease_expires_at IS NOT NULL)
    ),
    CONSTRAINT chk_export_lease_state CHECK (
      lease_id IS NULL OR status='running'
    ),
    CONSTRAINT chk_export_takeover_count CHECK (
      takeover_count>=0
    ),
    CONSTRAINT fk_export_creator_identity
      FOREIGN KEY (creator_identity_id,creator_account_id)
      REFERENCES auth_identity(id,account_id) ON DELETE RESTRICT
);
CREATE INDEX idx_export_creator_account
    ON export_task(creator_account_id, created_at DESC);
CREATE INDEX idx_export_lease_expiry
    ON export_task(lease_expires_at,id) WHERE lease_id IS NOT NULL;

-- ─────────────── 运行态最小权限 ───────────────
-- 七个 NOINHERIT 登录角色由 provision-db-roles 在迁移前创建/轮换密码；
-- sms_owner 保持唯一对象所有权，运行身份永不获得 DDL、TRUNCATE 或角色管理能力。
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO
    sms_auth, sms_accept, sms_send, sms_callback,
    sms_export, sms_scheduler, sms_metrics;

-- Web 账号、Provider、登录防护与权威会话。
GRANT SELECT ON
    user_account, auth_provider, auth_identity, local_credential,
    external_role_mapping, password_change_token, sys_config, app
TO sms_auth;
GRANT UPDATE (
    api_key_hash, api_key_hash_version, api_key_hash_algorithm,
    api_key_hash_migrated_at, api_key_prev_hash, api_key_prev_hash_version,
    api_key_prev_hash_algorithm, api_key_prev_hash_migrated_at
) ON app TO sms_auth;
GRANT INSERT, UPDATE ON
    user_account, auth_provider, auth_identity, local_credential,
    password_change_token
TO sms_auth;
GRANT INSERT, UPDATE, DELETE ON external_role_mapping TO sms_auth;
GRANT INSERT ON audit_log TO sms_auth;
GRANT INSERT ON auth_transition_dead_letter TO sms_auth;
GRANT USAGE, SELECT ON SEQUENCE
    user_account_id_seq, auth_provider_id_seq, auth_identity_id_seq,
    external_role_mapping_id_seq, password_change_token_id_seq, audit_log_id_seq,
    auth_transition_dead_letter_id_seq
TO sms_auth;

CREATE TABLE IF NOT EXISTS alembic_version (
    version_num VARCHAR(64) NOT NULL
        CONSTRAINT alembic_version_pkc PRIMARY KEY
);
ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(64);

-- API 消息受理、管理页面与运行控制；账号表写入仍只属于 sms_auth。
GRANT SELECT ON
    app, dept_quota, sms_batch, sms_resend_action, idempotency_record, idempotency_claim,
    sms_chunk, sms_message,
    sms_reply, raw_vendor_log, report_event, report_event_projection, reply_event,
    unmatched_report, job_run, import_task, import_phone, approval, sms_template,
    sms_sign, blacklist, blacklist_hmac_alias, sensitive_word, callback_report_event, callback_task,
    callback_batch_event, callback_authority_lease,
    worker_lease_event, balance_snapshot, alert_log, outbox_event,
    usage_reservation, usage_frequency_subject, usage_frequency_alias,
    usage_quota_entry, usage_frequency_entry, usage_projection,
    usage_projection_drift, stat_daily, sys_config, audit_log, export_task,
    security_daily_report, security_daily_delivery_request,
    security_daily_recipient,
    alembic_version,
    sms_uncertain_resolution, sms_uncertain_child,
    usage_chunk_allocation, usage_chunk_release,
    send_inflight_balance, send_inflight_reservation,
    send_inflight_reconcile_fact,
    send_admission_state, send_runtime_heartbeat,
    auth_session_policy
TO sms_accept;
GRANT INSERT, UPDATE, DELETE ON
    app, dept_quota, sms_batch, idempotency_record, idempotency_claim, sms_message,
    import_task, import_phone, approval, sms_template, sms_sign, blacklist,
    blacklist_hmac_alias,
    sensitive_word, usage_reservation, usage_frequency_subject,
    usage_frequency_alias, usage_quota_entry, usage_frequency_entry,
    usage_projection, usage_projection_drift, sys_config
TO sms_accept;
GRANT INSERT, UPDATE ON
    sms_uncertain_resolution, sms_uncertain_child,
    usage_chunk_allocation, usage_chunk_release,
    send_inflight_balance, send_inflight_reservation,
    send_inflight_reconcile_fact,
    send_admission_state, send_runtime_heartbeat,
    auth_session_policy
TO sms_accept;
GRANT INSERT ON sms_resend_action TO sms_accept;
GRANT SELECT ON sms_dispatch_exclusion TO sms_accept;
GRANT SELECT ON blacklist_policy_generation TO sms_accept;
GRANT EXECUTE ON FUNCTION bump_blacklist_policy_generation() TO sms_accept;
GRANT SELECT, INSERT, UPDATE ON sms_resend_supplement, sms_resend_supplement_member
    TO sms_accept;
GRANT SELECT, INSERT ON stat_dirty_date TO sms_accept;
GRANT SELECT ON stat_scope_day TO sms_accept;
GRANT INSERT, UPDATE ON
    security_daily_report, security_daily_delivery_request TO sms_accept;
GRANT SELECT, INSERT, DELETE, UPDATE ON security_daily_recipient TO sms_accept;
GRANT INSERT ON callback_task, alert_log TO sms_accept;
GRANT INSERT ON callback_batch_event TO sms_accept;
GRANT DELETE ON callback_authority_lease TO sms_accept;
GRANT INSERT, UPDATE ON
    outbox_event
TO sms_accept;
GRANT SELECT, INSERT ON audit_log TO sms_accept;
GRANT UPDATE (
    parse_state, replay_eligibility, error, processed, replay_attempts,
    processing_started_at, processing_lease_id, processing_lease_epoch,
    processing_lease_expires_at
) ON raw_vendor_log TO sms_accept;
-- 0129：人工 RAW 重放只补现有语句已经写入的列。事件事实没有 UPDATE/DELETE。
-- 匹配报告子查询只读 sms_vendor_attempt 的 vendor_id、chunk_id、outcome。
GRANT UPDATE (custom_ids, item_count) ON raw_vendor_log TO sms_accept;
GRANT UPDATE (late_evidence_at) ON sms_chunk TO sms_accept;
GRANT INSERT (
    event_key, raw_id, vendor_task_id, custom_id,
    phone_enc, phone_hmac, phone_mask, key_version,
    report_status, message_status, report_desc, report_time
) ON report_event TO sms_accept;
GRANT INSERT (
    event_key, batch_id, message_id, message_created_at, projection_changed
) ON report_event_projection TO sms_accept;
GRANT UPDATE (projection_changed) ON report_event_projection TO sms_accept;
GRANT INSERT (
    event_key, event_key_version, raw_id, vendor_task_id, custom_id,
    phone_enc, phone_hmac, phone_mask, key_version,
    ext_code, content, content_enc, is_optout, reply_time
) ON reply_event TO sms_accept;
GRANT INSERT (
    event_key, vendor_task_id, batch_id,
    phone_enc, phone_hmac, phone_mask, key_version,
    ext_code, content, reply_time
) ON sms_reply TO sms_accept;
GRANT INSERT (
    event_key, vendor_task_id, custom_id,
    phone_enc, phone_hmac, phone_mask,
    key_version, report_status, report_desc, report_time
) ON unmatched_report TO sms_accept;
GRANT INSERT (
    event_key, batch_id, message_id, message_created_at,
    message_status, report_desc, report_time
) ON callback_report_event TO sms_accept;
GRANT UPDATE (message_ids, message_times, event_keys)
ON callback_task TO sms_accept;
GRANT USAGE, SELECT ON SEQUENCE
    sms_reply_id_seq, unmatched_report_id_seq
TO sms_accept;
GRANT SELECT (vendor_id, chunk_id, outcome) ON sms_vendor_attempt TO sms_accept;
GRANT INSERT ON worker_lease_event TO sms_accept;
GRANT USAGE, SELECT ON SEQUENCE worker_lease_event_id_seq TO sms_accept;
GRANT USAGE, SELECT ON SEQUENCE
    app_id_seq, sms_batch_id_seq, idempotency_record_id_seq,
    idempotency_claim_id_seq,
    sms_message_id_seq, import_task_id_seq,
    import_phone_id_seq, approval_id_seq, sms_template_id_seq, sms_sign_id_seq,
    sensitive_word_id_seq, audit_log_id_seq,
    callback_task_id_seq, callback_batch_event_id_seq, alert_log_id_seq,
    usage_projection_version_seq, security_daily_report_id_seq,
    sms_uncertain_resolution_id_seq, send_inflight_reservation_id_seq,
    send_inflight_reconcile_fact_id_seq
TO sms_accept;

CREATE VIEW uncertain_resend_approval_applicant AS
SELECT r.id AS resolution_id,r.effect_generation,
       a.actor_account_id AS account_id,a.actor_identity_id AS identity_id,
       a.actor AS login_name
FROM sms_uncertain_resolution r
JOIN audit_log a ON a.object_id=r.id::text
  AND a.object_type='sms_uncertain_resolution'
  AND a.action='uncertain_resolve_confirm' AND a.actor_subject_kind='human'
  AND a.actor_account_id=r.confirmer_account_id
  AND a.actor_identity_id IS NOT NULL
  AND a.after_val->>'generation'=r.effect_generation::text;
REVOKE ALL ON uncertain_resend_approval_applicant FROM PUBLIC;
GRANT SELECT ON uncertain_resend_approval_applicant TO sms_send;

-- 发送、拉取、对账、统计与业务 worker。
GRANT SELECT ON
    user_account, dept_quota, sms_batch, idempotency_record, sms_chunk, sms_message,
    sms_reply, raw_vendor_log, report_event, report_event_projection, reply_event,
    unmatched_report, job_run, import_task, import_phone, approval, sms_template, sms_sign, blacklist,
    blacklist_hmac_alias,
    sensitive_word, callback_report_event, callback_task, callback_batch_event,
    worker_lease_event,
    balance_snapshot, alert_log, outbox_event, usage_reservation,
    usage_frequency_subject, usage_frequency_alias, usage_quota_entry,
    usage_frequency_entry, usage_projection, usage_projection_drift, stat_daily,
    sys_config, security_daily_report, security_daily_delivery_request,
    security_daily_recipient,
    sms_uncertain_resolution, sms_uncertain_child, sms_vendor_attempt,
    usage_chunk_allocation, usage_chunk_release,
    send_inflight_balance, send_inflight_reservation,
    send_inflight_reconcile_fact,
    send_admission_state, send_runtime_heartbeat
TO sms_send;
GRANT SELECT (id,name,dept,allowed_categories,default_sign,daily_quota,rate_limit_per_min,recipient_limit_per_min,segment_limit_per_min,max_in_flight_chunks,allow_market_api_bulk,blacklist_check,freq_override,allowed_ips,ip_allowlist_exempt_until,unlimited_quota_exempt_until,admission_exempt_note,usage_subject_kind,callback_url,callback_secret_enc,callback_report_enabled,status,created_by,created_at,updated_at) ON app TO sms_send;
GRANT UPDATE (vendor_template_id,vendor_state,vendor_reject_reason,updated_at)
ON sms_template TO sms_send;
GRANT UPDATE (vendor_sign_id,vendor_state,vendor_reject_reason)
ON sms_sign TO sms_send;
GRANT INSERT, UPDATE, DELETE ON
    sms_batch, sms_chunk, sms_message, sms_reply, raw_vendor_log,
    unmatched_report, job_run, approval, balance_snapshot, alert_log,
    outbox_event, usage_reservation, usage_frequency_subject,
    usage_frequency_alias, usage_quota_entry, usage_frequency_entry,
    usage_projection, usage_projection_drift, stat_daily,
    sms_uncertain_resolution, sms_uncertain_child,
    usage_chunk_allocation, usage_chunk_release,
    send_inflight_balance, send_inflight_reservation,
    send_inflight_reconcile_fact,
    send_admission_state, send_runtime_heartbeat
TO sms_send;
GRANT INSERT, UPDATE ON security_daily_report TO sms_send;
GRANT SELECT, INSERT, UPDATE ON security_daily_delivery_request TO sms_send;
GRANT UPDATE, DELETE ON import_task TO sms_send;
GRANT INSERT, DELETE ON import_phone TO sms_send;
GRANT DELETE ON idempotency_record TO sms_send;
-- 内部 uncertain effect 的受理、续租与完成 CAS；不授予 Claim 删除权限。
GRANT SELECT, INSERT, UPDATE ON idempotency_claim TO sms_send;
GRANT INSERT ON idempotency_record TO sms_send;
GRANT USAGE, SELECT ON SEQUENCE idempotency_claim_id_seq, idempotency_record_id_seq TO sms_send;
GRANT SELECT, INSERT, DELETE ON stat_dirty_date TO sms_send;
GRANT SELECT, INSERT, UPDATE ON stat_scope_day TO sms_send;
GRANT INSERT ON
    report_event, reply_event, worker_lease_event, audit_log
TO sms_send;
GRANT INSERT, DELETE ON callback_report_event TO sms_send;
GRANT INSERT, UPDATE, DELETE ON callback_task TO sms_send;
GRANT INSERT, DELETE ON callback_batch_event TO sms_send;
GRANT SELECT, INSERT ON sms_dispatch_exclusion TO sms_send;
GRANT SELECT ON blacklist_policy_generation TO sms_send;
GRANT EXECUTE ON FUNCTION bump_blacklist_policy_generation() TO sms_send;
GRANT INSERT, UPDATE ON
    report_event_projection, sms_vendor_attempt
TO sms_send;
GRANT USAGE, SELECT ON SEQUENCE
    sms_batch_id_seq, sms_chunk_id_seq, sms_message_id_seq, sms_reply_id_seq,
    raw_vendor_log_id_seq, unmatched_report_id_seq, job_run_id_seq,
    approval_id_seq, balance_snapshot_id_seq, alert_log_id_seq,
    worker_lease_event_id_seq, audit_log_id_seq, callback_task_id_seq, callback_batch_event_id_seq,
    import_phone_id_seq,
    usage_projection_version_seq, security_daily_report_id_seq,
    sms_uncertain_resolution_id_seq, sms_vendor_attempt_id_seq,
    send_inflight_reservation_id_seq, send_inflight_reconcile_fact_id_seq
TO sms_send;

-- 回调 worker 的横向影响限制在回调事实、租约、告警与 Outbox。
-- batch.finished 投递只读 callback_batch_event。sms_batch 计数只用于补发新事件。
GRANT SELECT ON
    app, sms_message, callback_report_event, callback_task, callback_batch_event,
    callback_authority_lease,
    worker_lease_event, alert_log, outbox_event, sys_config, job_run
TO sms_callback;
GRANT SELECT (
    id, batch_no, category, app_id, biz_id, status, total,
    delivered, failed, unknown_cnt, updated_at
) ON sms_batch TO sms_callback;
GRANT INSERT, UPDATE, DELETE ON callback_report_event, callback_task TO sms_callback;
GRANT INSERT ON callback_batch_event TO sms_callback;
GRANT INSERT, DELETE ON callback_authority_lease TO sms_callback;
GRANT UPDATE (expires_at) ON callback_authority_lease TO sms_callback;
GRANT INSERT, UPDATE ON outbox_event, alert_log, job_run TO sms_callback;
GRANT INSERT ON worker_lease_event, audit_log TO sms_callback;
GRANT USAGE, SELECT ON SEQUENCE
    callback_task_id_seq, callback_batch_event_id_seq, worker_lease_event_id_seq,
    alert_log_id_seq, audit_log_id_seq, job_run_id_seq
TO sms_callback;

-- 导出 API/worker 只能读取批准的数据集并维护导出任务。
GRANT SELECT (message_id, message_created_at, reason)
    ON sms_dispatch_exclusion TO sms_export;
GRANT SELECT ON
    app, sms_batch, sms_message, sms_reply, report_event_projection,
    unmatched_report,
    export_task, sys_config, outbox_event, worker_lease_event
TO sms_export;
GRANT INSERT, DELETE ON export_task TO sms_export;
GRANT UPDATE (
    status,file_path,row_count,started_at,lease_id,lease_expires_at,
    takeover_count,finished_at
) ON export_task TO sms_export;
GRANT INSERT, UPDATE ON outbox_event TO sms_export;
GRANT INSERT ON worker_lease_event, audit_log TO sms_export;
GRANT USAGE, SELECT ON SEQUENCE
    export_task_id_seq, worker_lease_event_id_seq, audit_log_id_seq
TO sms_export;

-- beat 与 durable Outbox dispatcher。
GRANT SELECT ON sys_config, job_run, outbox_event, alert_log,
    send_runtime_heartbeat TO sms_scheduler;
GRANT INSERT, UPDATE, DELETE ON job_run TO sms_scheduler;
GRANT INSERT, UPDATE ON outbox_event, alert_log, send_runtime_heartbeat TO sms_scheduler;
GRANT INSERT ON audit_log TO sms_scheduler;
GRANT USAGE, SELECT ON SEQUENCE
    job_run_id_seq, alert_log_id_seq, audit_log_id_seq
TO sms_scheduler;

-- Prometheus 聚合只读身份；仅允许查询聚合 SQL 实际使用的非敏感列。
GRANT SELECT (id, category, created_at, removed_freq) ON sms_batch TO sms_metrics;
GRANT SELECT (batch_id, phone_count, submitted_at, vendor_code, status,
              uncertain_since, late_evidence_at)
    ON sms_chunk TO sms_metrics;
GRANT SELECT (state, action, source_channel, confirmed_at, approved_at,
               effect_error, effect_applied_at)
    ON sms_uncertain_resolution TO sms_metrics;
GRANT SELECT (generation, recovered, created_at)
    ON sms_uncertain_child TO sms_metrics;
GRANT SELECT (scope, state, state_epoch, hold_until, valid_until)
    ON send_admission_state TO sms_metrics;
GRANT SELECT (component, last_heartbeat_at, last_success_at)
    ON send_runtime_heartbeat TO sms_metrics;
GRANT SELECT (status, lease_id, lease_expires_at)
    ON callback_task TO sms_metrics;
GRANT SELECT (task_kind, event_type)
    ON worker_lease_event TO sms_metrics;
GRANT SELECT (job_name, status, finished_at)
    ON job_run TO sms_metrics;
GRANT SELECT (kind, mismatched_dimensions, absolute_delta)
    ON usage_projection_drift TO sms_metrics;
GRANT SELECT (lease_id, lease_expires_at)
    ON export_task TO sms_metrics;
GRANT SELECT (queue, state, created_at, event_type, last_error, next_attempt_at,
              capacity_eligible_at)
    ON outbox_event TO sms_metrics;
GRANT SELECT (outcome, created_at)
    ON sms_vendor_attempt TO sms_metrics;
GRANT SELECT (id, revision, ad_session_max_age_minutes, updated_at,
              min_accepted_policy_revision)
    ON auth_session_policy TO sms_metrics;
GRANT SELECT (app_id, reserved_chunks, conservation_blocked_at)
    ON send_inflight_balance TO sms_metrics;
GRANT SELECT (app_id, stored_balance, computed_active_sum, delta,
              active_reservation_count, result, created_at)
    ON send_inflight_reconcile_fact TO sms_metrics;
GRANT SELECT (replay_eligibility, processing_lease_epoch, processing_lease_expires_at,
              system_replay_audit_state)
    ON raw_vendor_log TO sms_metrics;
GRANT EXECUTE ON FUNCTION send_inflight_active_states()
    TO sms_accept, sms_send, sms_scheduler, sms_metrics;
GRANT EXECUTE ON FUNCTION send_chunk_occupying_states()
    TO sms_accept, sms_send, sms_scheduler, sms_metrics;
GRANT EXECUTE ON FUNCTION reconcile_send_inflight_app(BIGINT)
    TO sms_accept, sms_send;

-- 新表/序列默认不向任何运行身份授权；迁移必须显式更新本矩阵。
ALTER DEFAULT PRIVILEGES FOR ROLE sms_owner IN SCHEMA public
    REVOKE ALL ON TABLES FROM
    sms_auth, sms_accept, sms_send, sms_callback,
    sms_export, sms_scheduler, sms_metrics;
ALTER DEFAULT PRIVILEGES FOR ROLE sms_owner IN SCHEMA public
    REVOKE ALL ON SEQUENCES FROM
    sms_auth, sms_accept, sms_send, sms_callback,
    sms_export, sms_scheduler, sms_metrics;
ALTER DEFAULT PRIVILEGES FOR ROLE sms_owner IN SCHEMA public
    REVOKE ALL ON TABLES FROM sms_app;
ALTER DEFAULT PRIVILEGES FOR ROLE sms_owner IN SCHEMA public
    REVOKE ALL ON SEQUENCES FROM sms_app;

-- 升级路径永久撤销旧的广权限登录角色。
DO $legacy_role$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='sms_app') THEN
    REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM sms_app;
    REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM sms_app;
    REVOKE ALL PRIVILEGES ON SCHEMA public FROM sms_app;
    ALTER ROLE sms_app NOLOGIN;
  END IF;
END
$legacy_role$;

-- 单个准入策略的 updated_at 是微秒 revision；包括相同值更新也必须前移。
CREATE OR REPLACE FUNCTION advance_auth_admission_revision()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.key = 'auth_admission_policy' THEN
    NEW.updated_at := GREATEST( clock_timestamp(), OLD.updated_at + interval '1 microsecond' );
  END IF;
  RETURN NEW;
END
$$;
REVOKE ALL ON FUNCTION advance_auth_admission_revision() FROM PUBLIC;
CREATE TRIGGER trg_auth_admission_revision
BEFORE UPDATE ON sys_config FOR EACH ROW
EXECUTE FUNCTION advance_auth_admission_revision();

CREATE OR REPLACE FUNCTION lock_idempotency_result_batch()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog
AS $$
BEGIN
  IF TG_TABLE_NAME='sms_chunk' THEN
    IF OLD.status NOT IN ('submitted','failed') OR NEW.status IN ('submitted','failed') THEN
      RETURN NEW;
    END IF;
  ELSIF TG_TABLE_NAME='callback_task' THEN
    IF NEW.status IN ('done','dead') THEN RETURN NEW; END IF;
    IF TG_OP='UPDATE' THEN
      IF OLD.status NOT IN ('done','dead') AND OLD.batch_id IS NOT DISTINCT FROM NEW.batch_id THEN
        RETURN NEW;
      END IF;
    END IF;
  END IF;
  PERFORM id FROM public.sms_batch WHERE id=NEW.batch_id FOR UPDATE;
  RETURN NEW;
END
$$;
DROP TRIGGER IF EXISTS trg_chunk_idempotency_protection ON sms_chunk;
CREATE TRIGGER trg_chunk_idempotency_protection
BEFORE UPDATE ON sms_chunk FOR EACH ROW
EXECUTE FUNCTION lock_idempotency_result_batch();
DROP TRIGGER IF EXISTS trg_callback_idempotency_protection ON callback_task;
CREATE TRIGGER trg_callback_idempotency_protection
BEFORE INSERT OR UPDATE ON callback_task FOR EACH ROW
EXECUTE FUNCTION lock_idempotency_result_batch();

CREATE OR REPLACE FUNCTION lock_callback_idempotency_batch(p_task_id BIGINT)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog
AS $$
BEGIN
  PERFORM b.id FROM public.sms_batch b
    JOIN public.callback_task t ON t.batch_id=b.id
    WHERE t.id=p_task_id FOR UPDATE OF b;
END
$$;
REVOKE ALL ON FUNCTION lock_callback_idempotency_batch(BIGINT) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION lock_callback_idempotency_batch(BIGINT) TO sms_callback;
REVOKE ALL ON FUNCTION lock_idempotency_result_batch() FROM PUBLIC;

-- 生命周期事实由 CAS 推进，不允许发送角色删除。
REVOKE DELETE ON sms_uncertain_resolution, sms_uncertain_child, usage_chunk_allocation, usage_chunk_release, send_inflight_balance, send_inflight_reservation, send_inflight_reconcile_fact, send_admission_state, send_runtime_heartbeat FROM sms_send;

-- 发送事务观测：仅 send 经受限函数原子累加（只写不读），metrics 只读固定聚合维度与计数。
REVOKE ALL ON send_db_failure_event FROM PUBLIC;
GRANT SELECT (phase,reason,event_count) ON send_db_failure_event TO sms_metrics;
REVOKE ALL ON FUNCTION record_send_db_failure(text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION record_send_db_failure(text,text) TO sms_send;

-- 只暴露授权锁和布尔结果，不授予业务角色身份表读写权限。
CREATE OR REPLACE FUNCTION lock_business_authorization(
    p_account bigint, p_identity bigint, p_version bigint, p_provider text,
    p_mode text, p_role text, p_dept text, p_login text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog
AS $$
DECLARE
    matched bigint;
BEGIN
    IF p_mode IS NULL OR p_mode NOT IN ('admin','export')
       OR (p_mode='admin' AND p_role IS DISTINCT FROM 'admin') THEN
        RETURN FALSE;
    END IF;
    PERFORM pg_advisory_xact_lock_shared(783692261159983410::bigint);
    SELECT ua.id INTO matched
      FROM public.user_account ua
      JOIN public.auth_identity ai ON ai.account_id=ua.id
      JOIN public.auth_provider ap ON ap.id=ai.provider_id
      WHERE ua.id=p_account AND ai.id=p_identity
        AND ua.security_version=p_version AND ap.code=p_provider
        AND ua.status=1 AND ai.status=1 AND ap.enabled=TRUE
        AND ua.role=p_role
        AND (p_mode='admin' OR (ua.dept=p_dept AND ai.login_name=p_login))
        AND (p_mode='export' OR (
          (ap.kind='local' OR (
            SELECT count(DISTINCT btrim(erm.dept))
            FROM public.external_role_mapping erm
            WHERE erm.provider_id=ap.id AND erm.external_group=ANY(ai.source_groups)
              AND NULLIF(btrim(erm.dept),'') IS NOT NULL
          )=1)
          AND (ua.role_override=TRUE OR EXISTS (
            SELECT 1 FROM public.external_role_mapping erm
            WHERE erm.provider_id=ap.id AND erm.external_group=ANY(ai.source_groups)
              AND erm.role='admin'
          ))
        ))
      FOR SHARE OF ua,ai,ap;
    RETURN FOUND;
END
$$;
REVOKE ALL ON FUNCTION lock_business_authorization(bigint,bigint,bigint,text,text,text,text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION lock_business_authorization(bigint,bigint,bigint,text,text,text,text,text) TO sms_accept,sms_export;

-- 观测与生命周期保留期清理函数以 owner 短事务执行；运行角色不获得明细直接删除权限。
REVOKE ALL ON FUNCTION compact_runtime_events(text,timestamptz,integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION compact_runtime_events(text,timestamptz,integer) TO sms_send;
REVOKE ALL ON FUNCTION compact_lifecycle_ledgers(text,timestamptz,integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION compact_lifecycle_ledgers(text,timestamptz,integer) TO sms_send;
