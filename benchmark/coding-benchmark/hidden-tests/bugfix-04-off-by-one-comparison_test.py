from solution import is_over_limit

def test_exactly_at_limit():
    assert is_over_limit(5, 5) is True

def test_below_limit():
    assert is_over_limit(4, 5) is False

def test_above_limit():
    assert is_over_limit(6, 5) is True
