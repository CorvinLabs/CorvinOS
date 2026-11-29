"""Skill test package.

Present so pytest resolves this tree as ``tests.skills.*``. Without it the
rootdir walk stopped at ``tests/skills`` and a nested test sub-package
(which HAS an ``__init__.py``) was imported as a top-level name —
colliding with a real package of the same name and failing with
``ModuleNotFoundError: No module named 'video_producer.conftest'``.
"""
