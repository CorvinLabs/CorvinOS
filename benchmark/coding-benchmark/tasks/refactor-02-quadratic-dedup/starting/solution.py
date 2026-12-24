def dedupe_preserve_order(items):
    out = []
    for item in items:
        if item not in out:
            out.append(item)
    return out
