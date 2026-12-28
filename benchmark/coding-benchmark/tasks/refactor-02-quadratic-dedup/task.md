# refactor-02-quadratic-dedup (refactor)

`dedupe_preserve_order(items)` removes duplicates while keeping first-occurrence order. It is currently O(n^2) (a nested `in` check against a growing list). Rewrite it to run in O(n) using a set for membership, keeping the exact same output order.
