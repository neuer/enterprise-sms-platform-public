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
