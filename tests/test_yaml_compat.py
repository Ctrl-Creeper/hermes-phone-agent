import sys

import pytest

from plugins.phone_use.policy import safe_load_yaml


def test_safe_load_yaml_falls_back_to_ruamel_without_pyyaml(monkeypatch):
    # Hermes >= 1.0 ships ruamel.yaml only; the plugins must still read config/policy.
    pytest.importorskip("ruamel.yaml")
    monkeypatch.setitem(sys.modules, "yaml", None)
    assert safe_load_yaml("a: {b: [1, x]}\n") == {"a": {"b": [1, "x"]}}
