-- Takes from every limit that a request falls under, or from none of them (ADR 0010).
--
-- KEYS     one for each bucket, in the order of `buckets`
-- ARGV[1]  what is asked for, as JSON; `now` is only there in tests
--
-- A bucket is GCRA in its other form, a meter that leaks. It holds a minute's worth and starts
-- empty. Its level is counted in 1/60,000 of a request or token, so that a limit per minute
-- leaks a whole number every millisecond, and nothing is ever rounded.
--
-- Answers: admitted (1 or 0), the number of the limit that refused, how long to wait and the
-- time, both in milliseconds, then for each bucket what is left and when it is empty again.

local MINUTE = 60000

local ask = cjson.decode(ARGV[1])
local now = ask.now
if not now then
  local time = redis.call('TIME')
  now = time[1] * 1000 + math.floor(time[2] / 1000)
end

local refused_by, wait = 0, 0

local levels = {}
for i, bucket in ipairs(ask.buckets) do
  local stored = redis.call('HMGET', KEYS[i], 'level', 'at')
  local level = tonumber(stored[1] or 0)
  local elapsed = math.max(0, now - tonumber(stored[2] or now))
  level = math.max(0, level - elapsed * bucket.limit)
  levels[i] = level
  -- One that asks for more than a minute's worth is let in once the bucket is empty. Otherwise
  -- it never would be, however long it waited.
  local need = math.min(math.max(bucket.cost, 1), bucket.limit) * MINUTE
  local over = level + need - bucket.limit * MINUTE
  if over > 0 and math.ceil(over / bucket.limit) > wait then
    refused_by, wait = i, math.ceil(over / bucket.limit)
  end
end

local admitted = refused_by == 0
local answer = { admitted and 1 or 0, refused_by, wait, now }

for i, bucket in ipairs(ask.buckets) do
  local level = levels[i]
  if admitted and bucket.cost > 0 then
    level = level + bucket.cost * MINUTE
    redis.call('HSET', KEYS[i], 'level', level, 'at', now)
    redis.call('PEXPIRE', KEYS[i], math.ceil(level / bucket.limit) + 1000)
  end
  answer[#answer + 1] = math.max(0, math.floor((bucket.limit * MINUTE - level) / MINUTE))
  answer[#answer + 1] = math.ceil(level / bucket.limit)
end

return answer
