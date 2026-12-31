-- Reserves more for a request that goes on, from every budget or from none (ADR 0010).
--
-- KEYS     three for each budget: its totals, the amounts reserved and their leases
-- ARGV[1]  the request and what it needs more, as JSON
--
-- Answers 1, or 0 if a budget has no room or the request's lease has ended.

local ask = cjson.decode(ARGV[1])
local now = clock(ask.now)

for i, budget in ipairs(ask.budgets) do
  local totals, amounts, leases = KEYS[3 * i - 2], KEYS[3 * i - 1], KEYS[3 * i]
  sweep(totals, amounts, leases, now)
  local held = redis.call('HGET', amounts, ask.id)
  if not held or held == LATE then
    return 0
  end
  local stored = redis.call('HMGET', totals, 'spent', 'reserved')
  if budget.blocks and stored[1] + stored[2] + budget.amount > budget.limit then
    return 0
  end
end

for i, budget in ipairs(ask.budgets) do
  redis.call('HINCRBY', KEYS[3 * i - 2], 'reserved', budget.amount)
  redis.call('HINCRBY', KEYS[3 * i - 1], ask.id, budget.amount)
end

return 1
