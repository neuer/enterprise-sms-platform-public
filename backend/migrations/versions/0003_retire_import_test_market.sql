-- D131。停旧版本写入后执行，旧任务必须由原流程完成或由授权人员处置。
LOCK TABLE import_task, import_phone, sms_batch, sms_chunk, sms_uncertain_resolution,
    sys_config, outbox_event IN SHARE ROW EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM import_phone) OR EXISTS (
        SELECT 1 FROM import_task
        WHERE state<>'consumed' OR payload_purged_at IS NULL OR invalid_file IS NOT NULL
           OR parse_status<>'ready'
    ) THEN
        RAISE EXCEPTION 'retirement blocked: drain import payloads with previous housekeeping';
    END IF;
    IF EXISTS (
        SELECT 1 FROM sms_batch b
        WHERE (b.category='market' OR b.is_test)
          AND b.status NOT IN ('rejected','expired','cancelled','completed','completed_unknown')
    ) OR EXISTS (
        SELECT 1 FROM sms_chunk c JOIN sms_batch b ON b.id=c.batch_id
        WHERE (b.category='market' OR b.is_test)
          AND c.status NOT IN ('submitted','failed','uncertain','unknown_terminal')
    ) THEN
        RAISE EXCEPTION 'retirement blocked: resolve pending market or test sends';
    END IF;
    IF EXISTS (
        SELECT 1 FROM sms_uncertain_resolution r JOIN sms_batch b ON b.id=r.batch_id
        WHERE (b.category='market' OR b.is_test) AND r.action='resend_new_batch'
          AND r.state NOT IN ('effect_applied','closed','approval_rejected','cancelled_before_effect')
    ) THEN
        RAISE EXCEPTION 'retirement blocked: resolve pending market or test resend decisions';
    END IF;
END $$;

REVOKE ALL ON TABLE import_task, import_phone FROM sms_accept, sms_send;
REVOKE ALL ON SEQUENCE import_task_id_seq, import_phone_id_seq FROM sms_accept, sms_send;
REVOKE SELECT (allow_market_api_bulk) ON app FROM sms_send;
UPDATE app SET allowed_categories='verify,notice'
WHERE name='system-uncertain-resend' AND usage_subject_kind='system_effect'
  AND allowed_categories='verify,notice,market';
ALTER TABLE sms_batch ADD CONSTRAINT ck_batch_retired_send_terminal CHECK (
      (category<>'market' AND NOT is_test)
      OR status IN ('rejected','expired','cancelled','completed','completed_unknown')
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
WITH archived AS (
    DELETE FROM sys_config WHERE key IN (
        'market_approval_threshold', 'market_send_window', 'import_expire_hours',
        'unsubscribe_suffix', 'unsubscribe_auto_append', 'market_freq_per_day',
        'import_max_mb', 'import_max_rows', 'test_send_max'
    ) RETURNING key, value, value_type, description, updated_by, updated_at
)
INSERT INTO retired_send_config_archive
    (key, value, value_type, description, updated_by, updated_at)
SELECT key, value, value_type, description, updated_by, updated_at FROM archived;
ALTER TABLE sys_config ADD CONSTRAINT ck_sys_config_retired_send
    CHECK (key NOT IN (
        'market_approval_threshold', 'market_send_window', 'import_expire_hours',
        'unsubscribe_suffix', 'unsubscribe_auto_append', 'market_freq_per_day',
        'import_max_mb', 'import_max_rows', 'test_send_max'
    ));

-- 号码包已排空。仅终止两类已无工作对象的调度，保留历史记录和其他任务。
UPDATE outbox_event
SET state='completed', completed_at=now(), updated_at=now(),
    lease_id=NULL, lease_expires_at=NULL, last_error='import_retired'
WHERE state<>'completed' AND (
    (task_name='app.tasks.process_import'
     AND event_type='import.ready' AND aggregate_type='import_task'
     AND args=jsonb_build_array(aggregate_id))
 OR (task_name='app.tasks.outbox.trigger_job'
     AND event_type='job.trigger' AND aggregate_type='job'
     AND aggregate_id='dispatch_imports' AND args='["app.tasks.dispatch_imports"]'::jsonb)
);
ALTER TABLE outbox_event ADD CONSTRAINT ck_outbox_retired_import_closed CHECK (
      state='completed' OR (
        task_name<>'app.tasks.process_import'
        AND NOT (task_name='app.tasks.outbox.trigger_job'
                 AND args->>0='app.tasks.dispatch_imports')
      )
    );
