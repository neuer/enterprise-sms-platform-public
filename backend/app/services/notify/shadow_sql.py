"""在同一只读快照内独立重算业务量、财务量与回执归属。只返回数量。"""

from sqlalchemy import text

DAY = text("""
WITH parents AS MATERIALIZED (
    SELECT order_id, overall_status, terminal_at, allow_sms, strategy_mode FROM notify_order
    WHERE created_at>=:lo AND created_at<:hi
), legs AS (
    SELECT o.order_id, count(l.leg_id) n, count(*) FILTER(WHERE channel='sms') sms,
      count(*) FILTER(WHERE l.status='delivered') delivered,
      count(*) FILTER(WHERE l.status='accepted_by_provider') accepted,
      count(*) FILTER(WHERE l.status='unknown_terminal') unknown,
      count(*) FILTER(WHERE l.status='expired') expired,
      count(*) FILTER(WHERE l.status='cancelled') cancelled,
      count(*) FILTER(WHERE l.status='rejected_policy') denied,
      count(*) FILTER(WHERE l.status NOT IN (
        'unknown_terminal','failed','expired','rejected_policy','rejected_safe',
        'cancelled','delivered','accepted_by_provider')) open_count
    FROM parents o LEFT JOIN notify_leg l USING(order_id) GROUP BY o.order_id
), business AS (
    SELECT count(*) AS orders, coalesce(sum(n),0)::bigint AS legs,
      count(*) FILTER(WHERE o.terminal_at IS NULL) AS pending,
      count(*) FILTER(WHERE o.overall_status='completed_unknown') AS unknown_orders,
      count(*) FILTER(WHERE o.overall_status='accepted_by_provider') AS provider_accepted_orders,
      count(*) FILTER(WHERE o.overall_status='partial_delivered') AS partial_orders,
      count(*) FILTER(WHERE o.overall_status='delivered') AS delivered_orders,
      count(*) FILTER(WHERE o.overall_status='failed') AS failed_orders,
      count(*) FILTER(WHERE o.overall_status='cancelled') AS cancelled_orders,
      count(*) FILTER(WHERE o.overall_status='rejected') AS rejected_orders,
      count(*) FILTER(WHERE o.overall_status='expired') AS expired_orders,
      count(*) FILTER(WHERE n=0 OR sms>1 OR (sms=1)<>allow_sms
       OR (strategy_mode='fallback' AND (n<>2 OR sms<>1))
       OR (o.terminal_at IS NOT NULL AND (open_count>0 OR
          o.overall_status IS DISTINCT FROM CASE
           WHEN o.overall_status='rejected' AND denied=n THEN 'rejected'
           WHEN expired=n THEN 'expired'
           WHEN cancelled=n THEN 'cancelled'
           WHEN unknown>0 THEN 'completed_unknown'
           WHEN delivered=n OR (strategy_mode='fallback' AND delivered>0) THEN 'delivered'
           WHEN delivered+accepted=n OR (strategy_mode='fallback' AND accepted>0)
             THEN 'accepted_by_provider'
           WHEN delivered+accepted>0 THEN 'partial_delivered' ELSE 'failed' END)))
       AS parent_mismatch
    FROM parents o JOIN legs USING(order_id)
), batches AS (
    SELECT count(*) AS batches,count(src.sms_batch_id) AS bridges,
       count(*) FILTER(WHERE src.sms_batch_id IS NOT NULL AND mp.leg_id IS NULL)
       AS orphan_source
    FROM sms_batch b LEFT JOIN v_bridged_sms_batches src ON src.sms_batch_id=b.id
    LEFT JOIN notify_sms_bridge_map mp ON mp.sms_batch_id=b.id
    WHERE b.created_at>=:lo AND b.created_at<:hi AND NOT b.is_test
), attempts AS (
    SELECT l.leg_id,l.status,count(a.invoke_started_at) starts,
      count(*) FILTER(WHERE a.invoke_started_at IS NOT NULL AND a.outcome=l.status) proofs
    FROM parents p JOIN notify_leg l USING(order_id)
    LEFT JOIN notify_leg_attempt a ON a.leg_id=l.leg_id
    WHERE l.channel<>'sms' GROUP BY l.leg_id,l.status
), providers AS (
    SELECT count(*) FILTER(WHERE starts>1 OR
         (status IN ('accepted_by_provider','delivered','rejected_safe') AND proofs<>1))
      AS attempt_mismatch FROM attempts
)
SELECT * FROM business CROSS JOIN batches CROSS JOIN providers
""")

# 批次、用量和快照按物理消息的上海创建日计入。即使回执次日到达也不迁财务日。
BRIDGES = text("""
WITH links AS MATERIALIZED (
 SELECT m.leg_id,m.activation_generation,m.recipient_ref,m.sms_batch_id,
   m.sms_message_id,m.sms_message_created_at,m.quota_cost,o.app_id,o.category,
   o.quota_cost_expected,l.template_id,l.status,l.order_id,l.activation_generation AS leg_gen,
   l.channel
 FROM notify_sms_bridge_map m JOIN notify_leg l USING(leg_id)
 JOIN notify_order o ON o.order_id=l.order_id
 WHERE m.sms_message_created_at>=:lo AND m.sms_message_created_at<:hi
), detail AS (
 SELECT k.*,b.created_at batch_created_at,b.segments,b.quota_cost batch_cost,
   f.status message_status,
   h.state hold_state,h.cost_segments,h.shanghai_date,
   r.quota_cost usage_cost,r.state usage_state,r.usage_date,
   (b.id IS NULL OR f.id IS NULL OR src.sms_batch_id IS NULL OR k.channel<>'sms'
      OR k.activation_generation<>k.leg_gen OR f.batch_id IS DISTINCT FROM b.id
      OR (b.app_id,b.category,b.is_test,b.channel,b.template_id)
         IS DISTINCT FROM (k.app_id,k.category,false,'api',k.template_id)
      OR b.biz_id IS DISTINCT FROM h.bridge_biz_id OR b.resend_of IS NOT NULL
      OR (SELECT count(*) FROM sms_message x WHERE x.batch_id=k.sms_batch_id)<>1)
    AS bad_link,
   (r.id IS NULL OR r.request_key IS DISTINCT FROM h.bridge_usage_key
      OR r.request_key IS DISTINCT FROM
          public.notify_usage_key(k.app_id,h.bridge_biz_id,h.shanghai_date)
      OR (r.app_id,r.category,r.dept,r.subject_kind)
         IS DISTINCT FROM (k.app_id,k.category,b.dept,'api_app')
      OR k.quota_cost_expected IS DISTINCT FROM k.quota_cost
      OR NOT EXISTS (
      SELECT FROM usage_quota_entry q WHERE q.reservation_id=r.id
        GROUP BY q.reservation_id HAVING count(*)=3 AND bool_and(q.usage_date=r.usage_date
            AND q.amount=k.quota_cost
            AND q.dimension_value=CASE q.dimension_kind
                WHEN 'app' THEN k.app_id::text WHEN 'dept' THEN b.dept
                WHEN 'volume' THEN k.app_id::text||':'||k.category END
            AND q.projection_key='quota:'||CASE q.dimension_kind
                WHEN 'volume' THEN 'volume:app' ELSE q.dimension_kind END
                ||':'||q.dimension_value||':'||to_char(q.usage_date,'YYYYMMDD'))))
    AS bad_reservation,
   (f.status IN ('delivered','failed') AND (k.status IS DISTINCT FROM f.status OR
      ro.outcome_status IS DISTINCT FROM f.status))
     OR (k.status IN ('delivered','failed') AND k.status IS DISTINCT FROM f.status)
     OR (f.status='delivered' AND f.report_event_key IS NULL)
     OR (f.report_event_key IS NOT NULL AND
       (e.event_key IS NULL OR z.event_key IS NULL OR NOT z.projection_changed
        OR e.message_status IS DISTINCT FROM f.status
        OR (z.batch_id,z.message_id,z.message_created_at) IS DISTINCT FROM
          (f.batch_id,f.id,f.created_at))) AS bad_vendor,
   (k.status IN ('unknown_pending','unknown_terminal','bridge_commit_unknown')
        OR f.status IN ('unknown','other')) AND
        (r.state IS DISTINCT FROM 'committed' OR h.state IS NULL
         OR h.state NOT IN ('committed','committed_unknown')) AS uncertain_refund
 FROM links k LEFT JOIN sms_batch b ON b.id=k.sms_batch_id
 LEFT JOIN v_bridged_sms_batches src ON src.sms_batch_id=k.sms_batch_id AND src.app_id=k.app_id
 LEFT JOIN sms_message f ON (f.id,f.created_at)=(k.sms_message_id,k.sms_message_created_at)
 LEFT JOIN usage_reservation r ON r.id=b.usage_reservation_id
 LEFT JOIN notify_auto_hold h ON (h.leg_id,h.activation_generation)
    =(k.leg_id,k.activation_generation)
 LEFT JOIN notify_recipient_outcome ro ON (ro.order_id,ro.leg_id,ro.recipient_ref)
    =(k.order_id,k.leg_id,k.recipient_ref)
 LEFT JOIN report_event e ON e.event_key=f.report_event_key
 LEFT JOIN report_event_projection z ON z.event_key=e.event_key
), missing AS (
 SELECT count(*) AS without_map
 FROM notify_order o JOIN notify_leg l USING(order_id)
 WHERE o.created_at>=:lo AND o.created_at<:hi AND l.channel='sms'
   AND (l.bridged_at IS NOT NULL OR l.status IN
      ('dispatched_sms','awaiting_report','balance_blocked','delivered'))
   AND NOT EXISTS (SELECT FROM notify_sms_bridge_map m
     WHERE (m.leg_id,m.activation_generation,m.recipient_ref)
         =(l.leg_id,l.activation_generation,l.recipient_ref))
), unlinked AS (
 SELECT count(*) AS orphan_charge FROM notify_auto_hold h
 LEFT JOIN notify_sms_bridge_map m USING(leg_id,activation_generation)
 WHERE h.shanghai_date=:day AND h.state IN ('committed','committed_unknown') AND m.leg_id IS NULL
), vendor AS (
 SELECT count(*) AS orphan_receipt FROM report_event e
 LEFT JOIN report_event_projection p USING(event_key)
 LEFT JOIN unmatched_report u USING(event_key)
 WHERE e.created_at>=:lo AND e.created_at<:hi
   AND (p.event_key IS NULL OR u.event_key IS NOT NULL)
), receipts AS (
 SELECT count(*) AS unmatched FROM unmatched_report u
 WHERE u.created_at>=:lo AND u.created_at<:hi
)
SELECT count(*) AS sms_legs,coalesce(sum(quota_cost),0)::bigint AS billed,
 coalesce(sum(usage_cost),0)::bigint AS ledger_segments,
 count(*) FILTER(WHERE message_status='delivered') AS delivered_sms,
 count(*) FILTER(WHERE message_status='failed') AS failed_sms,
 count(*) FILTER(WHERE message_status IN ('unknown','other')) AS unknown_sms,
 count(*) FILTER(WHERE bad_link) + (SELECT without_map FROM missing) AS mapping_mismatch,
 count(*) FILTER(WHERE bad_reservation OR usage_state IS DISTINCT FROM 'committed'
    OR hold_state IS NULL OR hold_state NOT IN ('committed','committed_unknown')
    OR quota_cost IS DISTINCT FROM segments OR quota_cost IS DISTINCT FROM batch_cost
    OR quota_cost IS DISTINCT FROM usage_cost OR quota_cost IS DISTINCT FROM cost_segments)
    AS ledger_mismatch,
 count(*) FILTER(WHERE usage_date IS DISTINCT FROM :day OR shanghai_date IS DISTINCT FROM :day
    OR batch_created_at<:lo OR batch_created_at>=:hi)
    AS day_mismatch,
 count(*) FILTER(WHERE uncertain_refund) AS unknown_refund,
 count(*) FILTER(WHERE bad_vendor) AS receipt_mismatch,
 (SELECT orphan_charge FROM unlinked) AS orphan_charge,
 (SELECT orphan_receipt FROM vendor) AS orphan_receipt,
 (SELECT unmatched FROM receipts) AS unmatched
FROM detail
""")

FINANCE = text("""
WITH actual AS (
  SELECT b.app_id,b.dept,b.category,b.is_test,count(*) n,sum(b.segments) cost,
   count(*) FILTER(WHERE m.status='delivered') delivered,
   count(*) FILTER(WHERE m.status='failed') failed,
   count(*) FILTER(WHERE m.status IN ('unknown','other')) other
  FROM sms_message m JOIN sms_batch b ON b.id=m.batch_id
  WHERE m.created_at>=:lo AND m.created_at<:hi
  GROUP BY b.app_id,b.dept,b.category,b.is_test
), totals AS (
  SELECT scope.dim_type,scope.dim_value,cat.category,x.test_scope,
    sum(n) n,sum(cost) cost,sum(delivered) delivered,sum(failed) failed,sum(other) other
  FROM actual a CROSS JOIN LATERAL (VALUES ('app',a.app_id::text),('dept',a.dept),
    ('all','')) scope(dim_type,dim_value)
  CROSS JOIN LATERAL (VALUES(a.category),('all')) cat(category)
  CROSS JOIN LATERAL (VALUES ('all'),(CASE WHEN a.is_test THEN 'test' ELSE 'normal' END))
    x(test_scope)
  WHERE scope.dim_type<>'app' OR a.app_id IS NOT NULL
  GROUP BY 1,2,3,4
), snapshots AS (SELECT * FROM stat_daily WHERE stat_date=:day)
SELECT count(*) FILTER(WHERE (t.n,t.cost,t.delivered,t.failed,t.other)
 IS DISTINCT FROM (s.total,s.total_segments,s.delivered,s.failed,s.unknown_cnt)) AS daily_mismatch,
 COALESCE(sum(t.cost) FILTER(WHERE dim_type='all' AND category='all'
     AND test_scope='normal'),0)::bigint AS physical_segments,
 COALESCE(sum(s.total_segments) FILTER(WHERE dim_type='all' AND category='all'
     AND test_scope='normal'),0)::bigint AS snapshot_segments
FROM totals t FULL JOIN snapshots s USING(dim_type,dim_value,category,test_scope)
""")

HEALTH = text("""
WITH population AS (
 SELECT status FROM notify_leg WHERE created_at>=date_trunc(
     'day',statement_timestamp() AT TIME ZONE 'Asia/Shanghai') AT TIME ZONE 'Asia/Shanghai'
    OR status IN ('unknown_pending','bridge_commit_unknown')
)
SELECT count(*) AS total,
 count(*) FILTER(WHERE status IN ('unknown_terminal','unknown_pending','bridge_commit_unknown'))
    AS unknown,
 (SELECT greatest(0,floor(extract(epoch FROM statement_timestamp()-min(not_before))))::bigint
    FROM notify_outbox WHERE status IN ('ready','leased','published')
    AND not_before<=statement_timestamp()) AS queue_age,
 (SELECT value::int FROM sys_config WHERE key='report_timeout_scan_seconds') AS scan_seconds,
 (SELECT 4-count(*) FROM send_runtime_heartbeat WHERE
    component IN ('notify-broker-accept','notify-broker-publish','notify-control-accept',
    'notify-control-publish') AND last_heartbeat_at<=statement_timestamp()
    AND last_heartbeat_at>statement_timestamp()-interval '4 seconds') AS stale_heartbeats,
 (statement_timestamp() AT TIME ZONE 'Asia/Shanghai')::date AS today
FROM population
""")
