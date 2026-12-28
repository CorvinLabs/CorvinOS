# bugfix-05-naive-datetime (bugfix)

`is_expired(expires_at, now)` compares two datetimes. It must work whether the inputs are naive or UTC-aware, treating naive datetimes as UTC. It currently raises TypeError when one side is aware and the other naive.
