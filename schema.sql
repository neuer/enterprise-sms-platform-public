-- ============================================================
-- 企业短信管理平台 schema.sql  (PostgreSQL 16)
-- 现行结构对应 0003_retire_import_test_market。0001_schema_v16.sql 是冻结的升级起点。
-- 0002：归档安全日报与投递配置，撤销运行权限，保留历史审计。以下 v1.x 为历史记录。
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
    allow_market_api_bulk BOOLEAN NOT NULL DEFAULT false, -- 仅保留历史值，现役策略不读取
    blacklist_check      BOOLEAN      NOT NULL DEFAULT TRUE, -- notice 类是否查黑名单
    freq_override        JSONB,                           -- 只接受 verify_per_minute / verify_per_day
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
    'verify,notice',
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
    is_test           BOOLEAN      NOT NULL DEFAULT FALSE, -- 历史试发标识，禁止再下发
    consent_confirmed BOOLEAN      NOT NULL DEFAULT FALSE, -- 历史营销同意留痕
    segments          SMALLINT     NOT NULL DEFAULT 1,     -- 单条消息计费条数(含签名与退订语)
    quota_cost        INTEGER      NOT NULL DEFAULT 0,     -- 本批次配额消耗 = accepted × segments
    status            VARCHAR(20)  NOT NULL DEFAULT 'queued'
        CHECK (status IN ('pending_approval','rejected','scheduled','queued',
                          'sending','completed','completed_unknown','cancelled',
                          'balance_blocked','expired')),
    deferred_reason   VARCHAR(64),                        -- 历史排期原因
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
    CONSTRAINT ck_batch_retired_send_terminal CHECK (
      (category<>'market' AND NOT is_test)
      OR status IN ('rejected','expired','cancelled','completed','completed_unknown')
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

-- ─────────────── 已退役的导入记录，仅保留历史消费绑定 ───────────────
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
    CONSTRAINT ck_outbox_retired_import_closed CHECK (
      state='completed' OR (
        task_name<>'app.tasks.process_import'
        AND NOT (task_name='app.tasks.outbox.trigger_job'
                 AND args->>0='app.tasks.dispatch_imports')
      )
    ),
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

-- 退役归档。以下三表保留原始关联与主键，仅所有者可访问，运行角色无授权。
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

-- 与运行配置物理分离。历史配置按原值归档，不对任何运行角色授权。
CREATE TABLE security_daily_config_archive (
    LIKE sys_config INCLUDING INDEXES,
    CHECK (starts_with(key, 'security_daily_'))
);

-- 仅数据库所有者保管下线时的配置快照，禁止经运行配置恢复。
CREATE TABLE retired_send_config_archive (
    LIKE sys_config INCLUDING INDEXES,
    CHECK (key IN (
        'market_approval_threshold', 'market_send_window', 'import_expire_hours',
        'unsubscribe_suffix', 'unsubscribe_auto_append', 'market_freq_per_day',
        'import_max_mb', 'import_max_rows', 'test_send_max'
    ))
);
ALTER TABLE sys_config ADD CONSTRAINT ck_sys_config_retired_send
    CHECK (key NOT IN (
        'market_approval_threshold', 'market_send_window', 'import_expire_hours',
        'unsubscribe_suffix', 'unsubscribe_auto_append', 'market_freq_per_day',
        'import_max_mb', 'import_max_rows', 'test_send_max'
    ));

INSERT INTO sys_config (key, value, value_type, description) VALUES
('local_temporary_password_ttl_hours', '24', 'int', '临时密码有效期(小时)，1–168；仅影响新建和重置'),
('approval_threshold',        '100',   'int',  'Web通知类触发审批的号码数阈值'),
('approval_expire_hours',     '24',    'int',  '审批单过期时长(小时)'),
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
('verify_freq_per_minute',    '1',     'int',  '验证码同号码每分钟条数上限(全局跨应用)'),
('verify_freq_per_day',       '10',    'int',  '验证码同号码每日条数上限(全局跨应用)'),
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

-- 禁止运行角色重新写入或读取退役的日报配置。企业微信凭据仅受理与回调角色可见。
ALTER TABLE sys_config ENABLE ROW LEVEL SECURITY;
CREATE POLICY sys_config_accept_all ON sys_config
    FOR ALL TO sms_accept
    USING (NOT starts_with(key, 'security_daily_'))
    WITH CHECK (NOT starts_with(key, 'security_daily_'));
CREATE POLICY sys_config_callback_select ON sys_config
    FOR SELECT TO sms_callback
    USING (NOT starts_with(key, 'security_daily_'));
CREATE POLICY sys_config_nonsecret_select ON sys_config
    FOR SELECT TO sms_auth, sms_send, sms_export, sms_scheduler
    USING (key <> 'alert_wecom_webhook' AND NOT starts_with(key, 'security_daily_'));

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
            (NEW.actor IN (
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
          (NEW.actor='import-parser' AND NEW.action='message_import')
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
    unmatched_report, job_run, approval, sms_template,
    sms_sign, blacklist, blacklist_hmac_alias, sensitive_word, callback_report_event, callback_task,
    callback_batch_event, callback_authority_lease,
    worker_lease_event, balance_snapshot, alert_log, outbox_event,
    usage_reservation, usage_frequency_subject, usage_frequency_alias,
    usage_quota_entry, usage_frequency_entry, usage_projection,
    usage_projection_drift, stat_daily, sys_config, audit_log, export_task,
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
    approval, sms_template, sms_sign, blacklist,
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
    sms_message_id_seq,
    approval_id_seq, sms_template_id_seq, sms_sign_id_seq,
    sensitive_word_id_seq, audit_log_id_seq,
    callback_task_id_seq, callback_batch_event_id_seq, alert_log_id_seq,
    usage_projection_version_seq,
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
    unmatched_report, job_run, approval, sms_template, sms_sign, blacklist,
    blacklist_hmac_alias,
    sensitive_word, callback_report_event, callback_task, callback_batch_event,
    worker_lease_event,
    balance_snapshot, alert_log, outbox_event, usage_reservation,
    usage_frequency_subject, usage_frequency_alias, usage_quota_entry,
    usage_frequency_entry, usage_projection, usage_projection_drift, stat_daily,
    sys_config,
    sms_uncertain_resolution, sms_uncertain_child, sms_vendor_attempt,
    usage_chunk_allocation, usage_chunk_release,
    send_inflight_balance, send_inflight_reservation,
    send_inflight_reconcile_fact,
    send_admission_state, send_runtime_heartbeat
TO sms_send;
GRANT SELECT (id,name,dept,allowed_categories,default_sign,daily_quota,rate_limit_per_min,recipient_limit_per_min,segment_limit_per_min,max_in_flight_chunks,blacklist_check,freq_override,allowed_ips,ip_allowlist_exempt_until,unlimited_quota_exempt_until,admission_exempt_note,usage_subject_kind,callback_url,callback_secret_enc,callback_report_enabled,status,created_by,created_at,updated_at) ON app TO sms_send;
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
    usage_projection_version_seq,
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

-- D132 · 0004_qingluan_v2_foundation
CREATE TABLE public.notify_outbox (
    id                UUID PRIMARY KEY,
    kind              VARCHAR(24)  NOT NULL CHECK (kind::text IN ('channel_attempt', 'notify_callback')),
    resource_id       UUID         NOT NULL,
    generation        INT          NOT NULL CHECK (generation > 0),
    task_seq          SMALLINT     NOT NULL DEFAULT 1 CHECK (task_seq >= 1),
    priority_weight   SMALLINT     NOT NULL CHECK (priority_weight IN (1, 4)),
    not_before        TIMESTAMPTZ  NOT NULL,
    expires_at        TIMESTAMPTZ  NOT NULL,
    status            VARCHAR(16)  NOT NULL
                      CHECK (status::text IN ('ready', 'leased', 'published', 'done', 'expired')),
    lease_id          UUID,
    lease_epoch       BIGINT       NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
    publish_attempts  INT          NOT NULL DEFAULT 0 CHECK (publish_attempts >= 0),
    next_check_at     TIMESTAMPTZ  NOT NULL,
    created_at        TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_notify_outbox_work_unit UNIQUE (kind, resource_id, generation, task_seq),
    CONSTRAINT ck_notify_outbox_leased_identity CHECK (status <> 'leased' OR lease_id IS NOT NULL),
    CONSTRAINT ck_notify_outbox_window CHECK (expires_at > created_at),
    CHECK (not_before < expires_at OR status::text IN ('done', 'expired'))
);
CREATE INDEX idx_notify_outbox_poll
    ON public.notify_outbox (status, next_check_at, priority_weight DESC, not_before)
    WHERE status::text IN ('ready', 'leased', 'published');

CREATE TABLE public.notify_principal (
    app_id                 BIGINT       NOT NULL,
    principal_id           UUID         NOT NULL,
    kind                   VARCHAR(24)  NOT NULL CHECK (kind::text IN ('standard_service', 'ai_agent')),
    name                   VARCHAR(64)  NOT NULL,
    owner_account_id       BIGINT       NOT NULL,
    owner_auth_generation  BIGINT       NOT NULL DEFAULT 1 CHECK (owner_auth_generation > 0),
    active_policy_id       UUID         NOT NULL,
    host_issuer            VARCHAR(64)  CHECK (host_issuer ~ '^[A-Za-z0-9_.-]{1,64}$' AND host_issuer <> 'service_direct'),
    require_initiator      BOOLEAN      NOT NULL DEFAULT FALSE,
    next_owner             BIGINT,
    proposed_by            BIGINT,
    proposal_until         TIMESTAMPTZ,
    CHECK ((kind <> 'ai_agent' AND NOT require_initiator) OR host_issuer IS NOT NULL),
    CHECK (num_nonnulls(next_owner, proposed_by, proposal_until) IN (0,3)),
    CHECK (next_owner <> owner_account_id AND proposed_by NOT IN (owner_account_id, next_owner)),
    is_active              BOOLEAN      NOT NULL DEFAULT TRUE,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (app_id, principal_id),
    UNIQUE (principal_id),
    UNIQUE (app_id, principal_id, kind),
    UNIQUE (app_id, principal_id, kind, active_policy_id)
);

-- 策略族按 (app_id, policy_id, version) 主键只追加，触发器禁止 UPDATE/DELETE
CREATE TABLE public.notify_credential_policy (
    app_id                             BIGINT       NOT NULL,
    policy_id                          UUID         NOT NULL,
    version                            BIGINT       NOT NULL CHECK (version > 0),
    allowed_channels                   TEXT[]       NOT NULL,
    allowed_categories                 TEXT[]       NOT NULL,
    allowed_lanes                      TEXT[]       NOT NULL,
    allowed_email_domains              TEXT[]       NOT NULL DEFAULT '{}',
    allowed_link_domains               TEXT[]       NOT NULL DEFAULT '{}',
    allow_service_auto_sms             BOOLEAN      NOT NULL DEFAULT FALSE,
    auto_approval_free_limit           INT          NOT NULL CHECK (auto_approval_free_limit >= 0),
    max_recipients_per_order           INT          NOT NULL CHECK (max_recipients_per_order >= 1),
    principal_auto_sms_daily_segments  INT          NOT NULL DEFAULT 0 CHECK (principal_auto_sms_daily_segments >= 0),
    allow_inline_map                   JSONB        NOT NULL DEFAULT '{}'::jsonb
                                                    CHECK (jsonb_typeof(allow_inline_map) = 'object'),
    created_by                         BIGINT       NOT NULL,
    created_at                         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (app_id, policy_id, version),
    CONSTRAINT ck_notify_policy_nonempty CHECK (
        cardinality(allowed_channels) > 0
        AND cardinality(allowed_categories) > 0
        AND cardinality(allowed_lanes) > 0
        AND auto_approval_free_limit <= max_recipients_per_order
    ),
    CHECK (allowed_channels <@ ARRAY['sms','wecom_app','wecom_bot','email','webhook']::text[]
           AND allowed_categories <@ ARRAY['verify','notice']::text[]
           AND allowed_lanes <@ ARRAY['bulk','realtime']::text[])
);

CREATE TABLE public.notify_policy_active (
    app_id          BIGINT      NOT NULL,
    policy_id       UUID        NOT NULL,
    active_version  BIGINT      NOT NULL,
    updated_by      BIGINT      NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (app_id, policy_id),
    FOREIGN KEY (app_id, policy_id, active_version)
        REFERENCES public.notify_credential_policy(app_id, policy_id, version) ON DELETE RESTRICT
);

ALTER TABLE public.notify_principal
    ADD CONSTRAINT fk_notify_principal_active_policy
    FOREIGN KEY (app_id, active_policy_id)
    REFERENCES public.notify_policy_active(app_id, policy_id) ON DELETE RESTRICT;

CREATE TABLE public.notify_credential (
    credential_id              UUID         PRIMARY KEY,
    app_id                     BIGINT       NOT NULL,
    principal_id               UUID         NOT NULL,
    kind                       VARCHAR(24)  NOT NULL CHECK (kind::text IN ('standard_service', 'ai_agent')),
    policy_id                  UUID         NOT NULL,
    key_prefix                 CHAR(12)     NOT NULL,
    key_hash                   CHAR(64)     NOT NULL UNIQUE,
    cred_hash_version          SMALLINT     NOT NULL CHECK (cred_hash_version BETWEEN 1 AND 32767),
    key_hash_algorithm         VARCHAR(32)  NOT NULL CHECK (key_hash_algorithm = 'hmac-sha256-v2'),
    prev_key_prefix            CHAR(12),
    prev_key_hash              CHAR(64)     UNIQUE,
    prev_cred_hash_version     SMALLINT     CHECK (prev_cred_hash_version IS NULL OR prev_cred_hash_version BETWEEN 1 AND 32767),
    prev_key_expires_at        TIMESTAMPTZ,
    scopes                     TEXT[]       NOT NULL CHECK (cardinality(scopes) > 0),
    credential_daily_sms_cap   INT          CHECK (credential_daily_sms_cap IS NULL OR credential_daily_sms_cap >= 0),
    expires_at                 TIMESTAMPTZ  NOT NULL,
    revoked_at                 TIMESTAMPTZ,
    revoked_reason             VARCHAR(128),
    created_by                 BIGINT       NOT NULL,
    created_at                 TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT fk_notify_cred_principal_kind
        FOREIGN KEY (app_id, principal_id, kind)
        REFERENCES public.notify_principal(app_id, principal_id, kind) ON DELETE RESTRICT,
    CONSTRAINT fk_notify_cred_policy_family
        FOREIGN KEY (app_id, policy_id)
        REFERENCES public.notify_policy_active(app_id, policy_id) ON DELETE RESTRICT,
    CONSTRAINT ck_notify_cred_prev_pair CHECK (
        num_nonnulls(prev_key_hash, prev_key_prefix, prev_cred_hash_version, prev_key_expires_at) IN (0, 4)
    ),
    UNIQUE (app_id, principal_id, credential_id, policy_id),
    FOREIGN KEY (app_id, principal_id, kind, policy_id)
        REFERENCES public.notify_principal(app_id, principal_id, kind, active_policy_id),
    CHECK (key_hash ~ '^[0-9a-f]{64}$' AND (prev_key_hash IS NULL OR prev_key_hash ~ '^[0-9a-f]{64}$')),
    CHECK (array_position(scopes, NULL) IS NULL AND scopes <@ ARRAY['send','query','preview','discover','templates','capabilities:health']::text[])
);

CREATE TABLE public.notify_order (
    order_id               UUID         PRIMARY KEY,
    order_no               VARCHAR(32)  NOT NULL UNIQUE,
    app_id                 BIGINT       NOT NULL,
    principal_id           UUID         NOT NULL,
    credential_id          UUID         NOT NULL REFERENCES public.notify_credential(credential_id) ON DELETE RESTRICT,
    owner_auth_generation  BIGINT       NOT NULL CHECK (owner_auth_generation > 0),
    policy_id              UUID         NOT NULL,
    policy_version         BIGINT       NOT NULL CHECK (policy_version > 0),
    category               VARCHAR(16)  NOT NULL CHECK (category::text IN ('verify', 'notice')),
    lane                   VARCHAR(16)  NOT NULL CHECK (lane::text IN ('realtime', 'bulk')),
    strategy_mode          VARCHAR(16)  NOT NULL CHECK (strategy_mode::text IN ('single', 'fallback', 'parallel')),
    overall_status         VARCHAR(24)  NOT NULL
                           CHECK (overall_status::text IN (
                               'pending_approval', 'queued', 'dispatching', 'delivered',
                               'accepted_by_provider', 'partial_delivered', 'failed',
                               'rejected', 'cancelled', 'expired', 'completed_unknown'
                           )),
    failure_code           VARCHAR(48)
                           CHECK (failure_code IS NULL OR failure_code::text IN (
                               'FILTERED', 'BLACKLISTED', 'FREQUENCY_LIMIT', 'QUOTA_EXCEEDED',
                               'POLICY_DENIED', 'POST_CHECK_FAILED', 'DELIVERY_FAILED',
                               'RESULT_UNKNOWN', 'CANCELLED', 'EXPIRED', 'APPROVAL_REJECTED',
                               'PROVIDER_NOT_ACCEPTED', 'LOCAL_STALL'
                           )),
    plan_digest            CHAR(64)     NOT NULL,
    request_fingerprint    CHAR(64)     NOT NULL,
    intent_id              VARCHAR(64)  NOT NULL,
    issuer                 VARCHAR(64)  NOT NULL,
    copilot                BOOLEAN      NOT NULL DEFAULT FALSE,
    initiator_id           BIGINT,
    payload_bytes          INT          NOT NULL CHECK (payload_bytes BETWEEN 1 AND 1048576),
    recipient_cost         INT          NOT NULL CHECK (recipient_cost BETWEEN 1 AND 100),
    state_version          BIGINT       NOT NULL DEFAULT 1 CHECK (state_version >= 1),
    result_version         INT          NOT NULL DEFAULT 0 CHECK (result_version >= 0),
    result_digest          CHAR(64),
    allow_sms              BOOLEAN      NOT NULL DEFAULT FALSE,
    max_sms_segments       INT          NOT NULL DEFAULT 0 CHECK (max_sms_segments BETWEEN 0 AND 100),
    quota_cost_expected    INT          NOT NULL DEFAULT 0 CHECK (quota_cost_expected >= 0),
    incident_key           CHAR(64),
    merge_count            BIGINT       NOT NULL DEFAULT 1 CHECK (merge_count > 0),
    otp_expires_at         TIMESTAMPTZ,
    auth_expires_at        TIMESTAMPTZ  NOT NULL,
    expires_at             TIMESTAMPTZ  NOT NULL,
    reconcile_until        TIMESTAMPTZ  NOT NULL,
    payload_expires_at     TIMESTAMPTZ  NOT NULL,
    terminal_at            TIMESTAMPTZ,
    CHECK (terminal_at IS NULL OR (overall_status::text NOT IN ('pending_approval','queued','dispatching')
            AND payload_expires_at = CASE WHEN category='verify' THEN otp_expires_at
                                          ELSE terminal_at + interval '168 hours' END)),
    retention_until        TIMESTAMPTZ  NOT NULL,
    legal_hold_until       TIMESTAMPTZ,
    payload_erased_at      TIMESTAMPTZ,
    payload_erase_reason   VARCHAR(48),
    erase_policy_version   BIGINT,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CHECK (copilot = (initiator_id IS NOT NULL)),
    CHECK ((payload_erased_at IS NULL) = (payload_erase_reason IS NULL AND erase_policy_version IS NULL)),
    UNIQUE (order_id, app_id),
    UNIQUE (order_id, app_id, principal_id),
    UNIQUE (order_id, app_id, plan_digest, issuer),
    UNIQUE (app_id, principal_id, intent_id),
    UNIQUE (order_id, app_id, principal_id, intent_id),
    UNIQUE (order_id, app_id, principal_id, request_fingerprint),
    FOREIGN KEY (app_id, principal_id)
        REFERENCES public.notify_principal(app_id, principal_id) ON DELETE RESTRICT,
    FOREIGN KEY (app_id, principal_id, credential_id, policy_id)
        REFERENCES public.notify_credential(app_id, principal_id, credential_id, policy_id),
    FOREIGN KEY (app_id, policy_id, policy_version)
        REFERENCES public.notify_credential_policy(app_id, policy_id, version),
    CHECK ((category = 'verify') = (otp_expires_at IS NOT NULL)),
    CHECK (category <> 'verify' OR (strategy_mode = 'single' AND allow_sms AND otp_expires_at > created_at)),
    CHECK (quota_cost_expected <= max_sms_segments AND (allow_sms OR max_sms_segments = 0)),
    CHECK (auth_expires_at <= expires_at AND expires_at <= reconcile_until),
    CHECK ((result_version = 0) = (result_digest IS NULL))
);

CREATE TABLE public.notify_leg (
    leg_id                 UUID         PRIMARY KEY,
    order_id               UUID         NOT NULL REFERENCES public.notify_order(order_id) ON DELETE RESTRICT,
    leg_ordinal            SMALLINT     NOT NULL CHECK (leg_ordinal >= 1),
    channel                VARCHAR(16)  NOT NULL CHECK (channel::text IN ('sms', 'wecom_app', 'wecom_bot', 'email', 'webhook')),
    provider_bucket_id     VARCHAR(64)  NOT NULL,
    recipient_ref          VARCHAR(64)  NOT NULL,
    template_id            BIGINT,
    template_kind          VARCHAR(16),
    template_version       INT,
    template_digest        CHAR(64),
    queued_bytes           INT          NOT NULL DEFAULT 0 CHECK (queued_bytes >= 0),
    fallback_from          UUID,
    activation_generation  INT          NOT NULL DEFAULT 1 CHECK (activation_generation > 0),
    status                 VARCHAR(24)  NOT NULL
                           CHECK (status::text IN (
                               'blocked_approval', 'blocked_dependency', 'blocked_quota',
                               'ready', 'executing', 'bridging', 'dispatched_sms',
                               'awaiting_report', 'balance_blocked', 'bridge_commit_unknown',
                               'accepted_by_provider', 'delivered', 'rejected_safe',
                               'rejected_policy', 'failed', 'expired', 'cancelled',
                               'unknown_pending', 'unknown_terminal'
                           )),
    lease_id               UUID,
    lease_epoch            BIGINT       NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
    lease_until            TIMESTAMPTZ,
    hard_expires_at        TIMESTAMPTZ  NOT NULL,
    reconcile_until        TIMESTAMPTZ  NOT NULL,
    bridged_at             TIMESTAMPTZ,
    payload_erased_at      TIMESTAMPTZ,
    payload_erase_reason   VARCHAR(48),
    erase_policy_version   BIGINT,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (order_id, leg_ordinal),
    UNIQUE (order_id, leg_id),
    UNIQUE (leg_id, recipient_ref),
    FOREIGN KEY (order_id, fallback_from) REFERENCES public.notify_leg(order_id, leg_id),
    CHECK ((channel = 'sms' AND template_kind = 'sms_v1' AND template_id IS NOT NULL) OR channel <> 'sms'),
    CHECK (num_nonnulls(template_id, template_kind, template_version, template_digest) IN (0, 4)),
    CHECK (status::text NOT IN ('executing', 'bridging') OR (lease_id IS NOT NULL AND lease_until IS NOT NULL AND lease_epoch > 0)),
    CHECK ((payload_erased_at IS NULL) = (payload_erase_reason IS NULL AND erase_policy_version IS NULL))
);

CREATE TABLE public.notify_idempotency (
    app_id               BIGINT       NOT NULL,
    biz_id               VARCHAR(64)  NOT NULL,
    principal_id         UUID         NOT NULL,
    order_id             UUID         NOT NULL,
    request_fingerprint  CHAR(64)     NOT NULL,
    -- 合并的应用告警保留本次请求指纹，同时要求外键仍指向原单的唯一指纹。
    merged_into_fingerprint CHAR(64) CHECK (merged_into_fingerprint ~ '^[0-9a-f]{64}$'),
    bound_fingerprint CHAR(64) GENERATED ALWAYS AS
        (COALESCE(merged_into_fingerprint, request_fingerprint)) STORED,
    expires_at           TIMESTAMPTZ  NOT NULL,
    created_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (app_id, biz_id),
    CONSTRAINT fk_idem_order
        FOREIGN KEY (order_id, app_id, principal_id, bound_fingerprint)
        REFERENCES public.notify_order(order_id, app_id, principal_id, request_fingerprint)
        DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE public.notify_order_jti (
    issuer       VARCHAR(64) NOT NULL,
    aud          VARCHAR(32) NOT NULL CHECK (aud = 'qingluan-v2'),
    app_id       BIGINT      NOT NULL,
    jti          VARCHAR(64) NOT NULL,
    order_id     UUID        NOT NULL,
    plan_digest  CHAR(64)    NOT NULL,
    iat          BIGINT      NOT NULL,
    exp          BIGINT      NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (issuer, aud, app_id, jti),
    CHECK (exp > iat AND exp - iat <= 900),
    CONSTRAINT fk_jti_order
        FOREIGN KEY (order_id, app_id, plan_digest, issuer)
        REFERENCES public.notify_order(order_id, app_id, plan_digest, issuer)
        DEFERRABLE INITIALLY DEFERRED
);

CREATE TABLE public.notify_app_budget_policy (
    app_id                 BIGINT      NOT NULL,
    version                BIGINT      NOT NULL CHECK (version > 0),
    daily_auto_sms_limit   INT         NOT NULL CHECK (daily_auto_sms_limit >= 0),
    created_by             BIGINT      NOT NULL,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (app_id, version)
);

CREATE TABLE public.notify_app_budget_active (
    app_id          BIGINT      PRIMARY KEY,
    active_version  BIGINT      NOT NULL,
    updated_by      BIGINT      NOT NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (app_id, active_version)
        REFERENCES public.notify_app_budget_policy(app_id, version) ON DELETE RESTRICT
);

CREATE TABLE public.notify_auto_app_day (
    app_id         BIGINT NOT NULL,
    shanghai_date  DATE   NOT NULL,
    held           INT    NOT NULL DEFAULT 0 CHECK (held >= 0),
    committed      INT    NOT NULL DEFAULT 0 CHECK (committed >= 0),
    PRIMARY KEY (app_id, shanghai_date)
);

CREATE TABLE public.notify_auto_principal_day (
    app_id         BIGINT NOT NULL,
    principal_id   UUID   NOT NULL,
    shanghai_date  DATE   NOT NULL,
    held           INT    NOT NULL DEFAULT 0 CHECK (held >= 0),
    committed      INT    NOT NULL DEFAULT 0 CHECK (committed >= 0),
    PRIMARY KEY (app_id, principal_id, shanghai_date),
    FOREIGN KEY (app_id, principal_id)
        REFERENCES public.notify_principal(app_id, principal_id) ON DELETE RESTRICT
);

CREATE TABLE public.notify_auto_hold (
    hold_id                  UUID        PRIMARY KEY,
    order_id                 UUID        NOT NULL REFERENCES public.notify_order(order_id) ON DELETE RESTRICT,
    leg_id                   UUID        NOT NULL REFERENCES public.notify_leg(leg_id) ON DELETE RESTRICT,
    activation_generation    INT         NOT NULL CHECK (activation_generation > 0),
    app_id                   BIGINT      NOT NULL,
    principal_id             UUID        NOT NULL,
    shanghai_date            DATE        NOT NULL,
    cost_segments            INT         NOT NULL CHECK (cost_segments > 0 AND cost_segments <= 1000000),
    state                    VARCHAR(24) NOT NULL
                             CHECK (state::text IN ('held', 'committed', 'committed_unknown', 'released')),
    migration_seq            INT         NOT NULL DEFAULT 0 CHECK (migration_seq >= 0),
    app_budget_version       BIGINT      NOT NULL,
    policy_version           BIGINT      NOT NULL,
    release_reason           VARCHAR(32),
    bridge_biz_id            VARCHAR(32) GENERATED ALWAYS AS
                             (translate(replace(hold_id::text,'-',''),'0123456789abcdef','abcdefghijklmnop')) STORED UNIQUE,
    bridge_request_hash      CHAR(64),
    bridge_hash_key_version  SMALLINT,
    bridge_usage_key         TEXT UNIQUE CHECK (bridge_usage_key IS NULL OR bridge_usage_key ~ '^acceptance:v2:[a-f0-9]{64}:[0-9]{8}$'),
    guard_xid                XID8,
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (leg_id, activation_generation),
    CHECK (bridge_request_hash IS NULL OR (bridge_request_hash ~ '^[a-f0-9]{64}$' AND bridge_hash_key_version > 0)),
    CHECK (num_nonnulls(bridge_request_hash, bridge_hash_key_version) IN (0, 2)),
    FOREIGN KEY (order_id, leg_id) REFERENCES public.notify_leg(order_id, leg_id),
    FOREIGN KEY (order_id, app_id, principal_id) REFERENCES public.notify_order(order_id, app_id, principal_id),
    FOREIGN KEY (app_id, app_budget_version) REFERENCES public.notify_app_budget_policy(app_id, version)
);

CREATE TABLE public.notify_auto_hold_day_shift (
    hold_id        UUID        NOT NULL REFERENCES public.notify_auto_hold(hold_id) ON DELETE RESTRICT,
    from_date      DATE        NOT NULL,
    to_date        DATE        NOT NULL,
    migration_seq  INT         NOT NULL CHECK (migration_seq > 0),
    shifted_at     TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (hold_id, to_date),
    UNIQUE (hold_id, migration_seq),
    CHECK (to_date > from_date)
);

CREATE TABLE public.notify_leg_attempt (
    attempt_id          UUID         PRIMARY KEY,
    leg_id              UUID         NOT NULL REFERENCES public.notify_leg(leg_id) ON DELETE RESTRICT,
    lease_epoch         BIGINT       NOT NULL CHECK (lease_epoch > 0),
    provider_bucket_id  VARCHAR(64)  NOT NULL,
    outbox_id           UUID         NOT NULL REFERENCES public.notify_outbox(id),
    generation          INT          NOT NULL CHECK (generation > 0),
    task_seq            SMALLINT     NOT NULL CHECK (task_seq >= 1),
    worker_id           VARCHAR(64)  NOT NULL,
    lease_id            UUID         NOT NULL,
    renew_count         SMALLINT     NOT NULL DEFAULT 0 CHECK (renew_count BETWEEN 0 AND 2),
    invoke_started_at   TIMESTAMPTZ,
    finished_at         TIMESTAMPTZ,
    current_phase       VARCHAR(24)  NOT NULL
                        CHECK (current_phase::text IN ('claimed', 'invoke_started', 'finished', 'late_reported')),
    outcome             VARCHAR(32)
                        CHECK (outcome IS NULL OR outcome::text IN (
                            'delivered', 'accepted_by_provider', 'rejected_safe',
                            'rejected_policy', 'aborted_pre_socket_stall',
                            'deferred_before_invoke', 'aborted_lease_expired',
                            'unknown_after_invoke'
                        )),
    reason_code         VARCHAR(48),
    provider_ref        VARCHAR(128),
    cooldown_until      TIMESTAMPTZ,
    version             INT          NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (leg_id, lease_epoch),
    CHECK ((finished_at IS NULL) = (outcome IS NULL)),
    CHECK (reason_code IS DISTINCT FROM 'POST_CHECK_FAILED' OR
           (outcome IS NOT DISTINCT FROM 'rejected_policy' AND current_phase = 'finished'
            AND invoke_started_at IS NOT NULL AND provider_ref IS NULL)),
    CHECK (current_phase <> 'invoke_started' OR invoke_started_at IS NOT NULL)
);

CREATE TABLE public.notify_channel_attempt_evidence (
    attempt_id      UUID         NOT NULL REFERENCES public.notify_leg_attempt(attempt_id) ON DELETE RESTRICT,
    seq             SMALLINT     NOT NULL CHECK (seq >= 1),
    phase           VARCHAR(24)  NOT NULL,
    reason_code     VARCHAR(48),
    detail_digest   CHAR(64),
    executor_role   NAME         NOT NULL,
    correlation_id  VARCHAR(64)  NOT NULL,
    recorded_at     TIMESTAMPTZ  NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (attempt_id, seq)
);

CREATE TABLE public.notify_recipient_outcome (
    order_id          UUID         NOT NULL REFERENCES public.notify_order(order_id) ON DELETE RESTRICT,
    leg_id            UUID         NOT NULL REFERENCES public.notify_leg(leg_id) ON DELETE RESTRICT,
    recipient_ref     VARCHAR(64)  NOT NULL,
    outcome_status    VARCHAR(24)  NOT NULL
                      CHECK (outcome_status::text IN ('excluded', 'submitted', 'delivered', 'failed', 'unknown')),
    exclusion_reason  VARCHAR(32),
    recorded_at       TIMESTAMPTZ  NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (leg_id, recipient_ref),
    CHECK ((outcome_status = 'excluded') = (exclusion_reason IS NOT NULL)),
    CHECK (exclusion_reason IS NULL OR exclusion_reason::text IN ('FILTERED','BLACKLISTED','FREQUENCY_LIMIT','QUOTA_EXCEEDED','POLICY_DENIED','POST_CHECK_FAILED')),
    FOREIGN KEY (order_id, leg_id) REFERENCES public.notify_leg(order_id, leg_id),
    FOREIGN KEY (leg_id, recipient_ref) REFERENCES public.notify_leg(leg_id, recipient_ref)
);

CREATE TABLE public.notify_bridged_sms_batches (
    sms_batch_id     BIGINT      PRIMARY KEY,
    app_id           BIGINT      NOT NULL,
    origin           VARCHAR(16) NOT NULL DEFAULT 'v2_bridge' CHECK (origin = 'v2_bridge'),
    hard_expires_at  TIMESTAMPTZ NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE public.notify_sms_bridge_map (
    leg_id                  UUID        NOT NULL REFERENCES public.notify_leg(leg_id) ON DELETE RESTRICT,
    activation_generation   INT         NOT NULL CHECK (activation_generation > 0),
    sms_batch_id            BIGINT      NOT NULL UNIQUE
                            REFERENCES public.notify_bridged_sms_batches(sms_batch_id) ON DELETE RESTRICT,
    recipient_ref           VARCHAR(64) NOT NULL,
    sms_message_id          BIGINT      NOT NULL,
    sms_message_created_at  TIMESTAMPTZ NOT NULL,
    quota_cost              INT         NOT NULL CHECK (quota_cost > 0),
    hard_expires_at         TIMESTAMPTZ NOT NULL,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (leg_id, activation_generation),
    FOREIGN KEY (leg_id, recipient_ref) REFERENCES public.notify_leg(leg_id, recipient_ref)
);


CREATE TABLE public.notify_app_callback_meta (
    app_id                BIGINT      PRIMARY KEY,
    v2_callback_enabled   BOOLEAN     NOT NULL DEFAULT FALSE,
    config_version        BIGINT      NOT NULL DEFAULT 1 CHECK (config_version > 0),
    url_sha256            CHAR(64)    NOT NULL,
    secret_cipher_sha256  CHAR(64)    NOT NULL,
    callback_key_version  SMALLINT    NOT NULL CHECK (callback_key_version >= 1),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (url_sha256 ~ '^[0-9a-f]{64}$' AND secret_cipher_sha256 ~ '^[0-9a-f]{64}$')
);

CREATE TABLE public.notify_callback_task (
    task_id                UUID         PRIMARY KEY,
    order_id               UUID         NOT NULL REFERENCES public.notify_order(order_id) ON DELETE RESTRICT,
    app_id                 BIGINT       NOT NULL,
    event_kind             VARCHAR(32)  NOT NULL
                           CHECK (event_kind::text IN ('order.finished', 'order.late_corrected')),
    result_version         INT          NOT NULL CHECK (result_version > 0),
    callback_config_ver    BIGINT       NOT NULL CHECK (callback_config_ver > 0),
    callback_key_version   SMALLINT     NOT NULL CHECK (callback_key_version > 0),
    lease_id               UUID,
    lease_epoch            BIGINT       NOT NULL DEFAULT 0 CHECK (lease_epoch >= 0),
    lease_until            TIMESTAMPTZ,
    invoke_started_at      TIMESTAMPTZ,
    closed_reason          TEXT         CHECK (closed_reason::text IN ('CONFIG_CHANGED','RETRY_EXHAUSTED','DEADLINE','PERMANENT')),
    url_sha256             CHAR(64)     NOT NULL,
    secret_cipher_sha256   CHAR(64)     NOT NULL,
    payload_digest         CHAR(64)     NOT NULL,
    overall_status         VARCHAR(24)  NOT NULL
                           CHECK (overall_status::text IN (
                               'delivered','accepted_by_provider','partial_delivered',
                               'failed','rejected','cancelled','expired','completed_unknown'
                           )),
    reason_code            VARCHAR(48)
                           CHECK (reason_code IS NULL OR reason_code::text IN (
                               'FILTERED','BLACKLISTED','FREQUENCY_LIMIT','QUOTA_EXCEEDED',
                               'POLICY_DENIED','POST_CHECK_FAILED','DELIVERY_FAILED',
                               'RESULT_UNKNOWN','CANCELLED','EXPIRED','APPROVAL_REJECTED',
                               'PROVIDER_NOT_ACCEPTED','LOCAL_STALL'
                           )),
    status                 VARCHAR(16)  NOT NULL
                           CHECK (status::text IN ('pending', 'delivering', 'delivered', 'retrying', 'dead')),
    retry_count            SMALLINT     NOT NULL DEFAULT 0 CHECK (retry_count BETWEEN 0 AND 5),
    next_retry_at          TIMESTAMPTZ,
    finished_at            TIMESTAMPTZ,
    created_at             TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CHECK ((event_kind = 'order.finished') = (result_version = 1)),
    CHECK (num_nonnulls(lease_id, lease_until) = CASE WHEN status = 'delivering' THEN 2 ELSE 0 END),
    CHECK (status <> 'delivering' OR (lease_epoch > 0 AND (invoke_started_at IS NULL OR invoke_started_at < lease_until))),
    CHECK (invoke_started_at IS NULL OR status = 'delivering'),
    CHECK ((status::text IN ('dead', 'delivered')) = (finished_at IS NOT NULL)),
    CHECK ((status = 'dead') = (closed_reason IS NOT NULL)),
    CHECK ((status::text IN ('pending', 'retrying')) = (next_retry_at IS NOT NULL)),
    CHECK (url_sha256 ~ '^[0-9a-f]{64}$' AND secret_cipher_sha256 ~ '^[0-9a-f]{64}$' AND payload_digest ~ '^[0-9a-f]{64}$'),
    UNIQUE (order_id, result_version),
    FOREIGN KEY (order_id, app_id) REFERENCES public.notify_order(order_id, app_id)
);

CREATE TABLE public.notify_leg_target_secret (
    leg_id              UUID        PRIMARY KEY REFERENCES public.notify_leg(leg_id) ON DELETE CASCADE,
    recipient_ref       VARCHAR(64) NOT NULL,
    enc_key_version     SMALLINT    NOT NULL CHECK (enc_key_version >= 1),
    key_id              VARCHAR(32) NOT NULL,
    aad_version         SMALLINT    NOT NULL DEFAULT 1 CHECK (aad_version = 1),
    target_nonce        BYTEA       NOT NULL CHECK (octet_length(target_nonce) = 12),
    target_ciphertext   BYTEA       NOT NULL,
    wrapped_target_dek  BYTEA       NOT NULL,
    template_vars_enc   BYTEA       CHECK (template_vars_enc IS NULL),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (leg_id, recipient_ref) REFERENCES public.notify_leg(leg_id, recipient_ref),
    CHECK (octet_length(target_ciphertext) >= 16 AND octet_length(wrapped_target_dek) = 93)
);

CREATE TABLE public.notify_intent_guard (
    app_id                BIGINT      NOT NULL,
    principal_id          UUID        NOT NULL,
    intent_id             VARCHAR(64) NOT NULL,
    order_id              UUID,
    merged_into_intent_id VARCHAR(64) CHECK (merged_into_intent_id IS NULL OR
       (merged_into_intent_id <> intent_id AND order_id IS NOT NULL)),
    bound_intent_id       VARCHAR(64) GENERATED ALWAYS AS
       (COALESCE(merged_into_intent_id,intent_id)) STORED,
    acceptance_state      VARCHAR(16) NOT NULL
                          CHECK (acceptance_state::text IN ('none', 'unknown', 'persisted')),
    fix_attempts_used     SMALLINT    NOT NULL DEFAULT 0 CHECK (fix_attempts_used IN (0, 1)),
    retry_same_used       SMALLINT    NOT NULL DEFAULT 0 CHECK (retry_same_used IN (0, 1)),
    lookup_attempts_used  SMALLINT    NOT NULL DEFAULT 0 CHECK (lookup_attempts_used BETWEEN 0 AND 3),
    page_count            SMALLINT    NOT NULL DEFAULT 0 CHECK (page_count BETWEEN 0 AND 3),
    next_lookup_at        TIMESTAMPTZ,
    deadline_at           TIMESTAMPTZ NOT NULL,
    state_version         BIGINT      NOT NULL DEFAULT 1 CHECK (state_version >= 1),
    expires_at            TIMESTAMPTZ NOT NULL,
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (app_id, principal_id, intent_id),
    FOREIGN KEY (app_id, principal_id)
        REFERENCES public.notify_principal(app_id, principal_id) ON DELETE RESTRICT,
    CONSTRAINT fk_intent_order
        FOREIGN KEY (order_id, app_id, principal_id, bound_intent_id)
        REFERENCES public.notify_order(order_id, app_id, principal_id, intent_id)
        DEFERRABLE INITIALLY DEFERRED,
    CHECK ((acceptance_state = 'persisted') = (order_id IS NOT NULL))
);

CREATE TABLE public.notify_intent_biz_map (
    app_id        BIGINT      NOT NULL,
    biz_id        VARCHAR(64) NOT NULL,
    principal_id  UUID        NOT NULL,
    intent_id     VARCHAR(64) NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (app_id, biz_id),
    FOREIGN KEY (app_id, principal_id, intent_id)
        REFERENCES public.notify_intent_guard(app_id, principal_id, intent_id) ON DELETE RESTRICT
);

CREATE TABLE public.notify_app_template_grant (
    app_id           BIGINT      NOT NULL,
    template_kind    VARCHAR(16) NOT NULL CHECK (template_kind::text IN ('sms_v1', 'group_v2')),
    template_id      BIGINT      NOT NULL,
    version          INT         NOT NULL CHECK (version > 0),
    channel          VARCHAR(16) NOT NULL CHECK (channel::text IN ('sms', 'wecom_app', 'wecom_bot', 'email', 'webhook')),
    category         VARCHAR(16) NOT NULL CHECK (category::text IN ('verify', 'notice')),
    content_digest   CHAR(64)    NOT NULL,
    sign_id          BIGINT,
    variable_schema  JSONB       NOT NULL CHECK (jsonb_typeof(variable_schema) = 'object'),
    template_source_enc BYTEA    NOT NULL CHECK (octet_length(template_source_enc) BETWEEN 29 AND 65536),
    source_version SMALLINT      NOT NULL CHECK (source_version > 0),
    is_active        BOOLEAN     NOT NULL DEFAULT TRUE,
    created_by       BIGINT      NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (app_id, template_kind, template_id, version, channel),
    CONSTRAINT ck_tpl_grant_sms_requires_sign CHECK ((channel = 'sms') = (sign_id IS NOT NULL)),
    CONSTRAINT ck_tpl_grant_verify_sms_only CHECK (category <> 'verify' OR (channel = 'sms' AND template_kind = 'sms_v1')),
    CHECK ((channel = 'sms') = (template_kind = 'sms_v1')),
    CHECK (content_digest ~ '^[0-9a-f]{64}$')
);

CREATE TABLE public.notify_approval (
    approval_id              UUID        PRIMARY KEY,
    order_id                 UUID        NOT NULL REFERENCES public.notify_order(order_id) ON DELETE RESTRICT,
    generation               INT         NOT NULL CHECK (generation > 0),
    owner_account_id         BIGINT      NOT NULL,
    initiator_account_id     BIGINT,
    approver_account_id      BIGINT,
    copilot                  BOOLEAN     NOT NULL DEFAULT FALSE,
    status                   VARCHAR(16) NOT NULL
                             CHECK (status::text IN ('pending', 'approved', 'rejected', 'expired', 'cancelled')),
    plan_digest              CHAR(64)    NOT NULL,
    reserved_bytes           INT         NOT NULL CHECK (reserved_bytes > 0),
    reserved_recipient_cost  INT         NOT NULL CHECK (reserved_recipient_cost >= 1),
    quota_scopes_json        JSONB       NOT NULL CHECK (jsonb_typeof(quota_scopes_json) = 'array'),
    quota_released           BOOLEAN     NOT NULL DEFAULT FALSE,
    decided_at               TIMESTAMPTZ,
    expires_at               TIMESTAMPTZ NOT NULL,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (order_id, generation),
    CONSTRAINT ck_notify_approval_decider_presence
        CHECK ((status::text IN ('approved', 'rejected')) = (approver_account_id IS NOT NULL)),
    CONSTRAINT ck_notify_approval_no_self_approve
        CHECK (
            approver_account_id IS NULL
            OR (
                approver_account_id <> owner_account_id
                AND (initiator_account_id IS NULL OR approver_account_id <> initiator_account_id)
            )
        ),
    CONSTRAINT ck_notify_approval_release_consistency
        CHECK ((status = 'pending') = (NOT quota_released)),
    CHECK (NOT copilot OR initiator_account_id IS NOT NULL),
    CHECK (jsonb_array_length(quota_scopes_json) = 3),
    CHECK ((status = 'pending') = (decided_at IS NULL))
);
CREATE UNIQUE INDEX uq_notify_approval_single_pending
    ON public.notify_approval (order_id)
    WHERE status = 'pending';

CREATE TABLE public.notify_draft_quota (
    scope_kind             VARCHAR(16) NOT NULL CHECK (scope_kind::text IN ('global', 'app', 'principal')),
    scope_id               VARCHAR(64) NOT NULL,
    active_pending         INT         NOT NULL DEFAULT 0 CHECK (active_pending >= 0),
    active_bytes           BIGINT      NOT NULL DEFAULT 0 CHECK (active_bytes >= 0),
    active_recipient_cost  BIGINT      NOT NULL DEFAULT 0 CHECK (active_recipient_cost >= 0),
    window_epoch           BIGINT      NOT NULL DEFAULT 0,
    window_created         INT         NOT NULL DEFAULT 0 CHECK (window_created >= 0),
    PRIMARY KEY (scope_kind, scope_id)
);

CREATE TABLE public.notify_target_pacer (
    provider_bucket_id   VARCHAR(64)   PRIMARY KEY,
    active_attempt_id    UUID,
    active_lease_until   TIMESTAMPTZ,
    last_started_at      TIMESTAMPTZ,
    last_finished_at     TIMESTAMPTZ,
    cooldown_until       TIMESTAMPTZ   NOT NULL DEFAULT '-infinity',
    recent_starts_ms     BIGINT[]      NOT NULL DEFAULT '{}',
    updated_at           TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CHECK ((active_attempt_id IS NULL) = (active_lease_until IS NULL)),
    CHECK (cardinality(recent_starts_ms) <= 18)
);

CREATE TABLE public.notify_bucket_backlog (
    scope_kind      VARCHAR(16)  NOT NULL CHECK (scope_kind::text IN ('global', 'app', 'bucket')),
    scope_id        VARCHAR(64)  NOT NULL,
    queued_count    INT          NOT NULL DEFAULT 0 CHECK (queued_count >= 0),
    queued_bytes    BIGINT       NOT NULL DEFAULT 0 CHECK (queued_bytes >= 0),
    next_slot_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    cooldown_until  TIMESTAMPTZ  NOT NULL DEFAULT '-infinity',
    PRIMARY KEY (scope_kind, scope_id)
);

CREATE TABLE public.notify_dispatch_cursor (
    queue_name       VARCHAR(24)  PRIMARY KEY,
    realtime_streak  SMALLINT     NOT NULL DEFAULT 0 CHECK (realtime_streak BETWEEN 0 AND 4),
    max_inflight     SMALLINT     NOT NULL DEFAULT 1 CHECK (max_inflight BETWEEN 1 AND 200),
    updated_at       TIMESTAMPTZ  NOT NULL DEFAULT now()
);

CREATE TABLE public.notify_sms_slot (
    slot_id        UUID        PRIMARY KEY,
    order_id       UUID        NOT NULL REFERENCES public.notify_order(order_id) ON DELETE RESTRICT,
    leg_id         UUID        NOT NULL REFERENCES public.notify_leg(leg_id) ON DELETE RESTRICT,
    recipient_ref  VARCHAR(64) NOT NULL,
    render_material_enc BYTEA   NOT NULL CHECK (octet_length(render_material_enc) BETWEEN 29 AND 65536),
    material_version SMALLINT   NOT NULL CHECK (material_version > 0),
    phone_enc      BYTEA       NOT NULL,
    phone_hmac     CHAR(64)    NOT NULL,
    phone_mask     VARCHAR(16) NOT NULL,
    key_version    SMALLINT    NOT NULL CHECK (key_version >= 1),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (leg_id, recipient_ref),
    FOREIGN KEY (order_id, leg_id) REFERENCES public.notify_leg(order_id, leg_id),
    FOREIGN KEY (leg_id, recipient_ref) REFERENCES public.notify_leg(leg_id, recipient_ref)
);

CREATE TABLE public.notify_migration_substeps (
    migration_rev  VARCHAR(64)  NOT NULL CHECK (migration_rev = '0004_qingluan_v2_foundation'),
    step_no        INTEGER      NOT NULL CHECK (step_no BETWEEN 1 AND 51),
    step_name      TEXT         NOT NULL,
    ddl_sha256     CHAR(64)     NOT NULL CHECK (ddl_sha256 ~ '^[0-9a-f]{64}$'),
    finished_at    TIMESTAMPTZ  NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (migration_rev, step_no),
    UNIQUE (migration_rev, step_name)
);

CREATE UNIQUE INDEX uq_notify_unresolved ON public.notify_leg_attempt(leg_id)
    WHERE invoke_started_at IS NOT NULL AND (finished_at IS NULL OR outcome = 'unknown_after_invoke');
CREATE UNIQUE INDEX uq_notify_merge ON public.notify_order(app_id, principal_id, incident_key)
    WHERE incident_key IS NOT NULL AND overall_status = 'queued';
CREATE INDEX idx_notify_slot_order ON public.notify_sms_slot(order_id);
CREATE INDEX idx_notify_callback_due ON public.notify_callback_task(next_retry_at, task_id)
    WHERE status::text IN ('pending', 'retrying');
CREATE INDEX idx_notify_lease_due ON public.notify_leg(lease_until, leg_id)
    WHERE status::text IN ('bridging', 'executing');
CREATE INDEX idx_notify_payload_due ON public.notify_order(payload_expires_at, order_id)
    WHERE payload_erased_at IS NULL;
CREATE INDEX idx_notify_pacer_rebuild ON public.notify_leg_attempt(provider_bucket_id, invoke_started_at)
    WHERE invoke_started_at IS NOT NULL;
CREATE INDEX idx_notify_bridge_ref ON public.notify_bridged_sms_batches(app_id, hard_expires_at);
INSERT INTO public.notify_dispatch_cursor(queue_name, max_inflight) VALUES ('channel', 1);

CREATE FUNCTION public.notify_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF TG_OP = 'DELETE' OR TG_NARGS = 0 THEN
    RAISE EXCEPTION 'append only %', TG_TABLE_NAME USING ERRCODE = '23514';
  END IF;
  FOR i IN 0..TG_NARGS - 1 LOOP
    IF (to_jsonb(NEW) -> TG_ARGV[i]) IS DISTINCT FROM (to_jsonb(OLD) -> TG_ARGV[i]) THEN
      RAISE EXCEPTION 'immutable identity %', TG_TABLE_NAME USING ERRCODE = '23514';
    END IF;
  END LOOP;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.notify_immutable() FROM PUBLIC;

CREATE TRIGGER immutable_credential BEFORE UPDATE OR DELETE ON public.notify_credential
 FOR EACH ROW EXECUTE FUNCTION public.notify_immutable('credential_id','app_id','principal_id','kind','policy_id','created_by','created_at');
CREATE TRIGGER immutable_principal BEFORE UPDATE OR DELETE ON public.notify_principal
 FOR EACH ROW EXECUTE FUNCTION public.notify_immutable('app_id','principal_id','kind','active_policy_id','host_issuer','require_initiator');
CREATE TRIGGER immutable_policy BEFORE UPDATE OR DELETE ON public.notify_credential_policy
 FOR EACH ROW EXECUTE FUNCTION public.notify_immutable();
CREATE TRIGGER immutable_budget BEFORE UPDATE OR DELETE ON public.notify_app_budget_policy
 FOR EACH ROW EXECUTE FUNCTION public.notify_immutable();
CREATE TRIGGER immutable_grant BEFORE UPDATE OR DELETE ON public.notify_app_template_grant
 FOR EACH ROW EXECUTE FUNCTION public.notify_immutable('app_id','template_kind','template_id','version','channel','category','content_digest','sign_id','variable_schema','template_source_enc','source_version','created_by','created_at');
CREATE TRIGGER immutable_order BEFORE UPDATE ON public.notify_order FOR EACH ROW EXECUTE FUNCTION public.notify_immutable(
 'order_id','order_no','app_id','principal_id','credential_id','owner_auth_generation','policy_id','policy_version','category',
 'lane','strategy_mode','plan_digest','request_fingerprint','intent_id','issuer','quota_cost_expected','otp_expires_at','expires_at',
 'allow_sms','max_sms_segments','incident_key','copilot','initiator_id','payload_bytes','recipient_cost');
CREATE TRIGGER immutable_leg BEFORE UPDATE ON public.notify_leg FOR EACH ROW EXECUTE FUNCTION public.notify_immutable(
 'leg_id','order_id','leg_ordinal','channel','provider_bucket_id','recipient_ref','template_kind','template_id','template_version','template_digest','fallback_from');
CREATE TRIGGER immutable_route BEFORE UPDATE ON public.notify_outbox FOR EACH ROW EXECUTE FUNCTION public.notify_immutable(
 'id','kind','resource_id','generation','task_seq','expires_at');
CREATE TRIGGER immutable_biz BEFORE UPDATE ON public.notify_intent_biz_map FOR EACH ROW EXECUTE FUNCTION public.notify_immutable();
CREATE TRIGGER immutable_jti BEFORE UPDATE ON public.notify_order_jti FOR EACH ROW EXECUTE FUNCTION public.notify_immutable();
CREATE TRIGGER immutable_evidence BEFORE UPDATE ON public.notify_channel_attempt_evidence FOR EACH ROW EXECUTE FUNCTION public.notify_immutable();
CREATE TRIGGER immutable_callback BEFORE UPDATE ON public.notify_callback_task FOR EACH ROW EXECUTE FUNCTION public.notify_immutable(
 'task_id','app_id','order_id','event_kind','result_version','callback_config_ver','callback_key_version','created_at','url_sha256','secret_cipher_sha256','overall_status','reason_code','payload_digest');
CREATE TRIGGER immutable_approval BEFORE UPDATE ON public.notify_approval FOR EACH ROW EXECUTE FUNCTION public.notify_immutable(
 'order_id','approval_id','generation','plan_digest','reserved_bytes','reserved_recipient_cost','quota_scopes_json','owner_account_id','initiator_account_id','copilot','expires_at');

CREATE FUNCTION public.notify_monotone() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF TG_TABLE_NAME = 'notify_draft_quota' THEN
    IF NEW.window_epoch < OLD.window_epoch OR (NEW.window_epoch = OLD.window_epoch AND NEW.window_created < OLD.window_created) THEN
      RAISE EXCEPTION 'stale epoch' USING ERRCODE = '23514';
    END IF;
  ELSIF TG_TABLE_NAME = 'notify_principal' THEN
    IF NEW.owner_auth_generation <> OLD.owner_auth_generation + (NEW.owner_account_id <> OLD.owner_account_id)::int THEN
      RAISE EXCEPTION 'owner generation' USING ERRCODE = '23514';
    END IF;
  ELSIF TG_TABLE_NAME = 'notify_approval' THEN
    IF OLD.status <> 'pending' OR NEW.status = 'pending' THEN
      RAISE EXCEPTION 'approval final' USING ERRCODE = '23514';
    END IF;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.notify_monotone() FROM PUBLIC;
CREATE TRIGGER owner_generation BEFORE UPDATE ON public.notify_principal FOR EACH ROW EXECUTE FUNCTION public.notify_monotone();
CREATE TRIGGER monotone_draft BEFORE UPDATE ON public.notify_draft_quota FOR EACH ROW EXECUTE FUNCTION public.notify_monotone();
CREATE TRIGGER approval_once BEFORE UPDATE ON public.notify_approval FOR EACH ROW EXECUTE FUNCTION public.notify_monotone();

GRANT SELECT(id, status, allowed_categories, dept) ON public.app TO sms_channel_auth_verifier;
GRANT SELECT(id, status, dept) ON public.user_account TO sms_channel_auth_verifier;
GRANT SELECT ON public.notify_order, public.notify_leg, public.notify_principal, public.notify_policy_active,
 public.notify_credential_policy, public.notify_app_budget_active, public.notify_app_budget_policy,
 public.notify_app_template_grant TO sms_channel_auth_verifier;
GRANT SELECT(credential_id, app_id, principal_id, kind, policy_id, revoked_at, expires_at, scopes, credential_daily_sms_cap)
 ON public.notify_credential TO sms_channel_auth_verifier;
GRANT UPDATE(updated_at) ON public.notify_principal, public.notify_policy_active, public.notify_app_budget_active TO sms_channel_auth_verifier;
GRANT UPDATE(revoked_reason) ON public.notify_credential TO sms_channel_auth_verifier;
GRANT UPDATE(is_active) ON public.notify_app_template_grant TO sms_channel_auth_verifier;

-- 视图所有者按主键序加共享行锁，调用方不获得旧表更新权。
CREATE VIEW public.notify_account_lock WITH (security_barrier = true) AS
 SELECT id,dept,status FROM public.user_account ORDER BY id FOR SHARE;
REVOKE ALL ON public.notify_account_lock FROM PUBLIC;
GRANT SELECT ON public.notify_account_lock TO sms_notify_writer,sms_channel_auth_verifier;

CREATE FUNCTION public.lock_notify_authority(p_leg_id uuid) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE k record;
BEGIN
  SELECT o.app_id, o.principal_id, o.policy_id, o.credential_id, l.template_id, l.template_kind, l.template_version, l.channel
    INTO STRICT k
    FROM public.notify_leg l JOIN public.notify_order o USING (order_id)
   WHERE l.leg_id = p_leg_id;
  PERFORM 1 FROM public.notify_account_lock u WHERE u.id IN (
    SELECT p.owner_account_id FROM public.notify_principal p
      WHERE p.app_id=k.app_id AND p.principal_id=k.principal_id
    UNION ALL SELECT o.initiator_id FROM public.notify_order o
      JOIN public.notify_leg l USING(order_id) WHERE l.leg_id=p_leg_id
  ) ORDER BY u.id;
  IF k.channel = 'sms' THEN
    PERFORM 1 FROM public.notify_app_budget_active WHERE app_id = k.app_id FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'budget missing' USING ERRCODE = '42501'; END IF;
  END IF;
  PERFORM 1 FROM public.notify_principal WHERE app_id = k.app_id AND principal_id = k.principal_id FOR SHARE;
  PERFORM 1 FROM public.notify_policy_active WHERE app_id = k.app_id AND policy_id = k.policy_id FOR SHARE;
  PERFORM 1 FROM public.notify_credential WHERE credential_id = k.credential_id FOR SHARE;
  IF k.template_id IS NOT NULL THEN
    PERFORM 1 FROM public.notify_app_template_grant g
     WHERE (g.app_id, g.template_kind, g.template_id, g.version, g.channel)
         = (k.app_id, k.template_kind, k.template_id, k.template_version, k.channel)
       FOR SHARE;
  END IF;
END $$;
ALTER FUNCTION public.lock_notify_authority(uuid) OWNER TO sms_channel_auth_verifier;
REVOKE ALL ON FUNCTION public.lock_notify_authority(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.lock_notify_authority(uuid) TO sms_channel_definer, sms_accept;

CREATE FUNCTION public.verify_channel_leg_live_auth(p_leg_id uuid)
RETURNS TABLE(is_allowed boolean, deny_code varchar(32), effective_policy_version bigint, hard_deadline timestamptz)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE now_ts timestamptz := clock_timestamp();
BEGIN
  RETURN QUERY WITH facts AS (
    SELECT v.active_version AS ver,
      LEAST(l.hard_expires_at, o.expires_at, o.auth_expires_at, c.expires_at, o.otp_expires_at) AS deadline,
      (a.status = 1 AND u.status = 1 AND u.dept <> '' AND u.dept=a.dept AND p.is_active
       AND (o.issuer = 'service_direct' AND p.kind='standard_service' AND NOT p.require_initiator
         OR o.issuer = p.host_issuer AND p.require_initiator = o.copilot)
       AND (NOT o.copilot OR EXISTS (SELECT FROM public.user_account actor
           WHERE actor.id=o.initiator_id AND actor.status=1 AND actor.dept=a.dept)) AND c.revoked_at IS NULL AND
       p.owner_auth_generation = o.owner_auth_generation AND v.active_version = o.policy_version AND
       'send' = ANY(c.scopes) AND o.category = ANY(regexp_split_to_array(a.allowed_categories, '\s*,\s*')) AND
       l.channel = ANY(cp.allowed_channels) AND o.category = ANY(cp.allowed_categories) AND o.lane = ANY(cp.allowed_lanes) AND
       o.overall_status::text IN ('queued', 'dispatching') AND o.payload_erased_at IS NULL AND l.payload_erased_at IS NULL AND
       (o.category <> 'verify' OR (l.channel = 'sms' AND p.kind = 'standard_service' AND o.otp_expires_at IS NOT NULL)) AND
       ((l.template_id IS NULL AND p.kind = 'standard_service' AND o.category = 'notice' AND l.channel <> 'sms'
         AND cp.allow_inline_map -> l.channel::text = 'true'::jsonb)
        OR (g.is_active AND g.content_digest = l.template_digest AND g.category = o.category)) AND
       (l.channel <> 'sms' OR (o.allow_sms AND o.quota_cost_expected BETWEEN 1 AND o.max_sms_segments
         AND bp.daily_auto_sms_limit > 0 AND cp.principal_auto_sms_daily_segments > 0
         AND COALESCE(c.credential_daily_sms_cap, 1) > 0 AND (o.issuer <> 'service_direct' OR
              (p.kind = 'standard_service' AND cp.allow_service_auto_sms))))
      ) AS valid
    FROM public.notify_leg l
    JOIN public.notify_order o USING (order_id)
    JOIN public.app a ON a.id = o.app_id
    JOIN public.notify_principal p ON (p.app_id, p.principal_id, p.active_policy_id) = (o.app_id, o.principal_id, o.policy_id)
    JOIN public.user_account u ON u.id = p.owner_account_id
    JOIN public.notify_credential c ON (c.app_id, c.principal_id, c.credential_id, c.policy_id) = (o.app_id, o.principal_id, o.credential_id, o.policy_id)
    JOIN public.notify_policy_active v ON (v.app_id, v.policy_id) = (o.app_id, o.policy_id)
    JOIN public.notify_credential_policy cp ON (cp.app_id, cp.policy_id, cp.version) = (v.app_id, v.policy_id, v.active_version)
    LEFT JOIN public.notify_app_budget_active b ON b.app_id = o.app_id
    LEFT JOIN public.notify_app_budget_policy bp ON (bp.app_id, bp.version) = (b.app_id, b.active_version)
    LEFT JOIN public.notify_app_template_grant g
      ON (g.app_id, g.template_kind, g.template_id, g.version, g.channel)
       = (o.app_id, l.template_kind, l.template_id, l.template_version, l.channel)
    WHERE l.leg_id = p_leg_id
  )
  SELECT (valid IS TRUE AND now_ts < deadline),
    CASE WHEN valid IS NOT TRUE THEN 'AUTH_REVOKED' WHEN now_ts >= deadline THEN 'EXPIRED' END::varchar,
    ver, deadline FROM facts;
  IF NOT FOUND THEN RETURN QUERY SELECT false, 'MISSING'::varchar, NULL::bigint, NULL::timestamptz; END IF;
END $$;
ALTER FUNCTION public.verify_channel_leg_live_auth(uuid) OWNER TO sms_channel_auth_verifier;
REVOKE ALL ON FUNCTION public.verify_channel_leg_live_auth(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.verify_channel_leg_live_auth(uuid) TO sms_channel_definer;

-- 来源行始终可见。关联丢失、授权撤销或状态不符时只关闭出站，不能把桥接批变成原生批。
-- 视图不会向 v1 角色开放验权函数、原始授权行或其他业务列。两处事实表达式由测试逐字对照。
CREATE VIEW public.v_bridged_sms_batches
WITH (security_barrier = true) AS
SELECT src.sms_batch_id, src.app_id, src.origin,
  COALESCE((
    WITH facts AS (
    SELECT v.active_version AS ver,
      LEAST(l.hard_expires_at, o.expires_at, o.auth_expires_at, c.expires_at, o.otp_expires_at) AS deadline,
      (a.status = 1 AND u.status = 1 AND u.dept <> '' AND u.dept=a.dept AND p.is_active
       AND (o.issuer = 'service_direct' AND p.kind='standard_service' AND NOT p.require_initiator
         OR o.issuer = p.host_issuer AND p.require_initiator = o.copilot)
       AND (NOT o.copilot OR EXISTS (SELECT FROM public.user_account actor
           WHERE actor.id=o.initiator_id AND actor.status=1 AND actor.dept=a.dept)) AND c.revoked_at IS NULL AND
       p.owner_auth_generation = o.owner_auth_generation AND v.active_version = o.policy_version AND
       'send' = ANY(c.scopes) AND o.category = ANY(regexp_split_to_array(a.allowed_categories, '\s*,\s*')) AND
       l.channel = ANY(cp.allowed_channels) AND o.category = ANY(cp.allowed_categories) AND o.lane = ANY(cp.allowed_lanes) AND
       o.overall_status::text IN ('queued', 'dispatching') AND o.payload_erased_at IS NULL AND l.payload_erased_at IS NULL AND
       (o.category <> 'verify' OR (l.channel = 'sms' AND p.kind = 'standard_service' AND o.otp_expires_at IS NOT NULL)) AND
       ((l.template_id IS NULL AND p.kind = 'standard_service' AND o.category = 'notice' AND l.channel <> 'sms'
         AND cp.allow_inline_map -> l.channel::text = 'true'::jsonb)
        OR (g.is_active AND g.content_digest = l.template_digest AND g.category = o.category)) AND
       (l.channel <> 'sms' OR (o.allow_sms AND o.quota_cost_expected BETWEEN 1 AND o.max_sms_segments
         AND bp.daily_auto_sms_limit > 0 AND cp.principal_auto_sms_daily_segments > 0
         AND COALESCE(c.credential_daily_sms_cap, 1) > 0 AND (o.issuer <> 'service_direct' OR
              (p.kind = 'standard_service' AND cp.allow_service_auto_sms))))
      ) AS valid
    FROM public.notify_leg l
    JOIN public.notify_order o USING (order_id)
    JOIN public.app a ON a.id = o.app_id
    JOIN public.notify_principal p ON (p.app_id, p.principal_id, p.active_policy_id) = (o.app_id, o.principal_id, o.policy_id)
    JOIN public.user_account u ON u.id = p.owner_account_id
    JOIN public.notify_credential c ON (c.app_id, c.principal_id, c.credential_id, c.policy_id) = (o.app_id, o.principal_id, o.credential_id, o.policy_id)
    JOIN public.notify_policy_active v ON (v.app_id, v.policy_id) = (o.app_id, o.policy_id)
    JOIN public.notify_credential_policy cp ON (cp.app_id, cp.policy_id, cp.version) = (v.app_id, v.policy_id, v.active_version)
    LEFT JOIN public.notify_app_budget_active b ON b.app_id = o.app_id
    LEFT JOIN public.notify_app_budget_policy bp ON (bp.app_id, bp.version) = (b.app_id, b.active_version)
    LEFT JOIN public.notify_app_template_grant g
      ON (g.app_id, g.template_kind, g.template_id, g.version, g.channel)
       = (o.app_id, l.template_kind, l.template_id, l.template_version, l.channel)
    JOIN public.notify_sms_bridge_map m ON (m.leg_id, m.activation_generation) =
         (l.leg_id, l.activation_generation)
    WHERE m.sms_batch_id=src.sms_batch_id AND o.app_id=src.app_id
      AND l.channel='sms' AND l.status::text IN ('dispatched_sms','balance_blocked')
      AND m.recipient_ref=l.recipient_ref AND m.hard_expires_at=src.hard_expires_at
    )
    SELECT LEAST(src.hard_expires_at, deadline) FROM facts WHERE valid IS TRUE
  ), '-infinity'::timestamptz) AS hard_expires_at
FROM public.notify_bridged_sms_batches src;
REVOKE ALL ON public.notify_bridged_sms_batches FROM PUBLIC;
REVOKE ALL ON public.v_bridged_sms_batches FROM PUBLIC;
GRANT SELECT ON public.v_bridged_sms_batches TO sms_accept, sms_send, sms_callback, sms_export;

GRANT SELECT ON public.notify_order, public.notify_leg, public.notify_leg_target_secret, public.notify_leg_attempt,
 public.notify_target_pacer, public.notify_outbox TO sms_channel_definer;
GRANT UPDATE(updated_at) ON public.notify_order TO sms_channel_definer;
GRANT UPDATE(status, lease_id, lease_epoch, lease_until, updated_at) ON public.notify_leg TO sms_channel_definer;
GRANT INSERT, UPDATE(invoke_started_at, finished_at, renew_count, current_phase, outcome, reason_code, provider_ref, cooldown_until, version)
 ON public.notify_leg_attempt TO sms_channel_definer;
GRANT INSERT ON public.notify_channel_attempt_evidence TO sms_channel_definer;
GRANT UPDATE(active_attempt_id, active_lease_until, last_started_at, last_finished_at, cooldown_until, recent_starts_ms, updated_at)
 ON public.notify_target_pacer TO sms_channel_definer;
GRANT UPDATE(status, lease_id, not_before, next_check_at) ON public.notify_outbox TO sms_channel_definer;

CREATE FUNCTION public.claim_channel_task(p_outbox_id uuid, p_resource_id uuid, p_generation int, p_worker_id varchar(64))
RETURNS TABLE(
  attempt_id uuid, leg_id uuid, lease_id uuid, lease_epoch bigint, lease_until timestamptz,
  channel varchar(16), provider_bucket_id varchar(64), app_id bigint, order_id uuid, recipient_ref varchar(64),
  target_ciphertext bytea, wrapped_target_dek bytea, target_nonce bytea, aad_version smallint, enc_key_version smallint,
  key_id varchar(32), policy_version bigint, owner_auth_generation bigint, hard_deadline timestamptz
)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE l public.notify_leg%ROWTYPE; o public.notify_order%ROWTYPE; w public.notify_outbox%ROWTYPE;
 a record; t timestamptz; lid uuid := gen_random_uuid(); aid uuid := gen_random_uuid();
BEGIN
  IF session_user <> 'sms_channel' OR p_worker_id IS NULL OR p_worker_id !~ '^[a-zA-Z0-9_.-]{1,64}$' THEN
    RAISE insufficient_privilege;
  END IF;
  SELECT * INTO w FROM public.notify_outbox x
   WHERE x.id = p_outbox_id AND x.kind = 'channel_attempt'
     AND x.resource_id = p_resource_id AND x.generation = p_generation AND x.status IN ('leased', 'published');
  IF NOT FOUND THEN RETURN; END IF;
  PERFORM public.lock_notify_authority(p_resource_id);
  SELECT h.* INTO o FROM public.notify_order h JOIN public.notify_leg g ON g.order_id = h.order_id
   WHERE g.leg_id = p_resource_id FOR SHARE OF h;
  SELECT * INTO l FROM public.notify_leg g
   WHERE g.leg_id = p_resource_id AND g.activation_generation = p_generation
     AND g.status = 'ready' AND g.channel <> 'sms' FOR UPDATE;
  IF NOT FOUND OR EXISTS (
    SELECT FROM public.notify_leg_attempt z
     WHERE z.leg_id = p_resource_id AND (z.finished_at IS NULL OR z.outcome = 'unknown_after_invoke')
  ) THEN RETURN; END IF;
  IF NOT EXISTS (SELECT FROM public.notify_leg_target_secret s WHERE s.leg_id = l.leg_id) THEN
    RAISE EXCEPTION 'MISSING_ENVELOPE';
  END IF;
  INSERT INTO public.notify_leg_attempt(
    attempt_id, leg_id, lease_epoch, provider_bucket_id, current_phase, outbox_id, generation, task_seq, worker_id, lease_id
  ) VALUES (aid, l.leg_id, l.lease_epoch + 1, l.provider_bucket_id, 'claimed', w.id, w.generation, w.task_seq, p_worker_id, lid);
  SELECT * INTO STRICT w FROM public.notify_outbox x
   WHERE x.id = p_outbox_id AND x.kind = 'channel_attempt'
     AND x.resource_id = p_resource_id AND x.generation = p_generation AND x.status IN ('leased', 'published') FOR UPDATE;
  SELECT * INTO a FROM public.verify_channel_leg_live_auth(l.leg_id);
  t := clock_timestamp();
  IF NOT a.is_allowed OR t >= LEAST(a.hard_deadline, w.expires_at) OR t < w.not_before THEN
    RAISE insufficient_privilege;
  END IF;
  UPDATE public.notify_leg g
     SET status = 'executing', lease_id = lid, lease_epoch = g.lease_epoch + 1,
         lease_until = LEAST(t + interval '30 seconds', a.hard_deadline, w.expires_at), updated_at = t
   WHERE g.leg_id = l.leg_id RETURNING g.* INTO l;
  RETURN QUERY
    SELECT aid, l.leg_id, lid, l.lease_epoch, l.lease_until, l.channel, l.provider_bucket_id,
           o.app_id, o.order_id, s.recipient_ref, s.target_ciphertext, s.wrapped_target_dek, s.target_nonce,
           s.aad_version, s.enc_key_version, s.key_id, o.policy_version, o.owner_auth_generation, LEAST(a.hard_deadline, w.expires_at)
      FROM public.notify_leg_target_secret s WHERE s.leg_id = l.leg_id;
END $$;

CREATE FUNCTION public.renew_channel_lease(p_leg_id uuid, p_lease_id uuid, p_lease_epoch bigint)
RETURNS timestamptz LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE l public.notify_leg%ROWTYPE; z public.notify_leg_attempt%ROWTYPE; a record; end_at timestamptz;
BEGIN
  IF session_user <> 'sms_channel' THEN RAISE insufficient_privilege; END IF;
  PERFORM public.lock_notify_authority(p_leg_id);
  PERFORM 1 FROM public.notify_order h JOIN public.notify_leg g USING (order_id) WHERE g.leg_id = p_leg_id FOR SHARE OF h;
  SELECT * INTO STRICT l FROM public.notify_leg
   WHERE leg_id = p_leg_id AND status = 'executing' AND lease_id = p_lease_id AND lease_epoch = p_lease_epoch FOR UPDATE;
  SELECT * INTO STRICT z FROM public.notify_leg_attempt
   WHERE leg_id = p_leg_id AND lease_epoch = p_lease_epoch
     AND lease_id = p_lease_id AND renew_count < 2 AND current_phase = 'claimed' FOR UPDATE;
  SELECT * INTO a FROM public.verify_channel_leg_live_auth(p_leg_id);
  SELECT LEAST(l.lease_until + interval '15 seconds', a.hard_deadline, x.expires_at)
    INTO end_at FROM public.notify_outbox x WHERE x.id = z.outbox_id AND x.status IN ('leased', 'published');
  IF NOT a.is_allowed OR end_at IS NULL OR clock_timestamp() >= l.lease_until OR end_at <= l.lease_until THEN
    RAISE no_data_found;
  END IF;
  UPDATE public.notify_leg_attempt SET renew_count = renew_count + 1 WHERE attempt_id = z.attempt_id;
  UPDATE public.notify_leg SET lease_until = end_at WHERE leg_id = p_leg_id;
  RETURN end_at;
END $$;

CREATE FUNCTION public.begin_channel_invoke(p_leg_id uuid, p_lease_id uuid, p_lease_epoch bigint, p_attempt_id uuid)
RETURNS TABLE(decision text, invoke_started_at timestamptz, hard_deadline timestamptz, retry_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE l public.notify_leg%ROWTYPE; z public.notify_leg_attempt%ROWTYPE; p public.notify_target_pacer%ROWTYPE;
 w public.notify_outbox%ROWTYPE; a record; t timestamptz; ms bigint; recent bigint[]; due timestamptz; cutoff timestamptz;
BEGIN
  IF session_user <> 'sms_channel' THEN RAISE insufficient_privilege; END IF;
  PERFORM public.lock_notify_authority(p_leg_id);
  PERFORM 1 FROM public.notify_order h JOIN public.notify_leg g USING (order_id) WHERE g.leg_id = p_leg_id FOR SHARE OF h;
  SELECT * INTO STRICT l FROM public.notify_leg
   WHERE leg_id = p_leg_id AND lease_id = p_lease_id AND lease_epoch = p_lease_epoch AND status = 'executing' FOR UPDATE;
  SELECT * INTO STRICT z FROM public.notify_leg_attempt x
   WHERE x.attempt_id = p_attempt_id AND x.leg_id = p_leg_id AND x.lease_id = p_lease_id
     AND x.lease_epoch = p_lease_epoch AND x.generation = l.activation_generation FOR UPDATE;
  IF z.current_phase <> 'claimed' OR EXISTS (
    SELECT FROM public.notify_leg_attempt h
     WHERE h.leg_id = p_leg_id AND h.invoke_started_at IS NOT NULL AND (h.finished_at IS NULL OR h.outcome = 'unknown_after_invoke')
  ) THEN RAISE unique_violation; END IF;
  SELECT * INTO STRICT p FROM public.notify_target_pacer WHERE provider_bucket_id = l.provider_bucket_id FOR UPDATE;
  SELECT * INTO STRICT w FROM public.notify_outbox
   WHERE id = z.outbox_id AND resource_id = l.leg_id
     AND kind = 'channel_attempt' AND task_seq = z.task_seq AND generation = z.generation AND status IN ('leased', 'published') FOR UPDATE;
  SELECT * INTO a FROM public.verify_channel_leg_live_auth(p_leg_id);
  t := clock_timestamp(); cutoff := LEAST(l.lease_until, w.expires_at, a.hard_deadline);
  IF NOT a.is_allowed THEN RAISE insufficient_privilege; END IF;
  IF t >= cutoff OR t < w.not_before THEN RAISE no_data_found; END IF;
  ms := floor(extract(epoch FROM t) * 1000)::bigint;
  SELECT COALESCE(array_agg(n ORDER BY n), '{}'::bigint[]) INTO recent FROM unnest(p.recent_starts_ms) n WHERE n > ms - 60000;
  due := GREATEST(
    p.cooldown_until,
    CASE WHEN recent[cardinality(recent)] > ms THEN to_timestamp(recent[cardinality(recent)] / 1000.0) END,
    CASE WHEN cardinality(recent) >= 18 THEN to_timestamp((recent[1] + 60000) / 1000.0) END,
    CASE WHEN p.active_attempt_id IS NOT NULL THEN t + interval '1 second' END
  );
  IF due > t THEN
    UPDATE public.notify_leg_attempt
       SET current_phase = 'finished', outcome = 'deferred_before_invoke', finished_at = t, reason_code = 'PACER_DEFERRED'
     WHERE attempt_id = p_attempt_id;
    UPDATE public.notify_leg
       SET status = CASE WHEN due >= LEAST(w.expires_at, a.hard_deadline) THEN 'expired' ELSE 'ready' END,
           lease_id = NULL, lease_until = NULL, updated_at = t
     WHERE leg_id = p_leg_id;
    UPDATE public.notify_outbox
       SET status = CASE WHEN due >= LEAST(w.expires_at, a.hard_deadline) THEN 'expired' ELSE 'ready' END,
           not_before = due, next_check_at = due, lease_id = NULL
     WHERE id = w.id;
    RETURN QUERY SELECT CASE WHEN due >= LEAST(w.expires_at, a.hard_deadline) THEN 'expired' ELSE 'deferred' END, NULL::timestamptz, cutoff, due;
    RETURN;
  END IF;
  UPDATE public.notify_leg_attempt SET current_phase = 'invoke_started', invoke_started_at = t WHERE attempt_id = p_attempt_id;
  INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, executor_role, correlation_id)
  VALUES (p_attempt_id, 1, 'invoke_started', session_user, p_attempt_id::text);
  UPDATE public.notify_target_pacer
     SET active_attempt_id = p_attempt_id, active_lease_until = cutoff, last_started_at = t,
         recent_starts_ms = array_append(recent, ms), updated_at = t
   WHERE provider_bucket_id = l.provider_bucket_id;
  RETURN QUERY SELECT 'invoke'::text, t, cutoff, NULL::timestamptz;
END $$;

CREATE FUNCTION public.finish_channel_attempt(
  p_leg_id uuid, p_lease_id uuid, p_lease_epoch bigint, p_attempt_id uuid,
  p_outcome varchar(32), p_reason_code varchar(48), p_provider_ref varchar(128), p_detail_digest char(64)
)
RETURNS TABLE(final_leg_status varchar(24), cooldown_until timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE l public.notify_leg%ROWTYPE; z public.notify_leg_attempt%ROWTYPE; p public.notify_target_pacer%ROWTYPE;
 t timestamptz; until_ts timestamptz; result varchar(24); outcome_v text;
BEGIN
  IF session_user <> 'sms_channel' THEN RAISE insufficient_privilege; END IF;
  IF p_outcome IS NULL OR p_reason_code IS NULL OR (p_outcome, p_reason_code) NOT IN (
       ('delivered','VERIFIED_RECEIPT'), ('accepted_by_provider','PROVIDER_OK'), ('rejected_safe','PROVIDER_NOT_ACCEPTED'),
       ('rejected_policy','POLICY_DENIED'), ('rejected_policy','POST_CHECK_FAILED'), ('aborted_pre_socket_stall','LOCAL_STALL'), ('unknown_after_invoke','RESULT_UNKNOWN')
     )
     OR (p_reason_code='POST_CHECK_FAILED' AND p_provider_ref IS NOT NULL)
     OR (p_provider_ref IS NOT NULL AND p_provider_ref !~ '^[a-f0-9]{64}$')
     OR p_detail_digest IS NULL OR p_detail_digest::text !~ '^[a-f0-9]{64}$' THEN
    RAISE invalid_parameter_value;
  END IF;
  SELECT * INTO STRICT l FROM public.notify_leg WHERE leg_id = p_leg_id FOR UPDATE;
  SELECT * INTO STRICT z FROM public.notify_leg_attempt
   WHERE attempt_id = p_attempt_id AND leg_id = p_leg_id
     AND lease_id = p_lease_id AND lease_epoch = p_lease_epoch AND invoke_started_at IS NOT NULL FOR UPDATE;
  SELECT * INTO STRICT p FROM public.notify_target_pacer WHERE provider_bucket_id = z.provider_bucket_id FOR UPDATE;
  IF z.finished_at IS NOT NULL THEN
    IF z.outcome='unknown_after_invoke' AND z.reason_code IS DISTINCT FROM p_reason_code THEN
      INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, reason_code, detail_digest, executor_role, correlation_id)
      VALUES (p_attempt_id, 3, 'late_reported', p_reason_code, p_detail_digest, session_user, p_attempt_id::text)
      ON CONFLICT DO NOTHING;
    ELSIF z.reason_code IS DISTINCT FROM p_reason_code OR z.provider_ref IS DISTINCT FROM p_provider_ref THEN
      RAISE unique_violation;
    END IF;
    RETURN QUERY SELECT l.status, z.cooldown_until; RETURN;
  END IF;
  t := clock_timestamp();
  IF l.status <> 'executing' OR (l.lease_id, l.lease_epoch) IS DISTINCT FROM (p_lease_id, p_lease_epoch)
     OR t >= l.lease_until OR p.active_attempt_id IS DISTINCT FROM p_attempt_id THEN
    INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, reason_code, detail_digest, executor_role, correlation_id)
    VALUES (p_attempt_id, 3, 'late_reported', p_reason_code, p_detail_digest, session_user, p_attempt_id::text) ON CONFLICT DO NOTHING;
    RETURN QUERY SELECT l.status, p.cooldown_until; RETURN;
  END IF;
  outcome_v := CASE WHEN p_outcome = 'aborted_pre_socket_stall' THEN 'unknown_after_invoke' ELSE p_outcome END;
  result := CASE WHEN outcome_v = 'unknown_after_invoke' THEN 'unknown_pending' ELSE outcome_v END;
  until_ts := GREATEST(p.last_started_at, t) + interval '3334 ms';
  UPDATE public.notify_leg_attempt
     SET current_phase = 'finished', finished_at = t, outcome = outcome_v, reason_code = p_reason_code,
         provider_ref = p_provider_ref, cooldown_until = until_ts
   WHERE attempt_id = p_attempt_id;
  UPDATE public.notify_leg SET status = result, lease_id = NULL, lease_until = NULL, updated_at = t WHERE leg_id = p_leg_id;
  UPDATE public.notify_target_pacer
     SET active_attempt_id = NULL, active_lease_until = NULL, last_finished_at = t, cooldown_until = until_ts, updated_at = t
   WHERE provider_bucket_id = z.provider_bucket_id AND active_attempt_id = p_attempt_id;
  -- 同一桶只允许一次外呼。把本轮冷却同步到仍在排队的同桶工作，
  -- 防止派发后占用 Redis 窗口才发现冷却未结束。新到任务仍由 begin 复核。
  -- 所有 outbox 行在同一层按 UUID 升序加锁，再追加证据。禁止推早已有重试时间。
  WITH locked AS MATERIALIZED (
    SELECT x.id
      FROM public.notify_outbox x JOIN public.notify_leg peer ON peer.leg_id = x.resource_id
     WHERE x.kind = 'channel_attempt' AND (
       (x.id = z.outbox_id AND x.resource_id = p_leg_id AND x.generation = z.generation
        AND x.task_seq = z.task_seq AND x.status IN ('leased','published'))
       OR (x.status = 'ready' AND x.expires_at > t AND x.next_check_at < until_ts
           AND x.not_before < until_ts AND peer.status = 'ready'
           AND peer.provider_bucket_id = z.provider_bucket_id
           AND peer.activation_generation = x.generation)
     )
     ORDER BY x.id FOR UPDATE OF x
  ), shifted AS (
    UPDATE public.notify_outbox x
       SET next_check_at = LEAST(until_ts, x.expires_at)
      FROM locked b WHERE b.id = x.id AND b.id <> z.outbox_id
       AND x.status = 'ready' AND x.next_check_at < LEAST(until_ts, x.expires_at)
  )
  UPDATE public.notify_outbox x SET status = 'done', lease_id = NULL
    FROM locked b WHERE b.id = x.id AND x.id = z.outbox_id AND x.status IN ('leased','published');
  IF NOT FOUND THEN RAISE EXCEPTION 'work unit mismatch'; END IF;
  INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, reason_code, detail_digest, executor_role, correlation_id)
  VALUES (p_attempt_id, 2, 'finished', p_reason_code, p_detail_digest, session_user, p_attempt_id::text);
  RETURN QUERY SELECT result, until_ts;
END $$;

-- P0-1 Closure: Fenced reaper for lost publishes, crashed pre-invoke claims, and post-invoke lease timeouts.
-- Strictly follows Stage 1 -> 3.1 -> 3.3 -> 3.5 -> 4.5 -> 5.5 -> 5.6 lock order after unlocked outbox lookup.
CREATE FUNCTION public.reap_channel_attempt(p_outbox_id uuid, p_process_fenced boolean DEFAULT false)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE v_leg_id uuid; l public.notify_leg%ROWTYPE; z public.notify_leg_attempt%ROWTYPE;
 p public.notify_target_pacer%ROWTYPE; w public.notify_outbox%ROWTYPE; a record;
 has_attempt boolean; t timestamptz; until_ts timestamptz; next_leg varchar(24);
BEGIN
  IF session_user <> 'sms_scheduler' OR p_process_fenced IS DISTINCT FROM false THEN
    -- 本版没有跨进程可信死亡证明。即使调度者传 true 也不得提前释放。
    RAISE insufficient_privilege;
  END IF;
  SELECT resource_id INTO v_leg_id
    FROM public.notify_outbox
   WHERE id = p_outbox_id AND kind = 'channel_attempt' AND (status IN ('leased', 'published') OR
     (status='ready' AND expires_at <= clock_timestamp()));
  IF NOT FOUND THEN RETURN 'closed'; END IF;
  PERFORM public.lock_notify_authority(v_leg_id);
  PERFORM 1 FROM public.notify_order h JOIN public.notify_leg g USING (order_id) WHERE g.leg_id = v_leg_id FOR SHARE OF h;
  SELECT * INTO STRICT l FROM public.notify_leg WHERE leg_id = v_leg_id FOR UPDATE;
  SELECT * INTO z FROM public.notify_leg_attempt
   WHERE leg_id = v_leg_id AND outbox_id = p_outbox_id AND finished_at IS NULL
   ORDER BY lease_epoch DESC LIMIT 1 FOR UPDATE;
  has_attempt := FOUND;
  SELECT * INTO STRICT p FROM public.notify_target_pacer WHERE provider_bucket_id = l.provider_bucket_id FOR UPDATE;
  SELECT * INTO STRICT w FROM public.notify_outbox WHERE id = p_outbox_id AND kind = 'channel_attempt' FOR UPDATE;
  t := clock_timestamp();
  IF w.status NOT IN ('leased','published') AND NOT (w.status='ready' AND w.expires_at <= t) THEN
    RETURN 'closed';
  END IF;
  IF w.resource_id <> l.leg_id OR w.generation <> l.activation_generation THEN RETURN 'skip'; END IF;
  SELECT * INTO a FROM public.verify_channel_leg_live_auth(l.leg_id);

  -- Case A: Broker lost publish before consumer claim
  IF NOT has_attempt THEN
    IF l.status <> 'ready' THEN RETURN 'skip'; END IF;
    IF w.next_check_at > t AND w.expires_at > t THEN RETURN 'skip'; END IF;
    IF NOT a.is_allowed OR t >= LEAST(w.expires_at, a.hard_deadline) THEN
      next_leg := CASE WHEN NOT a.is_allowed AND t < LEAST(w.expires_at, a.hard_deadline) THEN 'rejected_policy' ELSE 'expired' END;
      UPDATE public.notify_leg SET status = next_leg, lease_id = NULL, lease_until = NULL, updated_at = t WHERE leg_id = l.leg_id;
      UPDATE public.notify_outbox
         SET status = CASE WHEN next_leg = 'expired' THEN 'expired' ELSE 'done' END, lease_id = NULL, next_check_at = t
       WHERE id = w.id;
      RETURN 'closed_unclaimed';
    END IF;
    UPDATE public.notify_outbox SET status = 'ready', lease_id = NULL, next_check_at = t WHERE id = w.id;
    RETURN 'republish';
  END IF;

  IF l.status = 'executing' AND l.lease_until > t THEN RETURN 'skip'; END IF;

  -- Case B: Claimed, crashed before begin_channel_invoke committed (zero wire activity possible)
  IF z.invoke_started_at IS NULL THEN
    UPDATE public.notify_leg_attempt
       SET current_phase = 'finished', finished_at = t, outcome = 'aborted_lease_expired', reason_code = 'EXPIRED'
     WHERE attempt_id = z.attempt_id;
    INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, reason_code, executor_role, correlation_id)
    VALUES (z.attempt_id, 2, 'reaped_uninvoked', 'EXPIRED', session_user, z.attempt_id::text) ON CONFLICT DO NOTHING;
    IF NOT a.is_allowed OR t >= LEAST(w.expires_at, a.hard_deadline) THEN
      next_leg := CASE WHEN NOT a.is_allowed AND t < LEAST(w.expires_at, a.hard_deadline) THEN 'rejected_policy' ELSE 'expired' END;
      UPDATE public.notify_leg SET status = next_leg, lease_id = NULL, lease_until = NULL, updated_at = t WHERE leg_id = l.leg_id;
      UPDATE public.notify_outbox
         SET status = CASE WHEN next_leg = 'expired' THEN 'expired' ELSE 'done' END, lease_id = NULL, next_check_at = t
       WHERE id = w.id;
      RETURN 'closed_uninvoked';
    END IF;
    UPDATE public.notify_leg SET status = 'ready', lease_id = NULL, lease_until = NULL, updated_at = t WHERE leg_id = l.leg_id;
    UPDATE public.notify_outbox SET status = 'ready', lease_id = NULL, next_check_at = t WHERE id = w.id;
    RETURN 'requeued_uninvoked';
  END IF;

  -- Case C: Invoked, then crashed or exceeded lease. The 12s supervisor grace period is mandatory.
  IF t < COALESCE(l.lease_until, t) + interval '12 seconds' THEN
    RETURN 'awaiting_fence';
  END IF;
  until_ts := GREATEST(p.cooldown_until, COALESCE(p.active_lease_until, l.lease_until, t), t) + interval '3334 ms';
  UPDATE public.notify_leg_attempt
     SET current_phase = 'finished', finished_at = t, outcome = 'unknown_after_invoke',
         reason_code = 'RESULT_UNKNOWN', cooldown_until = until_ts
   WHERE attempt_id = z.attempt_id;
  INSERT INTO public.notify_channel_attempt_evidence(attempt_id, seq, phase, reason_code, executor_role, correlation_id)
  VALUES (z.attempt_id, 2, 'reaped_unknown', 'RESULT_UNKNOWN', session_user, z.attempt_id::text) ON CONFLICT DO NOTHING;
  UPDATE public.notify_leg SET status = 'unknown_pending', lease_id = NULL, lease_until = NULL, updated_at = t WHERE leg_id = l.leg_id;
  IF p.active_attempt_id IS DISTINCT FROM z.attempt_id THEN
    RAISE EXCEPTION 'pacer ownership mismatch';
  END IF;
  UPDATE public.notify_target_pacer
     SET active_attempt_id = NULL, active_lease_until = NULL, last_finished_at = t, cooldown_until = until_ts, updated_at = t
   WHERE provider_bucket_id = l.provider_bucket_id;
  UPDATE public.notify_outbox SET status = 'done', lease_id = NULL, next_check_at = t WHERE id = w.id;
  RETURN 'fenced_unknown_pending';
END $$;

DO $secure$
DECLARE fn regprocedure;
BEGIN
  FOREACH fn IN ARRAY ARRAY[
    'public.claim_channel_task(uuid,uuid,integer,character varying)'::regprocedure,
    'public.renew_channel_lease(uuid,uuid,bigint)'::regprocedure,
    'public.begin_channel_invoke(uuid,uuid,bigint,uuid)'::regprocedure,
    'public.finish_channel_attempt(uuid,uuid,bigint,uuid,character varying,character varying,character varying,character)'::regprocedure
  ] LOOP
    EXECUTE format('ALTER FUNCTION %s OWNER TO sms_channel_definer', fn);
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', fn);
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO sms_channel', fn);
  END LOOP;
  ALTER FUNCTION public.reap_channel_attempt(uuid, boolean) OWNER TO sms_channel_definer;
  REVOKE ALL ON FUNCTION public.reap_channel_attempt(uuid, boolean) FROM PUBLIC;
  GRANT EXECUTE ON FUNCTION public.reap_channel_attempt(uuid, boolean) TO sms_scheduler;
END $secure$;

GRANT EXECUTE ON FUNCTION public.lock_notify_authority(uuid), public.verify_channel_leg_live_auth(uuid) TO sms_notify_writer;
GRANT SELECT ON public.notify_order, public.notify_leg, public.notify_leg_attempt, public.notify_app_budget_active,
 public.notify_app_budget_policy, public.notify_principal, public.notify_policy_active, public.notify_credential_policy,
 public.notify_app_template_grant, public.notify_auto_hold, public.notify_auto_app_day, public.notify_auto_principal_day,
 public.notify_bridged_sms_batches, public.notify_sms_bridge_map, public.notify_order_jti, public.notify_intent_guard,
 public.notify_callback_task, public.notify_app_callback_meta, public.notify_approval, public.notify_draft_quota,
 public.notify_sms_slot, public.notify_leg_target_secret TO sms_notify_writer;
GRANT SELECT(credential_id, credential_daily_sms_cap) ON public.notify_credential TO sms_notify_writer;
GRANT SELECT(id, app_id, batch_no, category, channel, template_id, sign_name, biz_id, quota_cost, usage_reservation_id, is_test, resend_of) ON public.sms_batch TO sms_notify_writer;
GRANT SELECT(id, created_at, batch_id) ON public.sms_message TO sms_notify_writer;
GRANT SELECT(id, app_id, category, usage_date, request_key, quota_cost, state) ON public.usage_reservation TO sms_notify_writer;
GRANT SELECT(batch_id, app_id, scope_kind, scope_id, biz_id, request_hash, request_hash_key_version, fingerprint_format_version) ON public.idempotency_record TO sms_notify_writer;
GRANT SELECT(id, vendor_state) ON public.sms_template TO sms_notify_writer;
GRANT SELECT(id, name, vendor_state) ON public.sms_sign TO sms_notify_writer;
GRANT INSERT ON public.notify_auto_hold, public.notify_auto_app_day, public.notify_auto_principal_day,
 public.notify_auto_hold_day_shift, public.notify_bridged_sms_batches, public.notify_sms_bridge_map,
 public.notify_approval, public.notify_draft_quota, public.notify_order_jti, public.notify_callback_task, public.notify_outbox TO sms_notify_writer;
GRANT DELETE ON public.notify_sms_slot, public.notify_leg_target_secret TO sms_notify_writer;
GRANT UPDATE(state, shanghai_date, migration_seq, app_budget_version, release_reason, guard_xid, bridge_usage_key, updated_at)
 ON public.notify_auto_hold TO sms_notify_writer;
GRANT UPDATE(held, committed) ON public.notify_auto_app_day, public.notify_auto_principal_day TO sms_notify_writer;
GRANT UPDATE(status, lease_until, lease_id, bridged_at, payload_erased_at, payload_erase_reason, erase_policy_version, updated_at)
 ON public.notify_leg TO sms_notify_writer;
GRANT UPDATE(auth_expires_at, overall_status, result_version, result_digest, failure_code, state_version,
             terminal_at, payload_expires_at, payload_erased_at, payload_erase_reason, erase_policy_version, updated_at)
 ON public.notify_order TO sms_notify_writer;
GRANT UPDATE(active_pending, active_bytes, active_recipient_cost, window_epoch, window_created) ON public.notify_draft_quota TO sms_notify_writer;
GRANT UPDATE(status, approver_account_id, decided_at, quota_released) ON public.notify_approval TO sms_notify_writer;
GRANT UPDATE(lookup_attempts_used, next_lookup_at, state_version) ON public.notify_intent_guard TO sms_notify_writer;
GRANT UPDATE(updated_at) ON public.notify_app_callback_meta TO sms_notify_writer;

CREATE FUNCTION public.notify_usage_key(a bigint, b varchar, d date) RETURNS text
LANGUAGE sql STABLE STRICT SET search_path = pg_catalog AS $$
  SELECT 'acceptance:v2:' || encode(sha256(convert_to('sms-platform:usage-request:v2', 'UTF8') || decode('00', 'hex') ||
         convert_to('notify_bridge:' || a::text, 'UTF8') || decode('00', 'hex') || convert_to(b, 'UTF8')), 'hex')
         || ':' || to_char(d, 'YYYYMMDD')
$$;
REVOKE ALL ON FUNCTION public.notify_usage_key(bigint, varchar, date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_usage_key(bigint, varchar, date) TO sms_notify_writer, sms_accept;

CREATE FUNCTION public.notify_prepare_sms(
  lid uuid, gen int, lease uuid, epoch bigint, hid uuid, fp text, kv int, mode text DEFAULT 'save'
) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; l public.notify_leg%ROWTYPE; h public.notify_auto_hold%ROWTYPE;
 al int; pl int; av bigint; d date; old_d date; n int; valid boolean; existing boolean; t timestamptz;
BEGIN
  IF session_user <> 'sms_accept' OR mode IS NULL OR mode NOT IN ('inspect','save','filtered','release','blacklist','frequency','quota','post_check') THEN
    RAISE insufficient_privilege;
  END IF;
  PERFORM public.lock_notify_authority(lid);
  SELECT x.* INTO STRICT o FROM public.notify_order x JOIN public.notify_leg y USING (order_id) WHERE y.leg_id = lid FOR UPDATE OF x;
  SELECT * INTO STRICT l FROM public.notify_leg
   WHERE leg_id = lid AND channel = 'sms' AND status = 'bridging'
     AND lease_id = lease AND lease_epoch = epoch AND activation_generation = gen FOR UPDATE;
  SELECT * INTO h FROM public.notify_auto_hold WHERE leg_id = lid AND activation_generation = gen FOR UPDATE;
  existing := FOUND; t := clock_timestamp(); d := (t AT TIME ZONE 'Asia/Shanghai')::date; n := o.quota_cost_expected;
  IF mode='inspect' THEN
    IF l.lease_until<=t OR hid IS NULL OR (existing AND (h.hold_id<>hid OR h.state<>'held')) THEN
      RAISE EXCEPTION 'invalid lease' USING ERRCODE='P6001';
    END IF;
    SELECT is_allowed INTO valid FROM public.verify_channel_leg_live_auth(lid);
    RETURN CASE WHEN valid THEN 'inspect' ELSE 'denied' END;
  END IF;
  IF l.lease_until <= t OR hid IS NULL OR kv IS NULL OR kv NOT BETWEEN 1 AND 32767 OR fp IS NULL OR fp !~ '^[0-9a-f]{64}$'
     OR n < 1 OR (SELECT count(*) FROM public.notify_leg WHERE order_id = o.order_id AND channel = 'sms') <> 1 THEN
    RAISE EXCEPTION 'stale or invalid' USING ERRCODE = 'P6001';
  END IF;
  IF existing AND (h.state <> 'held' OR (h.hold_id, h.order_id, h.app_id, h.principal_id, h.policy_version, h.cost_segments, h.bridge_request_hash, h.bridge_hash_key_version)
     IS DISTINCT FROM (hid, o.order_id, o.app_id, o.principal_id, o.policy_version, n, fp, kv)) THEN
    RAISE EXCEPTION 'hold conflict' USING ERRCODE = 'P6002';
  END IF;
  SELECT is_allowed INTO valid FROM public.verify_channel_leg_live_auth(lid);
  SELECT b.daily_auto_sms_limit, a.active_version,
         LEAST(cp.principal_auto_sms_daily_segments, c.credential_daily_sms_cap)
    INTO STRICT al, av, pl
    FROM public.notify_app_budget_active a
    JOIN public.notify_app_budget_policy b ON (b.app_id, b.version) = (a.app_id, a.active_version)
    JOIN public.notify_credential_policy cp ON (cp.app_id, cp.policy_id, cp.version) = (o.app_id, o.policy_id, o.policy_version)
    JOIN public.notify_credential c ON c.credential_id = o.credential_id
   WHERE a.app_id = o.app_id;
  old_d := COALESCE(h.shanghai_date, d);
  IF old_d > d THEN RAISE EXCEPTION 'clock rollback' USING ERRCODE = 'P6003'; END IF;
  IF existing AND (old_d < d OR mode <> 'save' OR NOT valid) AND EXISTS (
       SELECT FROM public.usage_reservation r WHERE r.request_key = public.notify_usage_key(o.app_id, h.bridge_biz_id, old_d) AND r.state <> 'released'
       UNION ALL SELECT FROM public.idempotency_record i WHERE i.scope_kind = 'notify_bridge' AND i.scope_id = o.app_id::text AND i.biz_id = h.bridge_biz_id
       UNION ALL SELECT FROM public.notify_sms_bridge_map m WHERE m.leg_id = lid AND m.activation_generation = gen
     ) THEN
    RAISE EXCEPTION 'reconcile first' USING ERRCODE = 'P6004';
  END IF;
  IF NOT existing AND valid AND mode = 'save' THEN
    INSERT INTO public.notify_auto_hold(
      hold_id, order_id, leg_id, activation_generation, app_id, principal_id, shanghai_date,
      cost_segments, state, app_budget_version, policy_version, bridge_request_hash, bridge_hash_key_version
    ) VALUES (hid, o.order_id, lid, gen, o.app_id, o.principal_id, d, n, 'held', av, o.policy_version, fp, kv)
    RETURNING * INTO h;
  END IF;
  IF NOT valid OR mode <> 'save' THEN
    INSERT INTO public.notify_recipient_outcome(order_id, leg_id, recipient_ref, outcome_status, exclusion_reason)
    VALUES (o.order_id, l.leg_id, l.recipient_ref, 'excluded', CASE
      WHEN NOT valid THEN 'POLICY_DENIED'
      WHEN mode = 'blacklist' THEN 'BLACKLISTED'
      WHEN mode = 'frequency' THEN 'FREQUENCY_LIMIT'
      WHEN mode = 'quota' THEN 'QUOTA_EXCEEDED'
      WHEN mode = 'filtered' THEN 'FILTERED'
      WHEN mode = 'post_check' THEN 'POST_CHECK_FAILED'
      ELSE 'POLICY_DENIED' END);
  END IF;
  IF existing OR (valid AND mode = 'save') THEN
    INSERT INTO public.notify_auto_app_day(app_id, shanghai_date) VALUES (o.app_id, old_d) ON CONFLICT DO NOTHING;
    PERFORM 1 FROM public.notify_auto_app_day WHERE app_id = o.app_id AND shanghai_date = old_d FOR UPDATE;
    IF old_d < d THEN
      INSERT INTO public.notify_auto_app_day(app_id, shanghai_date) VALUES (o.app_id, d) ON CONFLICT DO NOTHING;
      PERFORM 1 FROM public.notify_auto_app_day WHERE app_id = o.app_id AND shanghai_date = d FOR UPDATE;
    END IF;
    INSERT INTO public.notify_auto_principal_day(app_id, principal_id, shanghai_date) VALUES (o.app_id, o.principal_id, old_d) ON CONFLICT DO NOTHING;
    PERFORM 1 FROM public.notify_auto_principal_day WHERE app_id = o.app_id AND principal_id = o.principal_id AND shanghai_date = old_d FOR UPDATE;
    IF old_d < d THEN
      INSERT INTO public.notify_auto_principal_day(app_id, principal_id, shanghai_date) VALUES (o.app_id, o.principal_id, d) ON CONFLICT DO NOTHING;
      PERFORM 1 FROM public.notify_auto_principal_day WHERE app_id = o.app_id AND principal_id = o.principal_id AND shanghai_date = d FOR UPDATE;
    END IF;
  END IF;
  IF existing AND (old_d <> d OR NOT valid OR mode <> 'save') THEN
    UPDATE public.notify_auto_app_day SET held = held - n WHERE app_id = o.app_id AND shanghai_date = old_d AND held >= n;
    IF NOT FOUND THEN RAISE check_violation; END IF;
    UPDATE public.notify_auto_principal_day SET held = held - n WHERE app_id = o.app_id AND principal_id = o.principal_id AND shanghai_date = old_d AND held >= n;
    IF NOT FOUND THEN RAISE check_violation; END IF;
  END IF;
  IF NOT valid OR mode <> 'save' THEN
    IF existing THEN
      UPDATE public.notify_auto_hold SET state = 'released', release_reason = CASE WHEN NOT valid THEN 'AUTH_OR_BUDGET' ELSE mode END, guard_xid = NULL
       WHERE hold_id = hid AND state = 'held';
      IF NOT FOUND THEN RAISE check_violation; END IF;
    END IF;
    UPDATE public.notify_leg SET status = 'rejected_policy', lease_id = NULL, lease_until = NULL, updated_at = clock_timestamp()
     WHERE leg_id = lid AND lease_until > clock_timestamp() AND status = 'bridging';
    IF NOT FOUND THEN RAISE EXCEPTION 'lease' USING ERRCODE = 'P6001'; END IF;
    RETURN CASE WHEN NOT valid THEN 'denied' ELSE mode END;
  END IF;
  IF NOT existing OR old_d <> d THEN
    UPDATE public.notify_auto_app_day SET held = held + n WHERE app_id = o.app_id AND shanghai_date = d AND al > 0 AND held::bigint + committed + n <= al;
    IF NOT FOUND THEN RAISE EXCEPTION 'app quota' USING ERRCODE = 'P6005'; END IF;
    UPDATE public.notify_auto_principal_day SET held = held + n WHERE app_id = o.app_id AND principal_id = o.principal_id AND shanghai_date = d
       AND pl > 0 AND held::bigint + committed + n <= pl;
    IF NOT FOUND THEN RAISE EXCEPTION 'principal quota' USING ERRCODE = 'P6005'; END IF;
    IF old_d <> d THEN
      INSERT INTO public.notify_auto_hold_day_shift(hold_id, from_date, to_date, migration_seq)
      VALUES (hid, old_d, d, h.migration_seq + 1);
    END IF;
  END IF;
  t := clock_timestamp();
  IF (t AT TIME ZONE 'Asia/Shanghai')::date <> d OR t >= LEAST(l.lease_until, l.hard_expires_at, o.expires_at, o.auth_expires_at, o.otp_expires_at) THEN
    RAISE EXCEPTION 'boundary' USING ERRCODE = 'P6001';
  END IF;
  UPDATE public.notify_auto_hold
     SET shanghai_date = d, migration_seq = migration_seq + (old_d <> d)::int,
         app_budget_version = CASE WHEN old_d <> d THEN av ELSE app_budget_version END,
         bridge_usage_key = public.notify_usage_key(o.app_id, h.bridge_biz_id, d),
         guard_xid = pg_current_xact_id(), updated_at = t
   WHERE hold_id = hid AND state = 'held' AND shanghai_date = old_d;
  IF NOT FOUND THEN RAISE check_violation; END IF;
  RETURN h.bridge_biz_id;
END $$;

CREATE FUNCTION public.notify_match_sms(lid uuid, gen int, aid bigint, biz text, fp text, kv int, bid bigint)
RETURNS boolean LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
  SELECT session_user = 'sms_accept' AND EXISTS (
    SELECT FROM public.notify_auto_hold h
    JOIN public.notify_sms_bridge_map m USING (leg_id, activation_generation)
    JOIN public.notify_bridged_sms_batches s ON (s.sms_batch_id, s.app_id) = (m.sms_batch_id, h.app_id)
    JOIN public.sms_batch b ON (b.id, b.app_id, b.biz_id) = (s.sms_batch_id, s.app_id, h.bridge_biz_id)
    JOIN public.idempotency_record i ON (i.batch_id, i.app_id, i.scope_kind, i.scope_id, i.biz_id) = (b.id, b.app_id, 'notify_bridge', b.app_id::text, b.biz_id)
    JOIN public.sms_message msg ON (msg.batch_id, msg.id, msg.created_at) = (b.id, m.sms_message_id, m.sms_message_created_at)
    WHERE (h.leg_id, h.activation_generation, h.app_id, h.bridge_biz_id, h.bridge_request_hash, h.bridge_hash_key_version, b.id)
        = (lid, gen, aid, biz, fp, kv, bid)
      AND s.origin = 'v2_bridge' AND i.request_hash = fp AND i.request_hash_key_version = kv
      AND i.fingerprint_format_version = 2 AND m.quota_cost = h.cost_segments AND b.quota_cost = m.quota_cost
  )
$$;

CREATE FUNCTION public.notify_finish_sms(lid uuid, gen int, lease uuid, epoch bigint, hid uuid, bid bigint, mid bigint, mt timestamptz)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE h public.notify_auto_hold%ROWTYPE; l public.notify_leg%ROWTYPE; o public.notify_order%ROWTYPE; t timestamptz; a record;
BEGIN
  IF session_user <> 'sms_accept' THEN RAISE insufficient_privilege; END IF;
  SELECT * INTO STRICT h FROM public.notify_auto_hold
   WHERE hold_id = hid AND state = 'held' AND guard_xid = pg_current_xact_id() AND leg_id = lid AND activation_generation = gen;
  SELECT * INTO STRICT l FROM public.notify_leg WHERE leg_id = lid AND channel = 'sms';
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = h.order_id;
  IF NOT EXISTS (
    SELECT FROM public.sms_batch b
    JOIN public.usage_reservation r ON r.id = b.usage_reservation_id AND r.app_id = b.app_id AND r.category = b.category
    JOIN public.notify_app_template_grant g ON (g.app_id, g.template_kind, g.template_id, g.version, g.channel) = (b.app_id, 'sms_v1', b.template_id, l.template_version, 'sms')
    JOIN public.sms_sign s ON s.id = g.sign_id AND ('【' || s.name || '】') = b.sign_name AND s.vendor_state = 'approved'
    JOIN public.sms_template st ON st.id = b.template_id AND st.vendor_state = 'approved'
    WHERE (b.id, b.app_id, b.category, b.channel, b.template_id, b.biz_id, b.quota_cost)
        = (bid, o.app_id, o.category, 'api', l.template_id, h.bridge_biz_id, h.cost_segments)
      AND b.resend_of IS NULL AND NOT b.is_test AND r.state = 'committed' AND r.quota_cost = h.cost_segments AND r.usage_date = h.shanghai_date
      AND r.request_key = public.notify_usage_key(h.app_id, h.bridge_biz_id, h.shanghai_date)
      AND (SELECT count(*) FROM public.sms_message WHERE batch_id = bid) = 1
  ) THEN RAISE EXCEPTION 'batch or usage mismatch' USING ERRCODE = 'P6006'; END IF;
  INSERT INTO public.notify_bridged_sms_batches(sms_batch_id, app_id, hard_expires_at)
  VALUES (bid, o.app_id, LEAST(l.hard_expires_at, o.expires_at, o.auth_expires_at, o.otp_expires_at));
  INSERT INTO public.notify_sms_bridge_map(leg_id, activation_generation, sms_batch_id, recipient_ref, sms_message_id, sms_message_created_at, quota_cost, hard_expires_at)
  VALUES (lid, gen, bid, l.recipient_ref, mid, mt, h.cost_segments, LEAST(l.hard_expires_at, o.expires_at, o.auth_expires_at, o.otp_expires_at));
  IF NOT public.notify_match_sms(lid, gen, h.app_id, h.bridge_biz_id, h.bridge_request_hash, h.bridge_hash_key_version, bid) THEN
    RAISE EXCEPTION 'idempotency mismatch' USING ERRCODE = 'P6007';
  END IF;
  UPDATE public.notify_auto_app_day SET held = held - h.cost_segments, committed = committed + h.cost_segments
   WHERE app_id = h.app_id AND shanghai_date = h.shanghai_date AND held >= h.cost_segments;
  IF NOT FOUND THEN RAISE check_violation; END IF;
  UPDATE public.notify_auto_principal_day SET held = held - h.cost_segments, committed = committed + h.cost_segments
   WHERE app_id = h.app_id AND principal_id = h.principal_id AND shanghai_date = h.shanghai_date AND held >= h.cost_segments;
  IF NOT FOUND THEN RAISE check_violation; END IF;
  UPDATE public.notify_auto_hold SET state = 'committed', guard_xid = NULL, updated_at = clock_timestamp()
   WHERE hold_id = hid AND guard_xid = pg_current_xact_id() AND state = 'held';
  IF NOT FOUND THEN RAISE check_violation; END IF;
  SELECT * INTO a FROM public.verify_channel_leg_live_auth(lid);
  t := clock_timestamp();
  UPDATE public.notify_leg SET status = 'dispatched_sms', bridged_at = t, lease_id = NULL, lease_until = NULL, updated_at = t
   WHERE leg_id = lid AND status = 'bridging' AND activation_generation = gen AND lease_id = lease AND lease_epoch = epoch
     AND a.is_allowed AND t < LEAST(a.hard_deadline, lease_until) AND (t AT TIME ZONE 'Asia/Shanghai')::date = h.shanghai_date;
  IF NOT FOUND THEN RAISE EXCEPTION 'final fence' USING ERRCODE = 'P6001'; END IF;
END $$;

DO $acl$
DECLARE f regprocedure;
BEGIN
  FOREACH f IN ARRAY ARRAY[
    'public.notify_prepare_sms(uuid,int,uuid,bigint,uuid,text,int,text)'::regprocedure,
    'public.notify_match_sms(uuid,int,bigint,text,text,int,bigint)'::regprocedure,
    'public.notify_finish_sms(uuid,int,uuid,bigint,uuid,bigint,bigint,timestamptz)'::regprocedure
  ] LOOP
    EXECUTE format('ALTER FUNCTION %s OWNER TO sms_notify_writer', f);
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', f);
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO sms_accept', f);
  END LOOP;
END $acl$;

GRANT INSERT(provider_bucket_id) ON public.notify_target_pacer TO sms_notify_writer;
CREATE FUNCTION public.notify_draft(oid uuid, aid uuid, g int, action text, actor bigint DEFAULT NULL)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; a public.notify_approval%ROWTYPE; owner_id bigint; r record;
 kinds text[] := ARRAY['global','app','principal']; ids text[]; scopes jsonb; c bigint; t timestamptz;
 mx int[] := ARRAY[500, 100, 10]; mb int[] := ARRAY[33554432, 4194304, 524288];
 mc int[] := ARRAY[2000, 400, 40]; mm int[] := ARRAY[60, 20, 4];
BEGIN
  IF session_user <> 'sms_accept' OR action IS NULL OR action NOT IN ('create','approved','rejected','expired','cancelled') THEN
    RAISE insufficient_privilege;
  END IF;
  IF action IN ('approved','rejected','cancelled') THEN
    IF actor IS NULL OR NOT EXISTS (
      SELECT FROM public.audit_log h JOIN public.notify_order x ON x.order_no=h.object_id
       WHERE h.actor_subject_kind='human' AND h.actor_account_id=$5
         AND h.correlation_id=nullif(current_setting('sms.correlation_id',true),'')::uuid
         AND h.action='notify.decide' AND h.object_type='notify_order' AND x.order_id=oid
         AND h.after_val=jsonb_build_object('op',$4,'generation',g,
                    'xid',translate(pg_current_xact_id()::text,'0123456789','ghijklmnop'))
    ) THEN RAISE insufficient_privilege; END IF;
  ELSIF actor IS NOT NULL THEN RAISE insufficient_privilege;
  END IF;
  IF action='approved' THEN
    -- 先锁预算指针，再按获批模板的键序取得全部授权。尚未审批的依赖腿也须有效。
    FOR r IN SELECT l.leg_id FROM public.notify_leg l WHERE l.order_id=oid
         ORDER BY (l.channel='sms') DESC,l.template_kind COLLATE "C",l.template_id,
             l.template_version,l.channel COLLATE "C", l.leg_id
    LOOP
      PERFORM public.lock_notify_authority(r.leg_id);
    END LOOP;
  END IF;
  SELECT p.owner_account_id INTO STRICT owner_id
    FROM public.notify_principal p JOIN public.notify_order x USING (app_id, principal_id)
   WHERE x.order_id = oid FOR SHARE OF p;
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = oid AND overall_status = 'pending_approval' FOR UPDATE;
  IF o.category<>'notice' OR g<1 OR (o.copilot AND o.initiator_id IS NULL) THEN
    RAISE insufficient_privilege;
  END IF;
  IF action='cancelled' AND (actor IS DISTINCT FROM owner_id AND actor IS DISTINCT FROM o.initiator_id
        OR NOT EXISTS (SELECT FROM public.user_account u JOIN public.app a0 ON a0.id=o.app_id
          WHERE u.id=actor AND u.status=1 AND u.dept=a0.dept AND u.dept<>'')) THEN
    RAISE insufficient_privilege;
  END IF;
  ids := ARRAY['all', lpad(o.app_id::text, 20, '0'), o.principal_id::text];
  scopes := jsonb_build_array(jsonb_build_array(kinds[1], ids[1]), jsonb_build_array(kinds[2], ids[2]), jsonb_build_array(kinds[3], ids[3]));
  IF action = 'create' THEN
    IF actor IS NOT NULL THEN RAISE invalid_parameter_value; END IF;
    INSERT INTO public.notify_approval(
      approval_id, order_id, generation, owner_account_id, initiator_account_id, copilot, status,
      plan_digest, reserved_bytes, reserved_recipient_cost, quota_scopes_json, expires_at
    ) VALUES (aid, oid, g, owner_id, o.initiator_id, o.copilot, 'pending', o.plan_digest, o.payload_bytes, o.recipient_cost, scopes, o.expires_at);
  ELSE
    SELECT * INTO STRICT a FROM public.notify_approval
     WHERE approval_id = aid AND order_id = oid AND generation = g AND status = 'pending'
       AND NOT quota_released AND plan_digest = o.plan_digest AND quota_scopes_json = scopes FOR UPDATE;
    IF action = 'approved' AND (a.owner_account_id <> owner_id OR NOT EXISTS (
         SELECT FROM public.notify_principal p
          WHERE p.principal_id = o.principal_id AND p.owner_auth_generation = o.owner_auth_generation AND p.is_active
       )) THEN
      RAISE insufficient_privilege;
    END IF;
    IF action IN ('approved','rejected') AND NOT EXISTS (
         SELECT FROM public.user_account u JOIN public.app app ON app.id=o.app_id
         WHERE u.id=actor AND u.id NOT IN (owner_id,a.owner_account_id)
           AND u.id IS DISTINCT FROM o.initiator_id AND u.status=1 AND u.role='approver'
           AND u.dept<>'' AND u.dept=app.dept
       ) THEN RAISE insufficient_privilege; END IF;
    -- 截止检查和后续激活均只使用已锁定的腿，先于配额锁。
    PERFORM 1 FROM public.notify_leg WHERE order_id = oid ORDER BY leg_id FOR UPDATE;
  END IF;
  FOR k IN 1..3 LOOP
    IF action = 'create' THEN
      INSERT INTO public.notify_draft_quota(scope_kind, scope_id) VALUES (kinds[k], ids[k]) ON CONFLICT DO NOTHING;
    END IF;
    PERFORM 1 FROM public.notify_draft_quota WHERE scope_kind = kinds[k] AND scope_id = ids[k] FOR UPDATE;
    IF NOT FOUND THEN RAISE check_violation; END IF;
  END LOOP;
  t := clock_timestamp(); c := floor(extract(epoch FROM t) / 60)::bigint;
  IF (action IN ('approved', 'rejected', 'create') AND t >= o.expires_at)
     OR (action = 'expired' AND t < o.expires_at)
     OR (action IN ('approved', 'create') AND t >= o.auth_expires_at) THEN
    RAISE invalid_parameter_value;
  END IF;
  FOR k IN 1..3 LOOP
    IF action = 'create' THEN
      UPDATE public.notify_draft_quota
         SET active_pending = active_pending + 1, active_bytes = active_bytes + o.payload_bytes,
             active_recipient_cost = active_recipient_cost + o.recipient_cost,
             window_created = CASE WHEN window_epoch = c THEN window_created + 1 ELSE 1 END, window_epoch = c
       WHERE scope_kind = kinds[k] AND scope_id = ids[k] AND window_epoch <= c AND (window_epoch < c OR window_created < mm[k])
         AND active_pending < mx[k] AND active_bytes + o.payload_bytes <= mb[k] AND active_recipient_cost + o.recipient_cost <= mc[k];
    ELSE
      UPDATE public.notify_draft_quota
         SET active_pending = active_pending - 1, active_bytes = active_bytes - a.reserved_bytes,
             active_recipient_cost = active_recipient_cost - a.reserved_recipient_cost
       WHERE scope_kind = kinds[k] AND scope_id = ids[k]
         AND active_pending >= 1 AND active_bytes >= a.reserved_bytes AND active_recipient_cost >= a.reserved_recipient_cost;
    END IF;
    IF NOT FOUND THEN RAISE EXCEPTION 'quota refused or inconsistent' USING ERRCODE = 'P6008'; END IF;
  END LOOP;
  IF action <> 'create' THEN
    UPDATE public.notify_approval SET status = action, approver_account_id = CASE WHEN action IN ('approved','rejected') THEN actor END, decided_at = t, quota_released = true
     WHERE approval_id = aid AND status = 'pending' AND NOT quota_released;
    IF NOT FOUND THEN RAISE check_violation; END IF;
    IF action IN ('rejected', 'expired', 'cancelled') THEN
      UPDATE public.notify_leg
         SET status = CASE WHEN action = 'rejected' THEN 'rejected_policy' ELSE action END,
             lease_id = NULL, lease_until = NULL, updated_at = t
       WHERE order_id = oid AND status IN ('blocked_approval', 'blocked_dependency');
    END IF;
    UPDATE public.notify_order
       SET overall_status = CASE WHEN action = 'approved' THEN 'queued' ELSE action END,
           state_version = state_version + 1, updated_at = t
     WHERE order_id = oid;
    IF action='approved' THEN
      IF EXISTS (SELECT FROM public.notify_leg l WHERE l.order_id=oid
                 AND (l.status NOT IN ('blocked_approval','blocked_dependency')
                   OR (l.status='blocked_dependency')<>(l.fallback_from IS NOT NULL)))
         OR NOT EXISTS (SELECT FROM public.notify_leg WHERE order_id=oid AND status='blocked_approval')
      THEN RAISE check_violation; END IF;
      FOR r IN SELECT * FROM public.notify_leg WHERE order_id=oid ORDER BY leg_id
      LOOP
        IF (SELECT is_allowed FROM public.verify_channel_leg_live_auth(r.leg_id)) IS NOT TRUE
           OR r.hard_expires_at<=clock_timestamp()
           OR (r.channel='sms' AND NOT EXISTS (SELECT FROM public.notify_sms_slot WHERE leg_id=r.leg_id))
           OR (r.channel<>'sms' AND NOT EXISTS (SELECT FROM public.notify_leg_target_secret WHERE leg_id=r.leg_id))
        THEN RAISE insufficient_privilege; END IF;
        IF r.status='blocked_approval' THEN
          UPDATE public.notify_leg SET status='ready',updated_at=t WHERE leg_id=r.leg_id;
          IF r.channel<>'sms' THEN
            INSERT INTO public.notify_target_pacer(provider_bucket_id)
             VALUES(r.provider_bucket_id) ON CONFLICT DO NOTHING;
            INSERT INTO public.notify_outbox(id,kind,resource_id,generation,priority_weight,not_before,
                expires_at,status,next_check_at)
             VALUES(gen_random_uuid(),'channel_attempt',r.leg_id,r.activation_generation,
                CASE WHEN o.lane='realtime' THEN 4 ELSE 1 END,t,r.hard_expires_at,'ready',t);
          END IF;
        END IF;
      END LOOP;
      IF clock_timestamp()>=LEAST(o.auth_expires_at,o.expires_at) THEN RAISE invalid_parameter_value; END IF;
    END IF;
  END IF;
  RETURN action;
END $$;
GRANT UPDATE(updated_at) ON public.notify_principal TO sms_notify_writer;

CREATE FUNCTION public.notify_lookup(a bigint, p uuid, i text) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE t timestamptz; used integer;
BEGIN
  IF session_user <> 'sms_accept' THEN RAISE insufficient_privilege; END IF;
  PERFORM 1 FROM public.notify_intent_guard WHERE (app_id, principal_id, intent_id) = (a, p, i) FOR UPDATE;
  t := clock_timestamp();
  UPDATE public.notify_intent_guard
     SET lookup_attempts_used = lookup_attempts_used + 1, state_version = state_version + 1,
         next_lookup_at = CASE lookup_attempts_used WHEN 0 THEN t + interval '15 seconds' WHEN 1 THEN t + interval '60 seconds' END
   WHERE (app_id, principal_id, intent_id) = (a, p, i) AND acceptance_state IN ('persisted', 'unknown')
     AND t >= next_lookup_at AND t < LEAST(deadline_at, expires_at) AND lookup_attempts_used < 3
   RETURNING lookup_attempts_used INTO used;
  RETURN used;
END $$;

-- P1-1 & P2-2 Closure: Preserves non-SMS closed reason_code and respects v2_callback_enabled opt-in.
GRANT SELECT(status) ON public.sms_batch TO sms_notify_writer;
GRANT SELECT(status,chunk_id) ON public.sms_message TO sms_notify_writer;
GRANT SELECT(id,batch_id,status) ON public.sms_chunk TO sms_notify_writer;
GRANT UPDATE(outcome_status,recorded_at) ON public.notify_recipient_outcome TO sms_notify_writer;

CREATE FUNCTION public.notify_result(oid uuid) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; v public.notify_app_callback_meta%ROWTYPE;
 s text; d text; n int; tid uuid := gen_random_uuid(); t timestamptz; attempt_reason varchar(48); msg record;
BEGIN
  IF session_user NOT IN ('sms_accept', 'sms_scheduler') THEN RAISE insufficient_privilege; END IF;
  SELECT * INTO v FROM public.notify_app_callback_meta WHERE app_id = (SELECT app_id FROM public.notify_order WHERE order_id = oid) FOR SHARE;
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = oid FOR UPDATE;
  PERFORM 1 FROM public.notify_leg WHERE order_id = oid ORDER BY leg_id FOR UPDATE;
  -- 在新事务中读旧链已提交快照。绝不对旧表加行锁或从旧链回调本函数。
  IF o.allow_sms THEN
    SELECT l.leg_id,l.recipient_ref,l.status AS current_status,
           CASE
             WHEN m.status='delivered' THEN 'delivered'
             WHEN m.status='failed' THEN 'failed'
             WHEN l.status='unknown_terminal' THEN l.status
             WHEN c.status IN ('uncertain','unknown_terminal') OR b.status='completed_unknown'
               OR m.status IN ('unknown','other') OR l.status='unknown_pending'
               OR l.reconcile_until<=clock_timestamp() THEN 'unknown_pending'
             WHEN c.status='failed' OR b.status IN ('rejected','cancelled','expired') THEN 'failed'
             WHEN m.status='sent' OR c.status='submitted' OR l.status='awaiting_report' THEN 'awaiting_report'
             WHEN b.status='balance_blocked' THEN 'balance_blocked'
             ELSE 'dispatched_sms'
           END AS projected INTO msg
      FROM public.notify_leg l
      JOIN public.notify_sms_bridge_map bm ON (bm.leg_id,bm.activation_generation,bm.recipient_ref)
         =(l.leg_id,l.activation_generation,l.recipient_ref)
      JOIN public.sms_batch b ON b.id=bm.sms_batch_id AND b.app_id=o.app_id
      JOIN public.sms_message m ON (m.batch_id,m.id,m.created_at)
          =(b.id,bm.sms_message_id,bm.sms_message_created_at)
      LEFT JOIN public.sms_chunk c ON c.id=m.chunk_id AND c.batch_id=b.id
     WHERE l.order_id=oid AND l.channel='sms'
       AND l.status IN ('dispatched_sms','awaiting_report','balance_blocked','unknown_pending','unknown_terminal');
    IF FOUND AND msg.projected<>msg.current_status THEN
      UPDATE public.notify_leg SET status=msg.projected,updated_at=clock_timestamp()
        WHERE leg_id=msg.leg_id;
      IF msg.projected IN ('awaiting_report','delivered','failed','unknown_pending') THEN
        INSERT INTO public.notify_recipient_outcome(order_id,leg_id,recipient_ref,outcome_status)
          VALUES (oid,msg.leg_id,msg.recipient_ref,
            CASE msg.projected WHEN 'awaiting_report' THEN 'submitted'
               WHEN 'unknown_pending' THEN 'unknown' ELSE msg.projected END)
          ON CONFLICT(leg_id,recipient_ref) DO UPDATE
            SET outcome_status=excluded.outcome_status,recorded_at=clock_timestamp()
            WHERE public.notify_recipient_outcome.outcome_status IN ('submitted','unknown');
      END IF;
      IF msg.projected NOT IN ('delivered','failed') THEN
        UPDATE public.notify_order SET overall_status='dispatching',state_version=state_version+1,
               updated_at=clock_timestamp() WHERE order_id=oid AND terminal_at IS NULL;
      END IF;
    END IF;
  END IF;
  IF o.overall_status IN ('rejected', 'cancelled', 'expired') THEN
    s := o.overall_status;
  ELSE
    SELECT CASE
      WHEN count(*) = 0 OR bool_or(status NOT IN ('unknown_terminal','failed','expired','rejected_policy','rejected_safe','cancelled','delivered','accepted_by_provider')) THEN NULL
      WHEN bool_or(status = 'unknown_terminal') THEN 'completed_unknown'
      WHEN o.strategy_mode = 'fallback' AND bool_or(status = 'delivered') THEN 'delivered'
      WHEN o.strategy_mode = 'fallback' AND bool_or(status = 'accepted_by_provider') THEN 'accepted_by_provider'
      WHEN bool_and(status = 'delivered') THEN 'delivered'
      WHEN bool_and(status IN ('delivered', 'accepted_by_provider')) THEN 'accepted_by_provider'
      WHEN bool_or(status IN ('delivered', 'accepted_by_provider')) THEN 'partial_delivered'
      WHEN bool_and(status = 'expired') THEN 'expired'
      WHEN bool_and(status = 'cancelled') THEN 'cancelled'
      ELSE 'failed' END INTO s
      FROM public.notify_leg WHERE order_id = oid;
  END IF;
  IF s IS NULL THEN RETURN 0; END IF;
  IF s IN ('delivered', 'accepted_by_provider') THEN
    o.failure_code := NULL;
  ELSIF s = 'completed_unknown' THEN
    o.failure_code := 'RESULT_UNKNOWN';
  ELSIF s = 'expired' THEN
    o.failure_code := 'EXPIRED';
  ELSIF s = 'cancelled' THEN
    o.failure_code := 'CANCELLED';
  ELSIF s = 'rejected' THEN
    o.failure_code := COALESCE(o.failure_code, 'APPROVAL_REJECTED');
  ELSE
    SELECT r.exclusion_reason INTO o.failure_code
      FROM public.notify_recipient_outcome r JOIN public.notify_leg l USING (leg_id)
     WHERE r.order_id = oid AND r.outcome_status = 'excluded' ORDER BY l.leg_ordinal, r.leg_id LIMIT 1;
    IF o.failure_code IS NULL THEN
      SELECT z.reason_code INTO attempt_reason
        FROM public.notify_leg_attempt z JOIN public.notify_leg l USING (leg_id)
       WHERE l.order_id = oid
         AND (z.reason_code IN ('POLICY_DENIED','PROVIDER_NOT_ACCEPTED','LOCAL_STALL','QUOTA_EXCEEDED','RESULT_UNKNOWN')
           OR (z.reason_code='POST_CHECK_FAILED' AND z.outcome='rejected_policy' AND z.finished_at IS NOT NULL))
       ORDER BY l.leg_ordinal DESC, z.lease_epoch DESC LIMIT 1;
      o.failure_code := attempt_reason;
    END IF;
    IF o.failure_code IS NULL AND EXISTS (SELECT FROM public.notify_leg WHERE order_id = oid AND status = 'rejected_policy') THEN
      o.failure_code := 'POLICY_DENIED';
    END IF;
    o.failure_code := COALESCE(o.failure_code, 'DELIVERY_FAILED');
  END IF;
  d := encode(sha256(convert_to(jsonb_build_array(o.order_id::text, s, o.failure_code)::text, 'UTF8')), 'hex');
  IF o.result_digest = d AND o.terminal_at IS NOT NULL THEN RETURN o.result_version; END IF;
  n := o.result_version + 1; t := clock_timestamp();
  UPDATE public.notify_order
     SET terminal_at = COALESCE(o.terminal_at, t),
         payload_expires_at = CASE WHEN o.category = 'verify' THEN o.otp_expires_at
                                   ELSE COALESCE(o.terminal_at,t) + interval '168 hours' END,
         result_digest = d, result_version = n, overall_status = s, failure_code = o.failure_code,
         state_version = state_version + 1, updated_at = t
   WHERE order_id = oid;
  IF v.app_id IS NOT NULL AND v.v2_callback_enabled
     AND current_setting('sms.notify_callback_v2',true) = 'on' THEN
    INSERT INTO public.notify_callback_task(
      task_id, order_id, app_id, event_kind, result_version, callback_config_ver, callback_key_version,
      url_sha256, secret_cipher_sha256, payload_digest, status, next_retry_at, overall_status, reason_code
    ) VALUES (
      tid, oid, o.app_id, CASE WHEN n = 1 THEN 'order.finished' ELSE 'order.late_corrected' END,
      n, v.config_version, v.callback_key_version, v.url_sha256, v.secret_cipher_sha256, d, 'pending', t, s, o.failure_code
    );
    INSERT INTO public.notify_outbox(id, kind, resource_id, generation, priority_weight, not_before, expires_at, status, next_check_at)
    VALUES (gen_random_uuid(), 'notify_callback', tid, n, 1, t, t + interval '24 hours', 'ready', t);
  END IF;
  RETURN n;
END $$;

-- P0-2 Closure Part A: Converge expired unknown_pending / bridge_commit_unknown legs to unknown_terminal without refund.
CREATE FUNCTION public.notify_converge_unknown(p_order_id uuid) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE t timestamptz; changed int := 0; h_row record;
BEGIN
  IF session_user NOT IN ('sms_accept', 'sms_scheduler') THEN RAISE insufficient_privilege; END IF;
  PERFORM 1 FROM public.notify_order WHERE order_id = p_order_id FOR UPDATE;
  IF NOT FOUND THEN RETURN 0; END IF;
  PERFORM 1 FROM public.notify_leg WHERE order_id = p_order_id ORDER BY leg_id FOR UPDATE;
  PERFORM 1 FROM public.notify_auto_hold WHERE order_id = p_order_id ORDER BY hold_id FOR UPDATE;
  t:=clock_timestamp();
  FOR h_row IN SELECT h.* FROM public.notify_auto_hold h JOIN public.notify_leg l USING(leg_id)
       WHERE h.order_id=p_order_id AND h.state='held'
        AND l.status IN ('unknown_pending','bridge_commit_unknown') AND l.reconcile_until<=t
       ORDER BY h.shanghai_date,h.app_id,h.principal_id
  LOOP
    UPDATE public.notify_auto_app_day SET held=held-h_row.cost_segments,committed=committed+h_row.cost_segments
     WHERE app_id=h_row.app_id AND shanghai_date=h_row.shanghai_date AND held>=h_row.cost_segments;
    IF NOT FOUND THEN RAISE check_violation; END IF;
    UPDATE public.notify_auto_principal_day SET held=held-h_row.cost_segments,committed=committed+h_row.cost_segments
     WHERE app_id=h_row.app_id AND principal_id=h_row.principal_id AND shanghai_date=h_row.shanghai_date AND held>=h_row.cost_segments;
    IF NOT FOUND THEN RAISE check_violation; END IF;
  END LOOP;
  UPDATE public.notify_auto_hold h
     SET state = 'committed_unknown', guard_xid = NULL, updated_at = t
    FROM public.notify_leg l
   WHERE h.leg_id = l.leg_id AND h.order_id = p_order_id AND h.state IN ('held','committed')
     AND l.status IN ('unknown_pending', 'bridge_commit_unknown') AND l.reconcile_until <= t;
  UPDATE public.notify_leg
     SET status = 'unknown_terminal', lease_id = NULL, lease_until = NULL, updated_at = t
   WHERE order_id = p_order_id AND status IN ('unknown_pending', 'bridge_commit_unknown') AND reconcile_until <= t;
  GET DIAGNOSTICS changed = ROW_COUNT;
  RETURN changed;
END $$;

-- P0-2 Closure Part B: Online whole-row PII/OTP secret erasure keeping notify_sms_slot 4 columns NOT NULL.
CREATE FUNCTION public.notify_erase_payload(p_order_id uuid, p_policy_ver bigint) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; t timestamptz; reason varchar(48);
BEGIN
  IF session_user NOT IN ('sms_accept', 'sms_scheduler') OR p_policy_ver IS NULL OR p_policy_ver < 1 THEN
    RAISE insufficient_privilege;
  END IF;
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = p_order_id FOR UPDATE;
  IF o.payload_erased_at IS NOT NULL THEN RETURN false; END IF;
  PERFORM 1 FROM public.notify_leg WHERE order_id = p_order_id ORDER BY leg_id FOR UPDATE;
  PERFORM 1 FROM public.notify_auto_hold WHERE order_id = p_order_id ORDER BY hold_id FOR SHARE;
  t := clock_timestamp();
  IF o.overall_status NOT IN ('delivered','accepted_by_provider','partial_delivered','failed','rejected','cancelled','expired','completed_unknown')
     OR o.terminal_at IS NULL OR o.result_version < 1
     OR (o.category='notice' AND o.terminal_at + interval '168 hours' > t)
     OR (o.category='verify' AND o.otp_expires_at > t)
     OR o.payload_expires_at > t
     OR (o.legal_hold_until IS NOT NULL AND o.legal_hold_until > t)
     OR EXISTS (
          SELECT FROM public.notify_leg
           WHERE order_id = p_order_id
             AND (status NOT IN ('unknown_terminal','failed','expired','rejected_policy','rejected_safe','cancelled','delivered','accepted_by_provider')
                  OR lease_id IS NOT NULL)
        )
     OR EXISTS (
          SELECT FROM public.notify_leg_attempt z JOIN public.notify_leg l USING (leg_id)
           WHERE l.order_id = p_order_id AND z.finished_at IS NULL
        )
     OR EXISTS (
          SELECT FROM public.notify_auto_hold WHERE order_id = p_order_id AND state = 'held'
        )
     OR EXISTS (
          SELECT FROM public.notify_callback_task WHERE order_id = p_order_id AND status NOT IN ('delivered', 'dead')
        ) THEN
    RETURN false;
  END IF;
  reason := CASE WHEN o.category = 'verify' THEN 'OTP_TTL_EXPIRED' ELSE 'PAYLOAD_RETENTION_EXPIRED' END;
  DELETE FROM public.notify_sms_slot WHERE order_id = p_order_id;
  DELETE FROM public.notify_leg_target_secret WHERE leg_id IN (SELECT leg_id FROM public.notify_leg WHERE order_id = p_order_id);
  UPDATE public.notify_leg
     SET payload_erased_at = t, payload_erase_reason = reason, erase_policy_version = p_policy_ver, updated_at = t
   WHERE order_id = p_order_id;
  UPDATE public.notify_order
     SET payload_erased_at = t, payload_erase_reason = reason, erase_policy_version = p_policy_ver,
         state_version = state_version + 1, updated_at = t
   WHERE order_id = p_order_id;
  RETURN true;
END $$;

DO $acl$
DECLARE f regprocedure;
BEGIN
  FOREACH f IN ARRAY ARRAY[
    'public.notify_draft(uuid,uuid,int,text,bigint)'::regprocedure,
    'public.notify_lookup(bigint,uuid,text)'::regprocedure
  ] LOOP
    EXECUTE format('ALTER FUNCTION %s OWNER TO sms_notify_writer', f);
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', f);
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO sms_accept', f);
  END LOOP;
  FOREACH f IN ARRAY ARRAY[
    'public.notify_result(uuid)'::regprocedure,
    'public.notify_converge_unknown(uuid)'::regprocedure,
    'public.notify_erase_payload(uuid,bigint)'::regprocedure
  ] LOOP
    EXECUTE format('ALTER FUNCTION %s OWNER TO sms_notify_writer', f);
    EXECUTE format('REVOKE ALL ON FUNCTION %s FROM PUBLIC', f);
    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO sms_accept, sms_scheduler', f);
  END LOOP;
END $acl$;

-- 仅通过旧版本表判断新旧头，不以新表探测失败作为旧头证据。
GRANT SELECT(version_num) ON public.alembic_version TO sms_send, sms_callback, sms_export, sms_scheduler;
GRANT SELECT(step_no,migration_rev,step_name,ddl_sha256) ON public.notify_migration_substeps TO sms_accept;
GRANT SELECT ON public.notify_credential, public.notify_principal, public.notify_policy_active, public.notify_credential_policy TO sms_auth;
GRANT SELECT, INSERT ON public.notify_idempotency, public.notify_intent_guard, public.notify_intent_biz_map, public.notify_order,
 public.notify_order_jti, public.notify_leg, public.notify_sms_slot, public.notify_outbox TO sms_accept;
GRANT INSERT ON public.notify_leg_target_secret TO sms_accept;
GRANT SELECT ON public.notify_app_budget_policy, public.notify_app_budget_active, public.notify_principal, public.notify_policy_active,
 public.notify_credential_policy, public.notify_app_template_grant, public.notify_approval, public.notify_leg_attempt,
 public.notify_auto_hold, public.notify_sms_bridge_map, public.notify_recipient_outcome TO sms_accept;
GRANT SELECT(credential_id, app_id, principal_id, kind, policy_id, scopes, expires_at, revoked_at, credential_daily_sms_cap) ON public.notify_credential TO sms_accept;
GRANT UPDATE(status, lease_id, lease_epoch, lease_until, updated_at, activation_generation, queued_bytes) ON public.notify_leg TO sms_accept;
GRANT UPDATE(updated_at, merge_count) ON public.notify_order TO sms_accept;
GRANT UPDATE(updated_at, order_id, acceptance_state, fix_attempts_used, retry_same_used, page_count) ON public.notify_intent_guard TO sms_accept;
GRANT SELECT(order_id, overall_status, terminal_at, payload_expires_at, payload_erased_at, legal_hold_until, reconcile_until) ON public.notify_order TO sms_scheduler;
GRANT SELECT(leg_id, order_id, status, lease_until, reconcile_until) ON public.notify_leg TO sms_scheduler;
GRANT SELECT(queue_name, realtime_streak, max_inflight) ON public.notify_dispatch_cursor TO sms_accept;
GRANT SELECT, UPDATE(realtime_streak, updated_at) ON public.notify_dispatch_cursor TO sms_scheduler;
GRANT SELECT, UPDATE(status, lease_id, lease_epoch, publish_attempts, next_check_at, not_before) ON public.notify_outbox TO sms_scheduler;
GRANT SELECT(outbox_id, leg_id, invoke_started_at, finished_at, outcome, task_seq, generation) ON public.notify_leg_attempt TO sms_scheduler;
GRANT SELECT, INSERT, UPDATE(queued_count, queued_bytes, next_slot_at, cooldown_until) ON public.notify_bucket_backlog TO sms_accept;
GRANT SELECT, INSERT ON public.notify_target_pacer TO sms_accept;
GRANT SELECT ON public.notify_app_callback_meta TO sms_callback;
GRANT SELECT ON public.notify_callback_task TO sms_accept;
GRANT SELECT(id, kind, status, resource_id, generation, task_seq) ON public.notify_outbox TO sms_callback;

ALTER TABLE public.notify_outbox ENABLE ROW LEVEL SECURITY;
CREATE POLICY outbox_notify_callback ON public.notify_outbox TO sms_callback
 USING (kind = 'notify_callback') WITH CHECK (kind = 'notify_callback');
CREATE POLICY outbox_notify_services ON public.notify_outbox TO sms_scheduler, sms_accept, sms_notify_writer
 USING (true) WITH CHECK (true);
CREATE POLICY outbox_channel ON public.notify_outbox TO sms_channel_definer
 USING (kind = 'channel_attempt') WITH CHECK (kind = 'channel_attempt');

GRANT SELECT(key_prefix, key_hash, cred_hash_version, prev_cred_hash_version, prev_key_expires_at, revoked_at, expires_at),
 UPDATE(key_prefix, key_hash, cred_hash_version, prev_key_prefix, prev_key_hash, prev_cred_hash_version, prev_key_expires_at, revoked_at, revoked_reason)
 ON public.notify_credential TO sms_notify_writer;

CREATE FUNCTION public.notify_rotate(cid uuid, expected int, new_prefix text, new_hash text, next_ver int, grace int)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE t timestamptz;
BEGIN
  IF session_user <> 'sms_auth' OR new_prefix IS NULL OR new_prefix !~ '^[a-zA-Z0-9_]{12}$' OR new_hash IS NULL OR new_hash !~ '^[0-9a-f]{64}$'
     OR grace IS NULL OR grace NOT BETWEEN 1 AND 900 OR next_ver IS NULL OR next_ver NOT BETWEEN 1 AND 32767 THEN
    RAISE invalid_parameter_value;
  END IF;
  PERFORM 1 FROM public.notify_credential WHERE credential_id = cid FOR UPDATE;
  t := clock_timestamp();
  UPDATE public.notify_credential
     SET prev_key_prefix = key_prefix, prev_key_hash = key_hash, prev_cred_hash_version = cred_hash_version,
         prev_key_expires_at = LEAST(t + make_interval(secs => grace), expires_at),
         key_prefix = new_prefix, key_hash = new_hash, cred_hash_version = next_ver
   WHERE credential_id = cid AND revoked_at IS NULL AND expires_at > t AND cred_hash_version = expected AND next_ver > expected
     AND key_hash <> new_hash AND (prev_key_expires_at IS NULL OR prev_key_expires_at <= t);
  IF NOT FOUND THEN RAISE no_data_found; END IF;
END $$;
ALTER FUNCTION public.notify_rotate(uuid, int, text, text, int, int) OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_rotate(uuid, int, text, text, int, int) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_rotate(uuid, int, text, text, int, int) TO sms_auth;

CREATE FUNCTION public.notify_revoke(cid uuid) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
  IF session_user <> 'sms_auth' THEN RAISE insufficient_privilege; END IF;
  UPDATE public.notify_credential SET revoked_at = clock_timestamp(), revoked_reason = 'ADMIN_REVOKE'
   WHERE credential_id = cid AND revoked_at IS NULL;
  RETURN FOUND;
END $$;
ALTER FUNCTION public.notify_revoke(uuid) OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_revoke(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_revoke(uuid) TO sms_auth;

CREATE FUNCTION public.notify_extend(oid uuid, iss text, j text, issued bigint, ends bigint, pd text, fp text)
RETURNS timestamptz LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE o public.notify_order%ROWTYPE; t timestamptz; cap timestamptz;
BEGIN
  IF session_user <> 'sms_accept' OR iss = 'service_direct' OR j IS NULL OR length(j) NOT BETWEEN 1 AND 64 OR ends IS NULL OR issued IS NULL THEN
    RAISE insufficient_privilege;
  END IF;
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = oid AND issuer = iss AND plan_digest = pd AND request_fingerprint = fp;
  PERFORM public.lock_notify_authority((SELECT leg_id FROM public.notify_leg WHERE order_id = oid ORDER BY (channel = 'sms') DESC, leg_id LIMIT 1));
  PERFORM 1 FROM public.notify_intent_guard WHERE app_id = o.app_id AND principal_id = o.principal_id AND intent_id = o.intent_id AND order_id = oid FOR UPDATE;
  IF NOT FOUND THEN RAISE no_data_found; END IF;
  INSERT INTO public.notify_order_jti(issuer, aud, app_id, jti, order_id, plan_digest, iat, exp)
  VALUES (iss, 'qingluan-v2', o.app_id, j, oid, pd, issued, ends);
  SELECT * INTO STRICT o FROM public.notify_order WHERE order_id = oid FOR UPDATE;
  t := clock_timestamp(); cap := LEAST(o.expires_at, to_timestamp(ends));
  IF issued > extract(epoch FROM t) + 60 OR cap <= t OR cap <= o.auth_expires_at OR o.overall_status NOT IN ('pending_approval', 'queued', 'dispatching')
     OR EXISTS (SELECT FROM public.notify_order_jti WHERE order_id = oid AND jti <> j AND (iat >= issued OR exp >= ends))
     OR NOT EXISTS (
          SELECT FROM public.notify_principal p
          JOIN public.notify_policy_active v ON (v.app_id, v.policy_id) = (p.app_id, p.active_policy_id)
          JOIN public.notify_credential c ON c.credential_id = o.credential_id
          WHERE p.principal_id = o.principal_id AND p.is_active AND p.owner_auth_generation = o.owner_auth_generation
            AND v.active_version = o.policy_version AND c.revoked_at IS NULL AND c.expires_at > t
        ) THEN
    RAISE insufficient_privilege;
  END IF;
  SET CONSTRAINTS public.fk_jti_order IMMEDIATE;
  UPDATE public.notify_order SET auth_expires_at = cap, state_version = state_version + 1, updated_at = t WHERE order_id = oid;
  RETURN cap;
END $$;
ALTER FUNCTION public.notify_extend(uuid, text, text, bigint, bigint, text, text) OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_extend(uuid, text, text, bigint, bigint, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_extend(uuid, text, text, bigint, bigint, text, text) TO sms_accept;

CREATE FUNCTION public.notify_guard_intent() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.fix_attempts_used < OLD.fix_attempts_used OR NEW.retry_same_used < OLD.retry_same_used OR NEW.lookup_attempts_used < OLD.lookup_attempts_used
     OR NEW.page_count < OLD.page_count OR NEW.state_version < OLD.state_version OR (OLD.order_id IS NOT NULL AND NEW.order_id IS DISTINCT FROM OLD.order_id)
     OR (OLD.acceptance_state = 'unknown' AND NEW.acceptance_state = 'none') THEN
    RAISE check_violation;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.notify_guard_intent() FROM PUBLIC;
CREATE TRIGGER guard_intent BEFORE UPDATE ON public.notify_intent_guard FOR EACH ROW EXECUTE FUNCTION public.notify_guard_intent();
GRANT SELECT, INSERT ON public.notify_recipient_outcome TO sms_notify_writer;

INSERT INTO public.notify_dispatch_cursor(queue_name, max_inflight) VALUES ('callback', 200);
CREATE UNIQUE INDEX uq_notify_one_callback_work ON public.notify_outbox(resource_id) WHERE kind = 'notify_callback';
CREATE INDEX idx_notify_lost_callback ON public.notify_callback_task(lease_until, task_id) WHERE status = 'delivering';
GRANT SELECT, UPDATE(status, lease_id, lease_until, lease_epoch, invoke_started_at, retry_count, next_retry_at, finished_at, closed_reason)
 ON public.notify_callback_task TO sms_notify_writer;
GRANT SELECT, UPDATE(status, lease_id, not_before, next_check_at) ON public.notify_outbox TO sms_notify_writer;
GRANT SELECT(task_id, status, lease_until, next_retry_at) ON public.notify_callback_task TO sms_scheduler;

CREATE FUNCTION public.notify_callback_config_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF TG_OP = 'DELETE' OR NEW.app_id <> OLD.app_id OR NEW.config_version <> OLD.config_version + 1
     OR NEW.callback_key_version < OLD.callback_key_version
     OR (NEW.secret_cipher_sha256 <> OLD.secret_cipher_sha256 AND NEW.callback_key_version <= OLD.callback_key_version) THEN
    RAISE check_violation;
  END IF;
  RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.notify_callback_config_guard() FROM PUBLIC;
CREATE TRIGGER callback_config_compare BEFORE UPDATE OR DELETE ON public.notify_app_callback_meta
 FOR EACH ROW EXECUTE FUNCTION public.notify_callback_config_guard();

CREATE FUNCTION public.notify_callback_step(
  op text, tid uuid, lid uuid DEFAULT NULL, epoch bigint DEFAULT NULL,
  config_ver bigint DEFAULT NULL, key_ver int DEFAULT NULL, url_hash text DEFAULT NULL, cipher_hash text DEFAULT NULL
) RETURNS jsonb LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  c public.notify_app_callback_meta%ROWTYPE; x public.notify_callback_task%ROWTYPE; w public.notify_outbox%ROWTYPE;
  t timestamptz; due timestamptz; changed boolean; why text; close_as text; token uuid;
BEGIN
  IF op IS NULL OR NOT ((session_user = 'sms_callback' AND op IN ('claim','begin','ack','retry','permanent'))
     OR (session_user = 'sms_scheduler' AND op = 'reap')) THEN
    RAISE insufficient_privilege;
  END IF;
  SELECT * INTO c FROM public.notify_app_callback_meta WHERE app_id = (SELECT app_id FROM public.notify_callback_task WHERE task_id = tid) FOR SHARE;
  SELECT * INTO STRICT x FROM public.notify_callback_task WHERE task_id = tid FOR UPDATE;
  SELECT * INTO STRICT w FROM public.notify_outbox WHERE kind = 'notify_callback' AND resource_id = tid
     AND generation = x.result_version AND task_seq = 1 FOR UPDATE;
  t := clock_timestamp();
  changed := (NOT COALESCE(c.v2_callback_enabled, false))
    OR (c.app_id, c.config_version, c.callback_key_version, c.url_sha256, c.secret_cipher_sha256)
       IS DISTINCT FROM (x.app_id, x.callback_config_ver, x.callback_key_version, x.url_sha256, x.secret_cipher_sha256);
  IF x.status IN ('dead', 'delivered') THEN RETURN jsonb_build_object('decision', 'closed'); END IF;
  IF op = 'claim' THEN
    IF x.status NOT IN ('pending', 'retrying') OR w.status NOT IN ('leased', 'published')
       OR x.next_retry_at > t OR w.not_before > t THEN
      RETURN jsonb_build_object('decision', 'skip');
    END IF;
  ELSIF op = 'reap' THEN
    IF x.status = 'delivering' AND x.lease_until > t THEN RETURN jsonb_build_object('decision', 'skip'); END IF;
    IF x.status <> 'delivering' AND w.expires_at > t AND NOT changed THEN
      IF w.status IN ('leased', 'published') AND w.next_check_at <= t THEN
        UPDATE public.notify_outbox SET status = 'ready', lease_id = NULL, next_check_at = GREATEST(t, x.next_retry_at)
         WHERE id = w.id AND status = w.status AND lease_epoch = w.lease_epoch;
        IF NOT FOUND THEN RAISE serialization_failure; END IF;
        RETURN jsonb_build_object('decision', 'republish');
      END IF;
      RETURN jsonb_build_object('decision', 'skip');
    END IF;
  ELSE
    IF x.status <> 'delivering' OR (x.lease_id, x.lease_epoch) IS DISTINCT FROM (lid, epoch)
       OR x.lease_until <= t THEN
      RETURN jsonb_build_object('decision', 'stale');
    END IF;
    IF op = 'begin' AND x.invoke_started_at IS NOT NULL THEN RETURN jsonb_build_object('decision', 'already_started'); END IF;
    IF op IN ('ack', 'retry', 'permanent') AND x.invoke_started_at IS NULL THEN RAISE check_violation; END IF;
  END IF;
  IF op = 'ack' THEN
    close_as := 'delivered';
  ELSIF changed THEN
    why := 'CONFIG_CHANGED';
  ELSIF t >= w.expires_at THEN
    why := 'DEADLINE';
  ELSIF op = 'permanent' THEN
    why := 'PERMANENT';
  ELSIF op = 'claim' THEN
    token := gen_random_uuid();
    UPDATE public.notify_callback_task SET status = 'delivering', lease_id = token, lease_epoch = lease_epoch + 1,
           lease_until = LEAST(t + interval '30 seconds', w.expires_at), next_retry_at = NULL WHERE task_id = tid;
    RETURN jsonb_build_object('decision','claimed','lease_id',token,'lease_epoch',x.lease_epoch+1,
      'lease_until',LEAST(t + interval '30 seconds', w.expires_at),'app_id',x.app_id,'config_version',x.callback_config_ver,
      'callback_key_version',x.callback_key_version);
  ELSIF op = 'begin' THEN
    IF (config_ver, key_ver, url_hash, cipher_hash) IS DISTINCT FROM
       (x.callback_config_ver, x.callback_key_version::int, x.url_sha256::text, x.secret_cipher_sha256::text) THEN
      RAISE insufficient_privilege;
    END IF;
    UPDATE public.notify_callback_task SET invoke_started_at = t WHERE task_id = tid;
    RETURN jsonb_build_object('decision','invoke','config_version',x.callback_config_ver,
      'callback_key_version',x.callback_key_version,'lease_until',x.lease_until,
      'body',jsonb_build_object('task_id',x.task_id,'order_id',x.order_id,'event_kind',x.event_kind,
       'result_version',x.result_version,'overall_status',x.overall_status,'reason_code',x.reason_code,
       'created_at',to_char(x.created_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"')));
  ELSIF x.retry_count >= 5 THEN
    why := 'RETRY_EXHAUSTED';
  ELSE
    due := t + make_interval(mins => (ARRAY[1,5,15,60,240])[x.retry_count + 1]);
    IF due >= w.expires_at THEN why := 'DEADLINE'; ELSE close_as := 'retrying'; END IF;
  END IF;
  IF why IS NOT NULL THEN close_as := 'dead'; END IF;
  UPDATE public.notify_callback_task
     SET status = close_as, lease_id = NULL, lease_until = NULL, invoke_started_at = NULL,
         retry_count = retry_count + (close_as = 'retrying')::int, closed_reason = why,
         next_retry_at = CASE WHEN close_as = 'retrying' THEN due END,
         finished_at = CASE WHEN close_as <> 'retrying' THEN t END
   WHERE task_id = tid AND status = x.status AND lease_epoch = x.lease_epoch AND lease_id IS NOT DISTINCT FROM x.lease_id;
  IF NOT FOUND THEN RAISE serialization_failure; END IF;
  UPDATE public.notify_outbox
     SET status = CASE WHEN close_as = 'retrying' THEN 'ready' WHEN why = 'DEADLINE' THEN 'expired' ELSE 'done' END,
         not_before = CASE WHEN close_as = 'retrying' THEN due ELSE not_before END,
         next_check_at = CASE WHEN close_as = 'retrying' THEN due ELSE t END, lease_id = NULL
   WHERE id = w.id AND status IN ('ready', 'leased', 'published') AND lease_epoch = w.lease_epoch;
  IF NOT FOUND THEN RAISE serialization_failure; END IF;
  RETURN jsonb_build_object('decision', close_as, 'reason', why, 'retry_at', CASE WHEN close_as = 'retrying' THEN due END);
END $$;
ALTER FUNCTION public.notify_callback_step(text, uuid, uuid, bigint, bigint, int, text, text) OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_callback_step(text, uuid, uuid, bigint, bigint, int, text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_callback_step(text, uuid, uuid, bigint, bigint, int, text, text) TO sms_callback, sms_scheduler;

-- 新增触发器独立撤销 v2，绝不改变既有 v1 触发器或回调任务。
-- 仅从两个固定的 UPDATE 触发点进入，不向任何登录角色授予 EXECUTE。
CREATE FUNCTION public.notify_callback_invalidate() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE t timestamptz := clock_timestamp();
BEGIN
  IF TG_OP <> 'UPDATE' OR TG_WHEN <> 'AFTER' OR TG_LEVEL <> 'ROW' THEN
    RAISE insufficient_privilege;
  END IF;
  IF TG_RELID = 'public.app'::regclass THEN
    UPDATE public.notify_app_callback_meta
       SET v2_callback_enabled=false,config_version=config_version+1
     WHERE app_id=OLD.id AND v2_callback_enabled;
  ELSIF TG_RELID = 'public.notify_app_callback_meta'::regclass THEN
    WITH pending AS MATERIALIZED (
       SELECT task_id FROM public.notify_callback_task
        WHERE app_id=OLD.app_id AND callback_config_ver<NEW.config_version
          AND status IN ('pending','retrying','delivering') AND invoke_started_at IS NULL
        ORDER BY task_id FOR UPDATE
    ), closed AS (
       UPDATE public.notify_callback_task c
          SET status='dead',closed_reason='CONFIG_CHANGED',next_retry_at=NULL,finished_at=t,
              lease_id=NULL,lease_until=NULL
         FROM pending p WHERE c.task_id=p.task_id
       RETURNING c.task_id,c.result_version
    )
    UPDATE public.notify_outbox w SET status='done',lease_id=NULL,next_check_at=t
      FROM closed c WHERE w.kind='notify_callback' AND w.resource_id=c.task_id
       AND w.generation=c.result_version AND w.task_seq=1
       AND w.status IN ('ready','leased','published');
  ELSE
    RAISE insufficient_privilege;
  END IF;
  RETURN NEW;
END $$;
ALTER FUNCTION public.notify_callback_invalidate() OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_callback_invalidate() FROM PUBLIC;
CREATE TRIGGER notify_invalidate_app AFTER UPDATE OF callback_url,callback_secret_enc,status ON public.app
 FOR EACH ROW WHEN (OLD.callback_url IS DISTINCT FROM NEW.callback_url
                 OR OLD.callback_secret_enc IS DISTINCT FROM NEW.callback_secret_enc
                 OR (OLD.status=1 AND NEW.status<>1))
 EXECUTE FUNCTION public.notify_callback_invalidate();
CREATE TRIGGER notify_invalidate_meta AFTER UPDATE ON public.notify_app_callback_meta
 FOR EACH ROW EXECUTE FUNCTION public.notify_callback_invalidate();

CREATE FUNCTION public.notify_check_reservation(hid uuid, aid bigint, rkey text, d date, lid uuid, epoch bigint)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE h public.notify_auto_hold%ROWTYPE; l public.notify_leg%ROWTYPE; a record; the_leg uuid; t timestamptz;
BEGIN
  IF session_user <> 'sms_accept' THEN RAISE insufficient_privilege; END IF;
  SELECT leg_id INTO STRICT the_leg FROM public.notify_auto_hold WHERE hold_id = hid;
  PERFORM public.lock_notify_authority(the_leg);
  PERFORM 1 FROM public.notify_order o JOIN public.notify_leg g ON g.order_id = o.order_id WHERE g.leg_id = the_leg FOR SHARE OF o;
  SELECT * INTO STRICT l FROM public.notify_leg WHERE leg_id = the_leg AND status = 'bridging' AND lease_id = lid AND lease_epoch = epoch FOR SHARE;
  SELECT * INTO STRICT h FROM public.notify_auto_hold
   WHERE hold_id = hid AND state = 'held' AND leg_id = the_leg
     AND activation_generation = l.activation_generation AND app_id = aid AND shanghai_date = d FOR UPDATE;
  SELECT * INTO a FROM public.verify_channel_leg_live_auth(the_leg);
  t := clock_timestamp();
  IF rkey IS DISTINCT FROM h.bridge_usage_key OR rkey IS DISTINCT FROM public.notify_usage_key(aid, h.bridge_biz_id, d) OR NOT a.is_allowed
     OR t >= LEAST(l.lease_until, a.hard_deadline) OR d <> (t AT TIME ZONE 'Asia/Shanghai')::date THEN
    RAISE EXCEPTION 'stale bridge reservation' USING ERRCODE = 'P6001';
  END IF;
  IF EXISTS (SELECT FROM public.usage_reservation WHERE request_key = rkey AND state NOT IN ('reserved', 'released'))
     OR EXISTS (SELECT FROM public.notify_sms_bridge_map WHERE leg_id = the_leg AND activation_generation = l.activation_generation) THEN
    RAISE EXCEPTION 'reconcile bridge before reservation' USING ERRCODE = 'P6004';
  END IF;
END $$;
ALTER FUNCTION public.notify_check_reservation(uuid, bigint, text, date, uuid, bigint) OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_check_reservation(uuid, bigint, text, date, uuid, bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_check_reservation(uuid, bigint, text, date, uuid, bigint) TO sms_accept;

-- 孤儿巡检只能判断一条预留是否受通知保护，不能读取主体、号码或授权。
CREATE VIEW public.notify_protected_usage WITH (security_barrier=true) AS
 SELECT r.id AS reservation_id
   FROM public.usage_reservation r JOIN public.notify_auto_hold h
     ON r.app_id=h.app_id AND r.request_key=h.bridge_usage_key
  WHERE h.state::text IN ('held','committed','committed_unknown');
REVOKE ALL ON public.notify_protected_usage FROM PUBLIC;
GRANT SELECT ON public.notify_protected_usage TO sms_accept, sms_send;

-- D3 受控配置。受理身份没有对策略、预算、模板、凭据或负责人的直接写权限。
GRANT SELECT(id, dept, status, role, security_version) ON public.user_account TO sms_notify_writer;
GRANT SELECT(id, dept, status) ON public.app TO sms_notify_writer;
GRANT SELECT(correlation_id, actor_account_id, actor_subject_kind, action, object_type, object_id, after_val)
  ON public.audit_log TO sms_notify_writer;
GRANT INSERT ON public.notify_principal, public.notify_credential_policy, public.notify_policy_active,
  public.notify_credential, public.notify_app_template_grant, public.notify_app_budget_policy,
  public.notify_app_budget_active, public.notify_app_callback_meta TO sms_notify_writer;
GRANT UPDATE(owner_account_id,owner_auth_generation,is_active,next_owner,proposed_by,proposal_until)
  ON public.notify_principal TO sms_notify_writer;
GRANT UPDATE(active_version,updated_by,updated_at)
  ON public.notify_policy_active,public.notify_app_budget_active TO sms_notify_writer;
GRANT UPDATE(is_active) ON public.notify_app_template_grant TO sms_notify_writer;
GRANT UPDATE(v2_callback_enabled,config_version,url_sha256,secret_cipher_sha256,callback_key_version)
  ON public.notify_app_callback_meta TO sms_notify_writer;

CREATE FUNCTION public.notify_configure(aid bigint, p_actor bigint, op text, spec jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  dept_name text; actor_role text; actor_dept text; now_ts timestamptz := clock_timestamp();
  p public.notify_principal%ROWTYPE; pid uuid; policy uuid; ver bigint; owner_id bigint;
BEGIN
  -- 控制器先写由既有签名触发器验证的实名审计。用当前事务号及请求摘要阻断跨操作借用。
  IF session_user <> 'sms_accept' OR aid IS NULL OR p_actor IS NULL OR op IS NULL
     OR jsonb_typeof(spec) IS DISTINCT FROM 'object' OR octet_length(spec::text)>196608
     OR NOT EXISTS (
        SELECT FROM public.audit_log h
         WHERE h.actor_subject_kind='human' AND h.actor_account_id=p_actor
           AND h.correlation_id=nullif(current_setting('sms.correlation_id', true),'')::uuid
           AND h.action='notify.configure' AND h.object_type='notify_app' AND h.object_id=aid::text
           AND h.after_val=jsonb_build_object('op',op,'xid',translate(pg_current_xact_id()::text,'0123456789','ghijklmnop'),
             'digest', translate(encode(sha256(convert_to(spec::text,'UTF8')),'hex'),
                  '0123456789','ghijklmnop'))
     ) THEN RAISE insufficient_privilege; END IF;
  -- 锁住办理人和所有相关人员的在职状态，按稳定账号 ID 升序。配置写入不依赖浏览器快照。
  PERFORM 1 FROM public.notify_account_lock u WHERE u.id IN
    (p_actor, (spec->>'owner_id')::bigint,
     (SELECT pp.proposed_by FROM public.notify_principal pp
       WHERE pp.app_id=aid AND pp.principal_id=(spec->>'principal_id')::uuid))
    ORDER BY u.id;
  SELECT a.dept,u.role,u.dept INTO dept_name,actor_role,actor_dept
    FROM public.app a JOIN public.user_account u ON u.id=p_actor
   WHERE a.id=aid AND a.status=1 AND a.dept<>'' AND u.status=1
     AND u.security_version=(spec->>'security_version')::bigint;
  IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  IF op IN ('handover.request','handover.confirm') THEN
    IF actor_role <> 'approver' OR actor_dept IS DISTINCT FROM dept_name THEN
      RAISE insufficient_privilege;
    END IF;
  ELSIF actor_role <> 'admin' THEN RAISE insufficient_privilege;
  END IF;
  pid := (spec->>'principal_id')::uuid;
  ver := (spec->>'version')::bigint;
  owner_id := (spec->>'owner_id')::bigint;
  IF op IN ('policy.advance','credential.create','principal.disable','handover.request','handover.confirm') THEN
    SELECT * INTO STRICT p FROM public.notify_principal
     WHERE app_id=aid AND principal_id=pid AND is_active FOR UPDATE;
    IF p.owner_auth_generation IS DISTINCT FROM (spec->>'owner_generation')::bigint THEN
      RAISE serialization_failure;
    END IF;
  END IF;

  now_ts := clock_timestamp();
  IF op IN ('principal.create','policy.advance') THEN
    policy := (spec->>'policy_id')::uuid;
    IF op='principal.create' THEN
      IF ver IS DISTINCT FROM 1 OR NOT EXISTS (
        SELECT FROM public.user_account u WHERE u.id=owner_id AND u.status=1 AND u.dept=dept_name
      ) THEN RAISE insufficient_privilege; END IF;
    ELSE
      PERFORM 1 FROM public.notify_policy_active WHERE app_id=aid AND policy_id=policy
        AND active_version=ver-1 FOR UPDATE;
      IF NOT FOUND OR policy IS DISTINCT FROM p.active_policy_id THEN RAISE serialization_failure; END IF;
    END IF;
    INSERT INTO public.notify_credential_policy(
      app_id,policy_id,version,allowed_channels,allowed_categories,allowed_lanes,allowed_email_domains,
      allowed_link_domains,allow_service_auto_sms,auto_approval_free_limit,max_recipients_per_order,
      principal_auto_sms_daily_segments,allow_inline_map,created_by)
    VALUES (aid,policy,ver,ARRAY(SELECT jsonb_array_elements_text(spec->'channels')),
      ARRAY(SELECT jsonb_array_elements_text(spec->'categories')),
      ARRAY(SELECT jsonb_array_elements_text(spec->'lanes')),
      ARRAY(SELECT jsonb_array_elements_text(spec->'email_domains')),
      ARRAY(SELECT jsonb_array_elements_text(spec->'link_domains')),
      (spec->>'auto_sms')::boolean,(spec->>'free_limit')::int,(spec->>'max_recipients')::int,
      (spec->>'daily_segments')::int,spec->'inline',p_actor);
    IF op='principal.create' THEN
      INSERT INTO public.notify_policy_active(app_id,policy_id,active_version,updated_by)
      VALUES (aid,policy,ver,p_actor);
      INSERT INTO public.notify_principal(app_id,principal_id,kind,name,owner_account_id,
        active_policy_id,host_issuer,require_initiator)
      VALUES (aid,pid,spec->>'kind',spec->>'name',owner_id,policy,
        spec->>'host_issuer',(spec->>'require_initiator')::boolean);
    ELSE
      UPDATE public.notify_policy_active SET active_version=ver,updated_by=p_actor,updated_at=now_ts
        WHERE app_id=aid AND policy_id=policy AND active_version=ver-1;
      IF NOT FOUND THEN RAISE serialization_failure; END IF;
    END IF;
  ELSIF op='credential.create' THEN
    IF (spec->>'expires_at')::timestamptz<=now_ts OR length(spec->>'prefix')<>12 THEN
      RAISE invalid_parameter_value;
    END IF;
    INSERT INTO public.notify_credential(credential_id,app_id,principal_id,kind,policy_id,key_prefix,
      key_hash,cred_hash_version,key_hash_algorithm,scopes,credential_daily_sms_cap,expires_at,created_by)
    VALUES ((spec->>'credential_id')::uuid,aid,pid,p.kind,p.active_policy_id,spec->>'prefix',
      spec->>'digest',1,'hmac-sha256-v2',ARRAY(SELECT jsonb_array_elements_text(spec->'scopes')),
      (spec->>'daily_cap')::int,(spec->>'expires_at')::timestamptz,p_actor);
  ELSIF op='principal.disable' THEN
    UPDATE public.notify_principal SET is_active=false,next_owner=NULL,proposed_by=NULL,
      proposal_until=NULL,updated_at=now_ts WHERE app_id=aid AND principal_id=pid;
  ELSIF op='budget.advance' THEN
    IF ver<>1 THEN
      PERFORM 1 FROM public.notify_app_budget_active WHERE app_id=aid AND active_version=ver-1 FOR UPDATE;
      IF NOT FOUND THEN RAISE serialization_failure; END IF;
    END IF;
    INSERT INTO public.notify_app_budget_policy(app_id,version,daily_auto_sms_limit,created_by)
    VALUES (aid,ver,(spec->>'daily_segments')::int,p_actor);
    IF ver=1 THEN
      INSERT INTO public.notify_app_budget_active(app_id,active_version,updated_by)
      VALUES (aid,ver,p_actor);
    ELSE
      UPDATE public.notify_app_budget_active SET active_version=ver,updated_at=now_ts,updated_by=p_actor
       WHERE app_id=aid AND active_version=ver-1;
      IF NOT FOUND THEN RAISE serialization_failure; END IF;
    END IF;
  ELSIF op='template.create' THEN
    INSERT INTO public.notify_app_template_grant(app_id,template_kind,template_id,version,channel,category,
      content_digest,sign_id,variable_schema,template_source_enc,source_version,created_by)
    VALUES (aid,spec->>'kind',(spec->>'template_id')::bigint,ver,spec->>'channel',spec->>'category',
      spec->>'digest',(spec->>'sign_id')::bigint,spec->'schema',decode(spec->>'sealed','hex'),
      (spec->>'source_version')::smallint,p_actor);
  ELSIF op='template.disable' THEN
    UPDATE public.notify_app_template_grant SET is_active=false
      WHERE (app_id,template_kind,template_id,version,channel)=
       (aid,spec->>'kind',(spec->>'template_id')::bigint,ver,spec->>'channel') AND is_active;
    IF NOT FOUND THEN RAISE no_data_found; END IF;
  ELSIF op='callback.rotate' THEN
    INSERT INTO public.notify_app_callback_meta(app_id,v2_callback_enabled,config_version,
      url_sha256,secret_cipher_sha256,callback_key_version)
    SELECT aid,(spec->>'enabled')::boolean,ver,spec->>'url_digest',spec->>'cipher_digest',(spec->>'key_version')::int
     WHERE ver=1 OR EXISTS (SELECT FROM public.notify_app_callback_meta WHERE app_id=aid AND config_version=ver-1)
    ON CONFLICT (app_id) DO UPDATE SET v2_callback_enabled=excluded.v2_callback_enabled,
      config_version=excluded.config_version,url_sha256=excluded.url_sha256,updated_at=now_ts,
      secret_cipher_sha256=excluded.secret_cipher_sha256,callback_key_version=excluded.callback_key_version
     WHERE notify_app_callback_meta.config_version=excluded.config_version-1;
    IF NOT FOUND THEN RAISE serialization_failure; END IF;
  ELSIF op IN ('handover.request','handover.confirm') THEN
    IF p_actor IN (owner_id,p.owner_account_id) OR owner_id=p.owner_account_id
      OR NOT EXISTS (SELECT FROM public.user_account u WHERE u.id=owner_id AND u.status=1 AND u.dept=dept_name)
    THEN RAISE insufficient_privilege; END IF;
    IF op='handover.request' THEN
      UPDATE public.notify_principal SET next_owner=owner_id,proposed_by=p_actor,
        proposal_until=now_ts+interval '15 minutes',updated_at=now_ts
       WHERE app_id=aid AND principal_id=pid AND (proposal_until IS NULL OR proposal_until<=now_ts);
      IF NOT FOUND THEN RAISE serialization_failure; END IF;
    ELSE
      IF p.next_owner IS DISTINCT FROM owner_id OR p.proposed_by=p_actor OR p.proposal_until<=clock_timestamp()
         OR NOT EXISTS (SELECT FROM public.user_account u WHERE u.id=p.proposed_by
                          AND u.role='approver' AND u.status=1 AND u.dept=dept_name)
      THEN RAISE insufficient_privilege; END IF;
      UPDATE public.notify_principal SET next_owner=NULL,proposed_by=NULL,proposal_until=NULL,
        owner_account_id=owner_id,owner_auth_generation=owner_auth_generation+1,updated_at=now_ts
       WHERE app_id=aid AND principal_id=pid;
    END IF;
  ELSE RAISE invalid_parameter_value;
  END IF;
END $$;
ALTER FUNCTION public.notify_configure(bigint,bigint,text,jsonb) OWNER TO sms_notify_writer;
REVOKE ALL ON FUNCTION public.notify_configure(bigint,bigint,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_configure(bigint,bigint,text,jsonb) TO sms_accept;

-- 受理时尚无腿标识。仅受理身份可在第一次写入前按统一顺序锁住当前授权。
GRANT SELECT(cred_hash_version,prev_cred_hash_version,prev_key_expires_at)
 ON public.notify_credential TO sms_channel_auth_verifier;
CREATE FUNCTION public.notify_lock_admission(
  aid bigint, pid uuid, cid uuid, generation bigint, cred_ver int, policy uuid, ver bigint,
  required_scope text, paid boolean, templates jsonb, initiator bigint
) RETURNS void LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path=pg_catalog AS $$
DECLARE k record; owner_id bigint; count_locked int; authenticated boolean; t timestamptz;
BEGIN
  IF session_user<>'sms_accept' OR jsonb_typeof(templates) IS DISTINCT FROM 'array'
     OR jsonb_array_length(templates)>100 OR paid IS NULL OR required_scope IS NULL
     OR required_scope NOT IN ('send','query','preview','discover','templates','capabilities:health')
  THEN RAISE insufficient_privilege; END IF;
  SELECT p.owner_account_id INTO STRICT owner_id FROM public.notify_principal p
    WHERE p.app_id=aid AND p.principal_id=pid;
  PERFORM 1 FROM public.notify_account_lock u JOIN public.app a ON a.id=aid
    WHERE u.id IN (owner_id,initiator) AND u.status=1 AND u.dept=a.dept AND u.dept<>''
      AND a.status=1 ORDER BY u.id;
  GET DIAGNOSTICS count_locked=ROW_COUNT;
  IF count_locked<>1+(initiator IS NOT NULL AND initiator<>owner_id)::int THEN
    RAISE insufficient_privilege;
  END IF;
  IF paid THEN
    PERFORM 1 FROM public.notify_app_budget_active WHERE app_id=aid FOR UPDATE;
    IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  END IF;
  PERFORM 1 FROM public.notify_principal WHERE app_id=aid AND principal_id=pid AND is_active
     AND owner_account_id=owner_id AND owner_auth_generation=generation AND active_policy_id=policy FOR SHARE;
  IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  PERFORM 1 FROM public.notify_policy_active WHERE app_id=aid AND policy_id=policy AND active_version=ver FOR SHARE;
  IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  PERFORM 1 FROM public.notify_credential WHERE app_id=aid AND principal_id=pid
    AND credential_id=cid AND policy_id=policy FOR SHARE;
  IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  FOR k IN SELECT * FROM jsonb_to_recordset(templates)
       AS x(kind text,id bigint,version int,channel text,digest text)
       ORDER BY x.kind COLLATE "C",x.id,x.version,x.channel COLLATE "C"
  LOOP
    PERFORM 1 FROM public.notify_app_template_grant g WHERE g.app_id=aid
      AND (g.template_kind,g.template_id,g.version,g.channel,g.content_digest)
          =(k.kind,k.id,k.version,k.channel,k.digest) AND g.is_active FOR SHARE;
    IF NOT FOUND THEN RAISE insufficient_privilege; END IF;
  END LOOP;
  t:=clock_timestamp();
  SELECT EXISTS(SELECT FROM public.notify_credential c WHERE c.credential_id=cid
    AND c.revoked_at IS NULL AND c.expires_at>t AND required_scope=ANY(c.scopes)
    AND (c.cred_hash_version=cred_ver OR (c.prev_cred_hash_version=cred_ver
                                            AND c.prev_key_expires_at>t))) INTO authenticated;
  IF authenticated IS NOT TRUE THEN RAISE insufficient_privilege; END IF;
END $$;
ALTER FUNCTION public.notify_lock_admission(bigint,uuid,uuid,bigint,int,uuid,bigint,text,boolean,jsonb,bigint)
 OWNER TO sms_channel_auth_verifier;
REVOKE ALL ON FUNCTION public.notify_lock_admission(bigint,uuid,uuid,bigint,int,uuid,bigint,text,boolean,jsonb,bigint)
 FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.notify_lock_admission(bigint,uuid,uuid,bigint,int,uuid,bigint,text,boolean,jsonb,bigint)
 TO sms_accept;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',1,'foundation','d2bd65d8400525cf0c6be9752529d2c5e705b5442c7e1bd82cdcfb6dd8c890a4');
ALTER TABLE public.notify_principal ADD CONSTRAINT fk_n01_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',2,'fk_n01_app_add','23886e94487d6935dba1674dddd2825681ded1ecd123c9d778038d01d9c83678');
ALTER TABLE public.notify_principal ADD CONSTRAINT fk_n02_user_account FOREIGN KEY(owner_account_id) REFERENCES public.user_account(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',3,'fk_n02_user_account_add','4b5d5fba48d585da96f4c23aaf71f2d409fe7d6161ea5dc215d24684fd3ec22c');
ALTER TABLE public.notify_credential_policy ADD CONSTRAINT fk_n03_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',4,'fk_n03_app_add','c499cf4920042322baae315addb5dfa1bf33ffb175fb66f2957c46238f9238fd');
ALTER TABLE public.notify_credential_policy ADD CONSTRAINT fk_n04_user_account FOREIGN KEY(created_by) REFERENCES public.user_account(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',5,'fk_n04_user_account_add','b15b63b75a8dea4e9fec3c443e4343595fa6f5dddf14395a1177737a05715968');
ALTER TABLE public.notify_policy_active ADD CONSTRAINT fk_n05_user_account FOREIGN KEY(updated_by) REFERENCES public.user_account(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',6,'fk_n05_user_account_add','fb2cc5adecdedebeeeb5e89b6e97c51fcfc5c28e8333621706cde9911cdcda10');
ALTER TABLE public.notify_credential ADD CONSTRAINT fk_n06_user_account FOREIGN KEY(created_by) REFERENCES public.user_account(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',7,'fk_n06_user_account_add','97da50a52f23106a4c54b5ae4502a6e5464d5ac6c0cf72bba5846d228c412cca');
ALTER TABLE public.notify_order ADD CONSTRAINT fk_n07_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',8,'fk_n07_app_add','a5415ac9d1fbe154f345b8e7ee7b8e9008e2c948a1a93c6cf36f5053878210d9');
ALTER TABLE public.notify_idempotency ADD CONSTRAINT fk_n08_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',9,'fk_n08_app_add','67933182496381b9e50cff769626a7b533b467de518fe6783549d34ff4af307d');
ALTER TABLE public.notify_order_jti ADD CONSTRAINT fk_n09_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',10,'fk_n09_app_add','b52ece7cb3ac539646772c0b95c9ce4f9b309bb6d41745ff29c53c311b728fa9');
ALTER TABLE public.notify_app_budget_policy ADD CONSTRAINT fk_n10_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',11,'fk_n10_app_add','52691f560f2c59369677789cf4244282ebbee2942e493fc2d05cd7fcb75a373a');
ALTER TABLE public.notify_app_budget_policy ADD CONSTRAINT fk_n11_user_account FOREIGN KEY(created_by) REFERENCES public.user_account(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',12,'fk_n11_user_account_add','f207c8439d162726b78a847f4d0f3e9d852f79dbccc78e4aed0f664eabe53f19');
ALTER TABLE public.notify_app_budget_active ADD CONSTRAINT fk_n12_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',13,'fk_n12_app_add','bd15b353cadd6c2aec034abaeb45e125ed598f56126fc38788415327c0d47403');
ALTER TABLE public.notify_app_budget_active ADD CONSTRAINT fk_n13_user_account FOREIGN KEY(updated_by) REFERENCES public.user_account(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',14,'fk_n13_user_account_add','0bc6fff5429b74eea5c27ad8e6c9332fe6fc39d478aaf16669fb2cf6e76694e2');
ALTER TABLE public.notify_auto_app_day ADD CONSTRAINT fk_n14_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',15,'fk_n14_app_add','a9c5766aa9e58408e0f10806ba038493b64a115fde437c48f62552d1de8dd138');
ALTER TABLE public.notify_bridged_sms_batches ADD CONSTRAINT fk_n15_sms_batch FOREIGN KEY(sms_batch_id) REFERENCES public.sms_batch(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',16,'fk_n15_sms_batch_add','a1e15db5e6339f3cb4c87a92038f59bf5913f4ec465756642b507178e8f4ab62');
ALTER TABLE public.notify_bridged_sms_batches ADD CONSTRAINT fk_n16_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',17,'fk_n16_app_add','2b67a54ade7de81160935b10c3bd4a313eb9bbdc96fa49e9ebea6b01924e7ff1');
ALTER TABLE public.notify_app_callback_meta ADD CONSTRAINT fk_n17_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',18,'fk_n17_app_add','2b6b2228f42af57b8a8f5d3cfa21a803ea49c979cc3e487ee16445a3d3f89702');
ALTER TABLE public.notify_callback_task ADD CONSTRAINT fk_n18_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',19,'fk_n18_app_add','3f8b0990ca45d268914ad8e1302d9c06bf4547ae9a7eb31e2482ba7ed211b1ff');
ALTER TABLE public.notify_intent_guard ADD CONSTRAINT fk_n19_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',20,'fk_n19_app_add','b32f22015c62660bcd73e9ced927267f36b5ea094f081e195fb7c99f4ce73c88');
ALTER TABLE public.notify_app_template_grant ADD CONSTRAINT fk_n20_app FOREIGN KEY(app_id) REFERENCES public.app(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',21,'fk_n20_app_add','573271f13fc8862e49240221da9cabc40f150fa1817f8d6b91d9b127dc77515b');
ALTER TABLE public.notify_app_template_grant ADD CONSTRAINT fk_n21_sms_sign FOREIGN KEY(sign_id) REFERENCES public.sms_sign(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',22,'fk_n21_sms_sign_add','772978fdb1154cc4c6ee7c1e112eadbd5995bd57392719272d9948adf683e33d');
ALTER TABLE public.notify_app_template_grant ADD CONSTRAINT fk_n22_user_account FOREIGN KEY(created_by) REFERENCES public.user_account(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',23,'fk_n22_user_account_add','b0984642e13576644f7c4068dddc134116b44bf67e799cc98cdbfd22dde085c3');
ALTER TABLE public.notify_approval ADD CONSTRAINT fk_n23_user_account FOREIGN KEY(owner_account_id) REFERENCES public.user_account(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',24,'fk_n23_user_account_add','8916c0f658dd474bf0dc9c2e5ca200589e596311cd820bbd74c8ca71052a24ec');
ALTER TABLE public.notify_approval ADD CONSTRAINT fk_n24_user_account FOREIGN KEY(initiator_account_id) REFERENCES public.user_account(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',25,'fk_n24_user_account_add','a3e4d46f2c20fea6f35796c89f481d695f3db5347c5f2ce7b799d85c02ca0269');
ALTER TABLE public.notify_approval ADD CONSTRAINT fk_n25_user_account FOREIGN KEY(approver_account_id) REFERENCES public.user_account(id) ON DELETE RESTRICT NOT VALID;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',26,'fk_n25_user_account_add','fa8d1635f0acf8de32d0de044d1b170ca9f94a89e633b9b937c801940b2a00cc');
ALTER TABLE public.notify_principal VALIDATE CONSTRAINT fk_n01_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',27,'fk_n01_app_validate','2ef6ad5767340ad01242605481fac9255feb2f5f6dbb76a392a016d0df85fd2c');
ALTER TABLE public.notify_principal VALIDATE CONSTRAINT fk_n02_user_account;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',28,'fk_n02_user_account_validate','9bcfb4891e7fe38b94630b2bda6ca3265033a453de048c523204cca38c59520f');
ALTER TABLE public.notify_credential_policy VALIDATE CONSTRAINT fk_n03_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',29,'fk_n03_app_validate','52c554a87f176d5f1f063087d12d77338468cf9152ecb0c87248a85aee62a7e5');
ALTER TABLE public.notify_credential_policy VALIDATE CONSTRAINT fk_n04_user_account;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',30,'fk_n04_user_account_validate','fd7776c790f2007ebb19561e8c6e86b0884291ae9ce4e6994b82355eb05b5826');
ALTER TABLE public.notify_policy_active VALIDATE CONSTRAINT fk_n05_user_account;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',31,'fk_n05_user_account_validate','54d5f3b382088a0c637a8f29679ddc213ca0fdbb87ee4481a3f65921fa2655e9');
ALTER TABLE public.notify_credential VALIDATE CONSTRAINT fk_n06_user_account;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',32,'fk_n06_user_account_validate','05c6f98128aa35be9d5bba8137d047116d1b15ca207310f96e91d71a9c898778');
ALTER TABLE public.notify_order VALIDATE CONSTRAINT fk_n07_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',33,'fk_n07_app_validate','eeacd854cec4b50333a7c44144c0bc7fc9214bea00674572b1a302aae0bf94ff');
ALTER TABLE public.notify_idempotency VALIDATE CONSTRAINT fk_n08_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',34,'fk_n08_app_validate','616d720f1671fcd3413b9769d222ac91fdeba12feee10d29d02491538c1dee41');
ALTER TABLE public.notify_order_jti VALIDATE CONSTRAINT fk_n09_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',35,'fk_n09_app_validate','758eec6771c38a0b4e790df28620446383697740c5d059aa1dadb0260174256a');
ALTER TABLE public.notify_app_budget_policy VALIDATE CONSTRAINT fk_n10_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',36,'fk_n10_app_validate','9fbc84c0b40ac569f5067297dadd3b0394eb3305f49415b6e986669322f7c2bb');
ALTER TABLE public.notify_app_budget_policy VALIDATE CONSTRAINT fk_n11_user_account;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',37,'fk_n11_user_account_validate','50d40ee549a7369c5f0a4015cf483a20bb387cf73f7961bb3644aff067e89abb');
ALTER TABLE public.notify_app_budget_active VALIDATE CONSTRAINT fk_n12_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',38,'fk_n12_app_validate','4543d01facd87104205b894c28234ab2379534bc5e14ce6cab5e27635105d8ec');
ALTER TABLE public.notify_app_budget_active VALIDATE CONSTRAINT fk_n13_user_account;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',39,'fk_n13_user_account_validate','9f8878b32cc6264744b96a90644aae6aed41d4c65ed8bf9428ad5ff5e2e71a5d');
ALTER TABLE public.notify_auto_app_day VALIDATE CONSTRAINT fk_n14_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',40,'fk_n14_app_validate','564f6a1ac262dc37fd4e1c918f7c0022e7c8f562efe70e329044acadb931b6de');
ALTER TABLE public.notify_bridged_sms_batches VALIDATE CONSTRAINT fk_n15_sms_batch;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',41,'fk_n15_sms_batch_validate','d6f7814a80e91d3b853c11784a0f8894ba7c0b41aca5030da3a98640d998a959');
ALTER TABLE public.notify_bridged_sms_batches VALIDATE CONSTRAINT fk_n16_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',42,'fk_n16_app_validate','758c8df8691b766530a819fec93fd77b18a698ac617e7925a281609f4f92c39e');
ALTER TABLE public.notify_app_callback_meta VALIDATE CONSTRAINT fk_n17_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',43,'fk_n17_app_validate','85bf1a9ae9942104240e783ce419975c9b53cc7b20daa0d9af57da5792449f44');
ALTER TABLE public.notify_callback_task VALIDATE CONSTRAINT fk_n18_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',44,'fk_n18_app_validate','7cb92d29f7654c49d3cea57886d5e08db3c17cc9e39145c2dfb1a5a6cac05eab');
ALTER TABLE public.notify_intent_guard VALIDATE CONSTRAINT fk_n19_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',45,'fk_n19_app_validate','5a3574eb74bd1efc645df7a5446e27a8f407ed8579f4219e24e15a09238af7d3');
ALTER TABLE public.notify_app_template_grant VALIDATE CONSTRAINT fk_n20_app;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',46,'fk_n20_app_validate','c9052c615fed5e8c0d694fc43e5da4b268900a9a3b46a7c2bcfe21a17200907d');
ALTER TABLE public.notify_app_template_grant VALIDATE CONSTRAINT fk_n21_sms_sign;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',47,'fk_n21_sms_sign_validate','9f0103fc0cddd9f0983c32356d1786a07b79ed72c41b65969a8e3495662277c7');
ALTER TABLE public.notify_app_template_grant VALIDATE CONSTRAINT fk_n22_user_account;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',48,'fk_n22_user_account_validate','3995a645bb06efe0409e5a3cf06281cad544d178c6c64f3c40359600a54069f3');
ALTER TABLE public.notify_approval VALIDATE CONSTRAINT fk_n23_user_account;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',49,'fk_n23_user_account_validate','115e4335bbffd2b9b3605432fa6562dbe058b6f52766a906f89c7f6854b62154');
ALTER TABLE public.notify_approval VALIDATE CONSTRAINT fk_n24_user_account;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',50,'fk_n24_user_account_validate','5b7e422518b1264d94975acbd0a3936d377f2f351bac347a7fe5bcf18515399d');
ALTER TABLE public.notify_approval VALIDATE CONSTRAINT fk_n25_user_account;
INSERT INTO public.notify_migration_substeps(migration_rev,step_no,step_name,ddl_sha256)
VALUES ('0004_qingluan_v2_foundation',51,'fk_n25_user_account_validate','ecd71bfbdad663909dfe9cd4b8e2274778b1daceb08a66aa7c1bece9860b5ff3');
