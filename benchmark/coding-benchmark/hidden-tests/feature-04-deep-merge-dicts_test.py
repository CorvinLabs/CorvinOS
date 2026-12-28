from solution import deep_merge

def test_simple_override():
    assert deep_merge({'a': 1}, {'a': 2}) == {'a': 2}

def test_nested_merge():
    a = {'x': {'p': 1, 'q': 2}}
    b = {'x': {'q': 3, 'r': 4}}
    assert deep_merge(a, b) == {'x': {'p': 1, 'q': 3, 'r': 4}}

def test_does_not_mutate_inputs():
    a = {'x': {'p': 1}}
    b = {'x': {'q': 2}}
    deep_merge(a, b)
    assert a == {'x': {'p': 1}}
    assert b == {'x': {'q': 2}}
