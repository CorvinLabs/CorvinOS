def format_cents(cents):
    sign = '-' if cents < 0 else ''
    cents = abs(cents)
    return f"{sign}${cents // 100}.{cents % 100:02d}"
