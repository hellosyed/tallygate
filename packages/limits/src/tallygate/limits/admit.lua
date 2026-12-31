-- Takes from every limit that a request falls under, or from none of them (ADR 0010).
--
-- KEYS     one for each bucket, one for each slot, then three for each budget: its totals, the
--          amounts reserved and their leases. All in the order they are asked for
-- ARGV[1]  what is asked for, as JSON; `now` is only there in tests
--
-- A bucket is GCRA in its other form, a meter that leaks. It holds a minute's worth and starts
-- empty. Its level is counted in 1/60,000 of a request or token, so that a limit per minute
-- leaks a whole number every millisecond, and nothing is ever rounded.
--
-- A slot is a sorted set of the requests in progress, by the time their leases end. Leases that
-- have ended are swept first, so what a dead gateway held comes back without anyone noticing.
--
-- A budget has room if what was spent, what is reserved and what is asked for are within its
-- limit. Everything is in micro-dollars, which are whole numbers.
--
-- Answers: admitted (1 or 0), the number of the limit that refused, how long to wait and the
-- time, both in milliseconds, then for each bucket what is left and when it is empty again, and
-- for each budget what is spent and reserved.

local MINUTE = 60000
local SECOND = 1000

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

local slots = #ask.buckets
for i, slot in ipairs(ask.slots) do
  local key = KEYS[slots + i]
  redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
  -- When a request will end is not known, so this is only a time to try again.
  if redis.call('ZCARD', key) >= slot.limit and wait < SECOND then
    refused_by, wait = slots + i, SECOND
  end
end

local budgets = slots + #ask.slots
local totals = {}
for i, budget in ipairs(ask.budgets) do
  local key = KEYS[budgets + 3 * i - 2]
  -- Only for a budget without counters, which is new or was lost.
  redis.call('HSETNX', key, 'spent', budget.settled)
  redis.call('PEXPIREAT', key, budget.forget_at)
  local stored = redis.call('HMGET', key, 'spent', 'reserved')
  local spent, reserved = tonumber(stored[1]), tonumber(stored[2] or 0)
  totals[i] = { spent, reserved }
  -- This comes before a limit that passes by itself: waiting would not help.
  if budget.blocks and spent + reserved + budget.amount > budget.limit then
    refused_by, wait = budgets + i, 0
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

if admitted then
  for i = 1, #ask.slots do
    redis.call('ZADD', KEYS[slots + i], now + ask.lease, ask.id)
    redis.call('PEXPIRE', KEYS[slots + i], ask.lease + SECOND)
  end
end

for i, budget in ipairs(ask.budgets) do
  local spent, reserved = totals[i][1], totals[i][2]
  if admitted then
    local first = budgets + 3 * i - 2
    reserved = reserved + budget.amount
    redis.call('HSET', KEYS[first], 'reserved', reserved)
    redis.call('HSET', KEYS[first + 1], ask.id, budget.amount)
    redis.call('ZADD', KEYS[first + 2], now + ask.lease, ask.id)
    redis.call('PEXPIREAT', KEYS[first + 1], budget.forget_at)
    redis.call('PEXPIREAT', KEYS[first + 2], budget.forget_at)
  end
  answer[#answer + 1] = spent
  answer[#answer + 1] = reserved
end

return answer
