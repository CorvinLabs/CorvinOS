import functools

def retry(times, exceptions=(Exception,)):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            last = None
            for attempt in range(times + 1):
                try:
                    return fn(*a, **kw)
                except exceptions as exc:
                    last = exc
            raise last
        return wrapper
    return deco
