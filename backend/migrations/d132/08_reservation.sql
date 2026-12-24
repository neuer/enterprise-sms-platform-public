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
