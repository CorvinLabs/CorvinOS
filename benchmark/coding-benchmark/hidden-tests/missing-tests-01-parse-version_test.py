from solution import parse_version

def test_full_version():
    assert parse_version('1.2.3') == (1, 2, 3)

def test_missing_patch_defaults_to_zero():
    assert parse_version('1.2') == (1, 2, 0)
