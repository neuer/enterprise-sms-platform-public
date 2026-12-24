-- D132 v1. One caller-supplied unique attempt id, one server-chosen bucket.
local t = redis.call('TIME')
local m = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', m - 60000)
if redis.call('ZCARD', KEYS[1]) >= 18 then return 0 end
local n = redis.call('ZADD', KEYS[1], 'NX', m, ARGV[1])
redis.call('PEXPIRE', KEYS[1], 120000)
return n
