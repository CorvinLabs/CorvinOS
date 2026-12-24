from datetime import timezone

def _as_utc(dt):
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

def is_expired(expires_at, now):
    return _as_utc(now) > _as_utc(expires_at)
