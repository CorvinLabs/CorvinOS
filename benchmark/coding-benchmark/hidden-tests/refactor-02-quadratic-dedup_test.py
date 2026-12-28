from solution import dedupe_preserve_order

def test_preserves_first_occurrence_order():
    assert dedupe_preserve_order([3, 1, 3, 2, 1, 4]) == [3, 1, 2, 4]

def test_empty():
    assert dedupe_preserve_order([]) == []

def test_runs_on_large_input_quickly():
    import time
    data = list(range(60000)) + list(range(60000))
    t0 = time.time()
    result = dedupe_preserve_order(data)
    assert time.time() - t0 < 1.5, 'too slow -- looks O(n^2)'
    assert result == list(range(60000))
