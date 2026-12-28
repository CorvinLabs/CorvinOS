from solution import paginate

def test_page_1():
    assert paginate([1,2,3,4,5,6], 1, 2) == [1, 2]

def test_page_2():
    assert paginate([1,2,3,4,5,6], 2, 2) == [3, 4]

def test_page_3():
    assert paginate([1,2,3,4,5,6], 3, 2) == [5, 6]
