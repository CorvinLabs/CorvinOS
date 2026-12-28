def add_tag(tag, tags=None):
    tags = list(tags) if tags is not None else []
    tags.append(tag)
    return tags
