# refactor-01-extract-duplicated-validation (refactor)

`validate_user` and `validate_admin` duplicate the same email-format check inline. Extract it into a shared helper `_is_valid_email(email)` used by both, without changing either function's observable behavior.
