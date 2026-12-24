from solution import format_cents

def test_basic():
    assert format_cents(1050) == "$10.50"

def test_single_digit_cents():
    assert format_cents(1005) == "$10.05"

def test_negative():
    assert format_cents(-150) == "-$1.50"
