def format_cents(cents):
    dollars = cents / 100
    return f"${int(dollars * 100) / 100:.1f}"
