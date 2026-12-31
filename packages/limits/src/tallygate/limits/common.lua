-- What the scripts share. It is put in front of each of them.

local MINUTE = 60000
local SECOND = 1000
local DAY = 86400000

-- In place of its amount, for a request whose lease has ended.
local LATE = 'late'

-- The time in milliseconds, the same for every gateway. Tests give their own.
local function clock(given)
  if given then
    return given
  end
  local time = redis.call('TIME')
  return time[1] * 1000 + math.floor(time[2] / 1000)
end

-- The level of a bucket now, and everything that was ever taken from it.
local function read_bucket(key, limit, now)
  local stored = redis.call('HMGET', key, 'level', 'at', 'taken', 'born')
  local elapsed = math.max(0, now - tonumber(stored[2] or now))
  local level = math.max(0, tonumber(stored[1] or 0) - elapsed * limit)
  return level, tonumber(stored[3] or 0), tonumber(stored[4] or now)
end

local function write_bucket(key, limit, now, level, taken, born)
  redis.call('HSET', key, 'level', level, 'at', now, 'taken', taken, 'born', born)
  redis.call('PEXPIRE', key, math.ceil(level / limit) + SECOND)
end

-- Frees what is held by requests whose leases have ended. Nobody has to notice that a gateway
-- died. Such a request stays marked for a day: if it ends after all, its cost still counts.
local function sweep(totals, amounts, leases, now)
  local ended = redis.call('ZRANGEBYSCORE', leases, '-inf', now, 'LIMIT', 0, 1000)
  for _, id in ipairs(ended) do
    local amount = redis.call('HGET', amounts, id)
    if amount and amount ~= LATE then
      redis.call('HINCRBY', totals, 'reserved', -tonumber(amount))
      redis.call('HSET', amounts, id, LATE)
      redis.call('ZADD', leases, now + DAY, id)
    else
      redis.call('HDEL', amounts, id)
      redis.call('ZREM', leases, id)
    end
  end
end
