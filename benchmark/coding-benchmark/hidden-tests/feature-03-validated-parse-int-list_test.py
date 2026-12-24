import pytest
from solution import parse_int_list

def test_basic():
    assert parse_int_list('1,2,3') == [1, 2, 3]

def test_strips_whitespace():
    assert parse_int_list(' 1 , 2 ,3') == [1, 2, 3]

def test_raises_with_message():
    with pytest.raises(ValueError, match="not an integer: 'x'"):
        parse_int_list('1,x,3')
