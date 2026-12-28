# refactor-03-split-god-function (refactor)

`process_order(order)` does input validation, total calculation and formatting all inline in one function. Split it into `_validate_order(order)`, `_compute_total(order)` and `_format_receipt(order, total)`, with `process_order` calling all three in sequence. Observable behavior (the returned receipt string, and the ValueError message for an invalid order) must not change.
