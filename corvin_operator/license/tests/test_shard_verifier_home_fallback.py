"""The license validator's home fallback never resolves the bare name ``paths``.

``paths`` is three different files under one name in this repository (the forge
resolver, the cowork helper, ...). When the validator cannot be imported the
fallback used to run ``from paths import corvin_home`` and take whichever module
sat first on ``sys.path``. This test puts a wrong ``paths`` module in front of
the real one and requires the forge resolver's answer.
"""
import sys
import types
from pathlib import Path

import pytest

from corvin_operator.license import shard_verifier


def test_the_fallback_home_comes_from_the_forge_resolver_not_a_bare_paths_module(monkeypatch):
    from corvin_operator.forge.forge.paths import corvin_home as forge_home

    wrong = types.ModuleType("paths")                      # a same-named module first on the path
    wrong.corvin_home = lambda: Path("/definitely/not/the/forge/home")
    monkeypatch.setitem(sys.modules, "paths", wrong)
    monkeypatch.setattr(shard_verifier, "_import_validator", lambda: None)   # force the fallback branch

    assert shard_verifier._resolve_corvin_home() == Path(forge_home())


def test_the_fallback_still_answers_when_the_forge_resolver_cannot_be_imported(monkeypatch, tmp_path):
    monkeypatch.setattr(shard_verifier, "_import_validator", lambda: None)
    monkeypatch.setitem(sys.modules, "corvin_operator.forge.forge.paths", None)   # ImportError on the checkout layout
    monkeypatch.setitem(sys.modules, "forge.paths", None)                         # and on the wheel layout
    monkeypatch.setenv("CORVIN_HOME", str(tmp_path))
    assert shard_verifier._resolve_corvin_home() == tmp_path
