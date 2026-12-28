from solution import Table

def test_header_and_rows():
    t = Table(['a', 'b'], [{'a': 1, 'b': 2}, {'a': 3, 'b': 4}])
    assert t.to_csv() == "a,b\n1,2\n3,4"

def test_missing_key_is_blank():
    t = Table(['a', 'b'], [{'a': 1}])
    assert t.to_csv() == "a,b\n1,"
