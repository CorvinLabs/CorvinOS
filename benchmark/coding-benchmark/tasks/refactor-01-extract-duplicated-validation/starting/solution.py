def validate_user(email, name):
    if '@' not in email or '.' not in email.split('@')[-1]:
        return False
    return bool(name)

def validate_admin(email, name, role):
    if '@' not in email or '.' not in email.split('@')[-1]:
        return False
    return bool(name) and role == 'admin'
