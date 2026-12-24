# bugfix-02-currency-rounding (bugfix)

`format_cents(cents)` should format integer cents as a dollar string with 2 decimals, rounding half-up. It currently truncates instead of rounding and mishandles negative values.
