-- Ends a request: gives back what it held (ADR 0010).
--
-- KEYS     one for each slot
-- ARGV[1]  what is settled, as JSON
--
-- Safe to run again. What a request held is found by its id and removed in the same step.

local settled = cjson.decode(ARGV[1])

for i = 1, settled.slots do
  redis.call('ZREM', KEYS[i], settled.id)
end

return 1
