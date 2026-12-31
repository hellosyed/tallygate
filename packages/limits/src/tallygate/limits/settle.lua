-- Ends a request: gives back what it held, and counts what it used (ADR 0010).
--
-- KEYS     one for each slot, three for each budget, then one for each bucket that is corrected
--          and a last one that remembers that they were
-- ARGV[1]  what is settled, as JSON
--
-- Safe to run again. What a request held is found by its id and removed in the same step, so a
-- second run finds nothing.

local settled = cjson.decode(ARGV[1])
local now = clock(settled.now)

for i = 1, settled.slots do
  redis.call('ZREM', KEYS[i], settled.id)
end

for i = 1, settled.budgets do
  local first = settled.slots + 3 * i - 2
  local totals, amounts, leases = KEYS[first], KEYS[first + 1], KEYS[first + 2]
  local held = redis.call('HGET', amounts, settled.id)
  if held then
    if held ~= LATE then
      redis.call('HINCRBY', totals, 'reserved', -tonumber(held))
    end
    redis.call('HINCRBY', totals, 'spent', settled.spent)
    redis.call('HDEL', amounts, settled.id)
    redis.call('ZREM', leases, settled.id)
  end
end

-- Buckets keep no record of single requests, so this needs a mark. It lasts longer than anyone
-- tries to settle, and than what a request took stays in a bucket.
local corrections = settled.slots + 3 * settled.budgets
if #settled.buckets > 0 and redis.call('SET', KEYS[#KEYS], 1, 'NX', 'PX', 5 * MINUTE) then
  for i, bucket in ipairs(settled.buckets) do
    local key = KEYS[corrections + i]
    local level, taken, born = read_bucket(key, bucket.limit, now)
    local more = bucket.used - bucket.reserved
    if more > 0 then
      write_bucket(key, bucket.limit, now, level + more * MINUTE, taken + more, born)
    elseif more < 0 then
      -- A bucket leaks in the order it was filled. What others took later is still in it, so
      -- only the rest can be this request's.
      local later = born > settled.at and taken or taken - bucket.taken
      local own = math.max(0, level - later * MINUTE)
      level = level - math.min(-more * MINUTE, own)
      write_bucket(key, bucket.limit, now, level, taken, born)
    end
  end
end

return 1
