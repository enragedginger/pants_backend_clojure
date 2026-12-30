"""The Clojure scripts that the plugin runs, each in a file of its own beside this one.

A script is the same text in every run. What differs from run to run it is given as arguments, or as
a file of data that `settings_edn` writes. So no namespace or file name, however odd, is read as code.
"""

from __future__ import annotations

import importlib.resources
import json
from collections.abc import Iterable, Mapping

_Value = str | bool | int | None | Iterable["_Value"] | Mapping[str, "_Value"]


def read_script(file_name: str) -> bytes:
    return importlib.resources.files(__name__).joinpath(file_name).read_bytes()


def _edn(value: _Value) -> str:
    if value is None:
        return "nil"
    if isinstance(value, str):
        # Clojure reads a string as JSON writes it: quotes, backslashes and others are escaped the same way.
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{_edn(key)} {_edn(of_key)}" for key, of_key in value.items()) + "}"
    return "[" + " ".join(_edn(each) for each in value) + "]"


def settings_edn(**settings: _Value) -> str:
    """A map for a script to read, one setting to a line: `main_ns="a.b"` is `:main-ns "a.b"`."""
    return "{" + "\n ".join(f":{name.replace('_', '-')} {_edn(value)}" for name, value in settings.items()) + "}\n"
