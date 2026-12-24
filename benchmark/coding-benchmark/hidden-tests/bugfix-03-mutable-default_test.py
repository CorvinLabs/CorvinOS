from solution import add_tag

def test_independent_calls():
    a = add_tag('x')
    b = add_tag('y')
    assert a == ['x']
    assert b == ['y']

def test_existing_list_not_mutated():
    base = ['a']
    result = add_tag('b', base)
    assert result == ['a', 'b']
    assert base == ['a']
