# bugfix-03-mutable-default (bugfix)

`add_tag(tag, tags=[])` is supposed to return a NEW list with `tag` appended, independent across calls. Calls currently leak state between invocations (classic mutable-default bug).
