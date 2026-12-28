from solution import is_palindrome

def test_simple():
    assert is_palindrome('racecar') is True

def test_mixed_case_and_punctuation():
    assert is_palindrome('A man, a plan, a canal: Panama') is True

def test_not_a_palindrome():
    assert is_palindrome('hello') is False
