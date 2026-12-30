"""Child Safety - parent-controlled access policy for protected profiles (children, beginners).

state.py   persistent policy (parent password, schedule, lock, grants, requests); pure python, no web stack
audit.py   childsafety.* audit records on the tenant chain, metadata only
service.py parent-facing operations (auth, config, grants) used by the console routes
"""
