def _is_valid_email(email):
    return '@' in email and '.' in email.split('@')[-1]

def validate_user(email, name):
    if not _is_valid_email(email):
        return False
    return bool(name)

def validate_admin(email, name, role):
    if not _is_valid_email(email):
        return False
    return bool(name) and role == 'admin'
