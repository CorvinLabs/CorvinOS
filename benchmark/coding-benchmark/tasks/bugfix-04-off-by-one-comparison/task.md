# bugfix-04-off-by-one-comparison (bugfix)

`is_over_limit(count, limit)` should return True once `count` reaches `limit` (count >= limit). It currently only trips strictly above the limit.
