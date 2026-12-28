from solution import retry

def test_succeeds_after_failures():
    calls = {'n': 0}
    @retry(2)
    def flaky():
        calls['n'] += 1
        if calls['n'] < 3:
            raise ValueError('nope')
        return 'ok'
    assert flaky() == 'ok'
    assert calls['n'] == 3

def test_reraises_after_budget():
    @retry(1)
    def always_fails():
        raise ValueError('nope')
    try:
        always_fails()
        assert False, 'expected ValueError'
    except ValueError:
        pass
