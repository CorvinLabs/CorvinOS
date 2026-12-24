from datetime import datetime, timezone, timedelta
from solution import is_expired

def test_both_naive_expired():
    assert is_expired(datetime(2020, 1, 1), datetime(2020, 1, 2)) is True

def test_aware_vs_naive_mixed():
    expires = datetime(2020, 1, 1, tzinfo=timezone.utc)
    now = datetime(2020, 1, 2)  # naive, should be treated as UTC
    assert is_expired(expires, now) is True

def test_not_yet_expired():
    expires = datetime(2030, 1, 1, tzinfo=timezone.utc)
    now = datetime(2020, 1, 1, tzinfo=timezone.utc)
    assert is_expired(expires, now) is False
