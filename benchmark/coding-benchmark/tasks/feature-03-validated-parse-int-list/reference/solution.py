def parse_int_list(s):
    result = []
    for tok in s.split(','):
        tok = tok.strip()
        try:
            result.append(int(tok))
        except ValueError:
            raise ValueError(f"not an integer: {tok!r}") from None
    return result
