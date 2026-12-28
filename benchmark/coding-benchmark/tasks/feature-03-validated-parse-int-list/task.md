# feature-03-validated-parse-int-list (feature)

`parse_int_list(s)` parses a comma-separated string of integers into a list. Add validation: raise `ValueError` with a clear message if any token is not a valid integer (currently it crashes with an unhelpful built-in ValueError with no context, and does not strip whitespace around tokens).
