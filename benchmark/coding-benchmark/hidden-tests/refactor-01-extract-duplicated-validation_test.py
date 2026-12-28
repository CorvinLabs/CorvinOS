from solution import validate_user, validate_admin, _is_valid_email

def test_shared_helper_exists_and_used():
    assert _is_valid_email('a@b.com') is True
    assert _is_valid_email('bad') is False

def test_validate_user_behavior_unchanged():
    assert validate_user('a@b.com', 'Ann') is True
    assert validate_user('bad', 'Ann') is False
    assert validate_user('a@b.com', '') is False

def test_validate_admin_behavior_unchanged():
    assert validate_admin('a@b.com', 'Ann', 'admin') is True
    assert validate_admin('a@b.com', 'Ann', 'user') is False
    assert validate_admin('bad', 'Ann', 'admin') is False
