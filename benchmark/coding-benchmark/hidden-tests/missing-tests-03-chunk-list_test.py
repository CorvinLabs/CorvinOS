from solution import chunk_list

def test_exact_multiple():
    assert chunk_list([1, 2, 3, 4], 2) == [[1, 2], [3, 4]]

def test_remainder_in_last_chunk():
    assert chunk_list([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]

def test_empty_list():
    assert chunk_list([], 3) == []
