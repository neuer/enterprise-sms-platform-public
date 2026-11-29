"""认证失败阈值、IP 防爆破与审计信封对账的 Redis Lua 脚本。"""

from __future__ import annotations

_ENVELOPE_LUA = """
local DUE = 'auth:audit:due'
local OPEN = 'auth:audit:open'
local PREFIX = 'auth:audit:transition:'

local function is_terminal(state)
  return state == 'audited' or state == 'dead' or state == 'orphaned'
end

local function audit_type(audit_key)
  local kind = redis.call('TYPE', audit_key)
  if type(kind) == 'table' then return kind.ok end
  return kind
end

local function field_class(audit_key, expected_id)
  local kind = audit_type(audit_key)
  if kind == 'none' then
    return 'missing_hash'
  end
  if kind ~= 'hash' then return 'schema' end
  local tid = redis.call('HGET', audit_key, 'transition_id') or ''
  if tid ~= '' and tid ~= expected_id then return 'id' end
  local schema = redis.call('HGET', audit_key, 'schema_version') or ''
  if schema ~= '' and schema ~= '1' then
    return 'schema'
  end
  local action = redis.call('HGET', audit_key, 'action') or ''
  if action ~= 'auth_account_locked' and action ~= 'auth_ip_banned' then
    return 'action'
  end
  local provider = redis.call('HGET', audit_key, 'provider_code') or ''
  if provider == '' then return 'provider' end
  local result = redis.call('HGET', audit_key, 'result_code') or ''
  if action == 'auth_account_locked' and result ~= 'ACCOUNT_LOCKED' then
    return 'result'
  end
  if action == 'auth_ip_banned' and result ~= 'RATE_LIMITED' then
    return 'result'
  end
  local count = tonumber(redis.call('HGET', audit_key, 'count') or '')
  if count == nil or count < 1 then return 'count' end
  local remaining = tonumber(redis.call('HGET', audit_key, 'remaining_ttl_seconds') or '')
  if remaining == nil or remaining < 1 then return 'ttl' end
  local ip = redis.call('HGET', audit_key, 'ip') or ''
  if ip == '' then return 'ip' end
  if tonumber(redis.call('HGET', audit_key, 'created_at_ms') or '') == nil then
    return 'created'
  end
  return ''
end

local function orphan_reason(field)
  if field == 'missing_hash' then return 'missing_hash' end
  if field == 'id' then return 'id_mismatch' end
  return 'incomplete_envelope'
end

local function mark_open(transition_id, created_at_ms)
  redis.call('ZADD', OPEN, created_at_ms, transition_id)
end

local function mark_orphan(transition_id, field, now_ms, terminal_ttl)
  local reason = orphan_reason(field)
  redis.call('ZREM', DUE, transition_id)
  redis.call('ZREM', OPEN, transition_id)
  local audit_key = PREFIX .. transition_id
  if audit_type(audit_key) == 'hash' then
    redis.call('HSET', audit_key, 'state', 'orphaned', 'last_error_class', reason)
    redis.call('HDEL', audit_key, 'lease_id', 'lease_expires_ms', 'next_retry_at_ms')
    redis.call('EXPIRE', audit_key, terminal_ttl)
  end
  local dl = 'auth:audit:dead-letter:' .. transition_id
  redis.call('HSET', dl, 'reason', reason, 'field_class', field,
    'discovered_at_ms', tostring(now_ms))
  redis.call('EXPIRE', dl, terminal_ttl)
  return reason
end

local function schedule_due(audit_key, transition_id)
  local state = redis.call('HGET', audit_key, 'state')
  if is_terminal(state) then
    redis.call('ZREM', DUE, transition_id)
    redis.call('ZREM', OPEN, transition_id)
    return 0
  end
  local score
  if state == 'pending' then
    score = tonumber(redis.call('HGET', audit_key, 'next_retry_at_ms') or '')
  elseif state == 'writing' then
    score = tonumber(redis.call('HGET', audit_key, 'lease_expires_ms') or '')
  end
  if score == nil then
    score = tonumber(redis.call('HGET', audit_key, 'created_at_ms') or '')
  end
  if score == nil then
    return -1
  end
  redis.call('ZADD', DUE, score, transition_id)
  local created = tonumber(redis.call('HGET', audit_key, 'created_at_ms') or score)
  mark_open(transition_id, created)
  redis.call('PERSIST', audit_key)
  return 1
end

local function claim_existing(audit_key, lease_id, now_ms, lease_ms, transition_id,
  terminal_ttl)
  local field = field_class(audit_key, transition_id)
  if field ~= '' then
    local reason = mark_orphan(transition_id, field, now_ms, terminal_ttl)
    return '', 'orphaned', reason, field
  end
  local state = redis.call('HGET', audit_key, 'state')
  if is_terminal(state) then
    redis.call('ZREM', DUE, transition_id)
    redis.call('ZREM', OPEN, transition_id)
    return '', state, '', ''
  end
  if state == 'writing' then
    local expires = tonumber(redis.call('HGET', audit_key, 'lease_expires_ms') or '0')
    if expires > now_ms then
      return '', 'writing', '', ''
    end
  end
  if state == 'pending' then
    local retry_at = tonumber(redis.call('HGET', audit_key, 'next_retry_at_ms') or '0')
    if retry_at > now_ms then
      return '', 'pending', '', ''
    end
  end
  redis.call('HSET', audit_key, 'state', 'writing', 'lease_id', lease_id,
    'lease_expires_ms', tostring(now_ms + lease_ms))
  redis.call('PERSIST', audit_key)
  redis.call('ZADD', DUE, now_ms + lease_ms, transition_id)
  mark_open(transition_id, tonumber(redis.call('HGET', audit_key, 'created_at_ms')))
  return lease_id, 'writing', '', ''
end

local function create_and_claim(audit_key, lease_id, now_ms, lease_ms, transition_id,
  schema_version, action, provider_code, result_code, count, remaining, ip,
  object_kind, terminal_ttl)
  if redis.call('EXISTS', audit_key) == 1 then
    return claim_existing(
      audit_key, lease_id, now_ms, lease_ms, transition_id, terminal_ttl
    )
  end
  count = tonumber(count)
  remaining = tonumber(remaining)
  if schema_version ~= '1' or count == nil or count < 1 or remaining == nil
     or remaining < 1 or provider_code == '' or ip == '' then
    return '', 'invalid', 'incomplete_envelope', 'schema'
  end
  if action == 'auth_account_locked' and result_code ~= 'ACCOUNT_LOCKED' then
    return '', 'invalid', 'incomplete_envelope', 'result'
  end
  if action == 'auth_ip_banned' and result_code ~= 'RATE_LIMITED' then
    return '', 'invalid', 'incomplete_envelope', 'result'
  end
  if action ~= 'auth_account_locked' and action ~= 'auth_ip_banned' then
    return '', 'invalid', 'incomplete_envelope', 'action'
  end
  redis.call('HSET', audit_key,
    'transition_id', transition_id,
    'schema_version', schema_version,
    'action', action,
    'provider_code', provider_code,
    'result_code', result_code,
    'count', tostring(count),
    'remaining_ttl_seconds', tostring(remaining),
    'ip', ip,
    'object_kind', object_kind,
    'created_at_ms', tostring(now_ms),
    'state', 'writing',
    'attempts', '0',
    'lease_id', lease_id,
    'lease_expires_ms', tostring(now_ms + lease_ms))
  redis.call('PERSIST', audit_key)
  redis.call('ZADD', DUE, now_ms + lease_ms, transition_id)
  mark_open(transition_id, now_ms)
  return lease_id, 'writing', '', ''
end
"""

_ACK_LUA = (
    _ENVELOPE_LUA
    + """
    -- auth-audit-ack-v2
    local lease = redis.call('HGET', KEYS[1], 'lease_id')
    if lease and lease == ARGV[1] then
      redis.call('HSET', KEYS[1], 'state', 'audited')
      redis.call('HDEL', KEYS[1], 'lease_id', 'lease_expires_ms', 'next_retry_at_ms')
      local transition_id = string.sub(KEYS[1], #PREFIX + 1)
      redis.call('ZREM', DUE, transition_id)
      redis.call('ZREM', OPEN, transition_id)
      local ttl = tonumber(ARGV[2])
      if ttl and ttl > 0 then redis.call('EXPIRE', KEYS[1], ttl) end
      return 1
    end
    return 0
    """
)

_FAIL_LUA = (
    _ENVELOPE_LUA
    + """
    -- auth-audit-fail-v2
    local now = redis.call('TIME')
    local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
    local lease = redis.call('HGET', KEYS[1], 'lease_id')
    if lease and lease == ARGV[1] then
      local created = tonumber(redis.call('HGET', KEYS[1], 'created_at_ms') or '')
      if created == nil then
        return 0
      end
      local attempts = tonumber(redis.call('HGET', KEYS[1], 'attempts') or '0') + 1
      local delays = {1000, 2000, 5000, 10000, 30000}
      local delay = delays[math.min(attempts, #delays)]
      local transition_id = string.sub(KEYS[1], #PREFIX + 1)
      local terminal_ttl = tonumber(ARGV[2])
      if terminal_ttl < 1 then terminal_ttl = 1 end
      redis.call('HSET', KEYS[1], 'last_error_class', ARGV[5] or 'unavailable')
      if attempts >= tonumber(ARGV[3]) or (now_ms - created) >= tonumber(ARGV[4]) then
        redis.call('HSET', KEYS[1], 'state', 'dead', 'attempts', tostring(attempts))
        redis.call('HDEL', KEYS[1], 'lease_id', 'lease_expires_ms', 'next_retry_at_ms')
        redis.call('ZREM', DUE, transition_id)
        redis.call('ZREM', OPEN, transition_id)
        redis.call('EXPIRE', KEYS[1], terminal_ttl)
        return -1
      end
      redis.call('HSET', KEYS[1], 'state', 'pending', 'attempts', tostring(attempts),
        'next_retry_at_ms', now_ms + delay)
      redis.call('HDEL', KEYS[1], 'lease_id', 'lease_expires_ms')
      redis.call('ZADD', DUE, now_ms + delay, transition_id)
      redis.call('PERSIST', KEYS[1])
      return attempts
    end
    return 0
    """
)

_SCAN_DUE_LUA = """
    -- auth-audit-due-scan-v1
    local now = redis.call('TIME')
    local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
    return redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now_ms, 'LIMIT', 0, tonumber(ARGV[1]))
    """

_RECONCILE_CLAIM_LUA = (
    _ENVELOPE_LUA
    + """
    -- auth-audit-reconcile-claim-v2
    local now = redis.call('TIME')
    local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
    local transition_id = ARGV[1]
    local audit_key = PREFIX .. transition_id
    local terminal_ttl = tonumber(ARGV[4])
    local previous = ''
    if audit_type(audit_key) == 'hash' then
      previous = redis.call('HGET', audit_key, 'state') or ''
    end
    local field = field_class(audit_key, transition_id)
    if field ~= '' then
      local reason = mark_orphan(transition_id, field, now_ms, terminal_ttl)
      return {
        '', 'orphaned', '', '', '', '', '', '', previous, 'orphaned', reason, field, ''
      }
    end
    local lease, state, reason, field2 = claim_existing(
      audit_key, ARGV[2], now_ms, tonumber(ARGV[3]), transition_id, terminal_ttl
    )
    local outcome = 'skipped'
    if lease ~= '' then outcome = 'claimed' end
    if state == 'orphaned' then outcome = 'orphaned' end
    if is_terminal(state) then outcome = 'terminal' end
    return {
      lease, state,
      redis.call('HGET', audit_key, 'action') or '',
      redis.call('HGET', audit_key, 'provider_code') or '',
      redis.call('HGET', audit_key, 'result_code') or '',
      redis.call('HGET', audit_key, 'count') or '',
      redis.call('HGET', audit_key, 'remaining_ttl_seconds') or '',
      redis.call('HGET', audit_key, 'ip') or '',
      previous, outcome, reason or '', field2 or '',
      redis.call('HGET', audit_key, 'created_at_ms') or ''
    }
    """
)

_INTEGRITY_LUA = (
    _ENVELOPE_LUA
    + """
    -- auth-audit-integrity-v1
    local now = redis.call('TIME')
    local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
    local transition_id = ARGV[1]
    local audit_key = PREFIX .. transition_id
    local terminal_ttl = tonumber(ARGV[2])
    local in_due = redis.call('ZSCORE', DUE, transition_id)
    local field = field_class(audit_key, transition_id)
    if field ~= '' then
      if in_due or (field == 'schema' and audit_type(audit_key) ~= 'hash') then
        local reason = mark_orphan(transition_id, field, now_ms, terminal_ttl)
        return {'due_to_hash', 'orphaned', field, reason}
      end
      return {'hash_to_due', 'skipped', field, orphan_reason(field)}
    end
    local state = redis.call('HGET', audit_key, 'state')
    if is_terminal(state) then
      redis.call('ZREM', DUE, transition_id)
      redis.call('ZREM', OPEN, transition_id)
      return {'hash_to_due', 'skipped', '', ''}
    end
    local repaired = 0
    if not in_due then
      repaired = schedule_due(audit_key, transition_id)
    else
      schedule_due(audit_key, transition_id)
    end
    if repaired == 1 then
      return {'hash_to_due', 'repaired', '', ''}
    end
    return {'hash_to_due', 'skipped', '', ''}
    """
)

_INTEGRITY_SCAN_LUA = """
    -- auth-audit-integrity-scan-v1
    return redis.call(
      'SCAN', ARGV[1], 'MATCH', 'auth:audit:transition:*', 'COUNT', tonumber(ARGV[2])
    )
    """

_INTEGRITY_STATS_PAGE_LUA = (
    _ENVELOPE_LUA
    + """
    -- auth-audit-integrity-stats-page-v1
    local index = ARGV[1]
    local offset = tonumber(ARGV[2]) or 0
    local limit = tonumber(ARGV[3]) or 32
    if offset < 0 then offset = 0 end
    if limit < 1 then limit = 1 end
    if limit > 64 then limit = 64 end
    local key = OPEN
    if index == 'due' then key = DUE end
    local stop = offset + limit - 1
    local members = redis.call('ZRANGE', key, offset, stop)
    local matches = 0
    if index == 'due' then
      for i = 1, #members do
        if redis.call('EXISTS', PREFIX .. members[i]) == 0 then
          matches = matches + 1
        end
      end
    else
      for i = 1, #members do
        local tid = members[i]
        local state = redis.call('HGET', PREFIX .. tid, 'state')
        if (state == 'pending' or state == 'writing')
           and not redis.call('ZSCORE', DUE, tid) then
          matches = matches + 1
        end
      end
    end
    return {#members, matches}
    """
)

_OPEN_SCAN_LUA = """
    -- auth-audit-open-scan-v1
    return redis.call('ZRANGE', 'auth:audit:open', 0, tonumber(ARGV[1]) - 1)
    """

_DUE_STATS_LUA = """
    -- auth-audit-due-stats-v1
    local now = redis.call('TIME')
    local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
    local count = tonumber(redis.call('ZCARD', KEYS[1])) or 0
    local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    if count == 0 or oldest == nil or #oldest < 2 then
      return {count, 0}
    end
    local age_ms = now_ms - tonumber(oldest[2])
    if age_ms < 0 then age_ms = 0 end
    return {count, math.floor(age_ms / 1000)}
    """

_ADMIT_LUA = (
    _ENVELOPE_LUA
    + """
    -- auth-admit-v3
    local now = redis.call('TIME')
    local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
    local ban = redis.call('GET', KEYS[1])
    if ban then
      if ban == '1' then
        redis.call('SET', KEYS[1], ARGV[1], 'XX', 'KEEPTTL')
        ban = ARGV[1]
      end
      local ttl = tonumber(redis.call('TTL', KEYS[1])) or 0
      local lease, state = claim_existing(
        PREFIX .. ban, ARGV[7], now_ms, tonumber(ARGV[8]), ban, tonumber(ARGV[9])
      )
      return {
        2, '', 0, ban, tonumber(redis.call('GET', KEYS[2]) or '0'),
        0, ttl, '', lease, '', state
      }
    end

    if ARGV[13] == 'source-policy' then
      return {0, '', 0, '', 0, 0, 0, '', '', '', ''}
    end

    local long_count = tonumber(redis.call('GET', KEYS[4]) or '0')
    if long_count >= tonumber(ARGV[5]) then
      return {3, '', 0, '', long_count, 0, redis.call('TTL', KEYS[4]), '', '', '', ''}
    end

    local state = redis.call('HMGET', KEYS[3], 'tokens', 'updated_ms')
    local tokens = tonumber(state[1]) or tonumber(ARGV[2])
    local updated_ms = tonumber(state[2]) or now_ms
    if now_ms > updated_ms then
      tokens = math.min(
        tonumber(ARGV[2]),
        tokens + ((now_ms - updated_ms) / tonumber(ARGV[3]))
      )
    end
    if tokens < 1 then
      redis.call('HSET', KEYS[3], 'tokens', tokens, 'updated_ms', now_ms)
      redis.call('PEXPIRE', KEYS[3], ARGV[4])
      return {3, '', 0, '', long_count, 0, redis.call('PTTL', KEYS[3]), '', '', '', ''}
    end
    tokens = tokens - 1
    redis.call('HSET', KEYS[3], 'tokens', tokens, 'updated_ms', now_ms)
    redis.call('PEXPIRE', KEYS[3], ARGV[4])
    long_count = redis.call('INCR', KEYS[4])
    if long_count == 1 then redis.call('EXPIRE', KEYS[4], ARGV[6]) end
    return {0, '', 0, '', long_count, 0, redis.call('TTL', KEYS[4]), '', '', '', ''}
    """
)

_INVALID_LUA = (
    _ENVELOPE_LUA
    + """
    -- auth-invalid-v2
    local now = redis.call('TIME')
    local now_ms = tonumber(now[1]) * 1000 + math.floor(tonumber(now[2]) / 1000)
    local schema = ARGV[13]
    local provider = ARGV[14]
    local ip = ARGV[15]
    local terminal_ttl = tonumber(ARGV[12])
    local existing_ban = redis.call('GET', KEYS[4])
    if existing_ban then
      if existing_ban == '1' then
        redis.call('SET', KEYS[4], ARGV[8], 'XX', 'KEEPTTL')
        existing_ban = ARGV[8]
      end
      local ttl = tonumber(redis.call('TTL', KEYS[4])) or 0
      local lease, state = claim_existing(
        PREFIX .. existing_ban, ARGV[9], now_ms, tonumber(ARGV[10]),
        existing_ban, terminal_ttl
      )
      return {2, '', 0, existing_ban, 0, 0, ttl, '', lease, '', state}
    end

    local user_count = redis.call('INCR', KEYS[1])
    if user_count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
    local ip_count = redis.call('INCR', KEYS[2])
    if ip_count == 1 then redis.call('EXPIRE', KEYS[2], ARGV[2]) end

    local lock = redis.call('GET', KEYS[3])
    local created_lock = false
    if lock == '1' then
      redis.call('SET', KEYS[3], ARGV[7], 'XX', 'KEEPTTL')
      lock = ARGV[7]
      created_lock = true
    end
    if user_count >= tonumber(ARGV[3]) and not lock then
      if redis.call('SET', KEYS[3], ARGV[7], 'NX', 'EX', ARGV[4]) then
        created_lock = true
      end
      lock = redis.call('GET', KEYS[3])
    end
    local ban = redis.call('GET', KEYS[4])
    local created_ban = false
    if ip_count >= tonumber(ARGV[5]) and not ban then
      if redis.call('SET', KEYS[4], ARGV[8], 'NX', 'EX', ARGV[6]) then
        created_ban = true
      end
      ban = redis.call('GET', KEYS[4])
    end
    local lock_lease, lock_state, ban_lease, ban_state = '', '', '', ''
    if lock and lock ~= '' then
      local lock_ttl = tonumber(redis.call('TTL', KEYS[3])) or 0
      if created_lock then
        lock_lease, lock_state = create_and_claim(
          PREFIX .. lock, ARGV[9], now_ms, tonumber(ARGV[10]), lock, schema,
          'auth_account_locked', provider, 'ACCOUNT_LOCKED', user_count,
          lock_ttl, ip, 'account', terminal_ttl
        )
      else
        lock_lease, lock_state = claim_existing(
          PREFIX .. lock, ARGV[9], now_ms, tonumber(ARGV[10]), lock, terminal_ttl
        )
      end
    end
    if ban and ban ~= '' then
      local ban_ttl = tonumber(redis.call('TTL', KEYS[4])) or 0
      if created_ban then
        ban_lease, ban_state = create_and_claim(
          PREFIX .. ban, ARGV[11], now_ms, tonumber(ARGV[10]), ban, schema,
          'auth_ip_banned', provider, 'RATE_LIMITED', ip_count, ban_ttl, ip,
          'ip', terminal_ttl
        )
      else
        ban_lease, ban_state = claim_existing(
          PREFIX .. ban, ARGV[11], now_ms, tonumber(ARGV[10]), ban, terminal_ttl
        )
      end
    end
    if ban then
      return {
        2, lock or '', user_count, ban, ip_count,
        lock and redis.call('TTL', KEYS[3]) or 0,
        redis.call('TTL', KEYS[4]),
        lock_lease, ban_lease, lock_state, ban_state
      }
    end
    if lock then
      return {
        1, lock, user_count, '', ip_count,
        redis.call('TTL', KEYS[3]), 0,
        lock_lease, '', lock_state, ''
      }
    end
    return {0, '', user_count, '', ip_count, 0, 0, '', '', '', ''}
    """
)
