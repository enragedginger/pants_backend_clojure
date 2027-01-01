"""The Clojure scripts that the plugin runs, each in a file of its own beside this one.

A script is the same text in every run. Values that differ between runs are passed as arguments, or in
a data file that `settings_edn` writes. So no namespace or file name, however odd, is read as code.
"""

from __future__ import annotations

import importlib.resources

from pants.engine.fs import CreateDigest, FileContent

from pants_backend_clojure.utils.edn import EdnValue, edn


def read_script(file_name: str) -> bytes:
    return importlib.resources.files(__name__).joinpath(file_name).read_bytes()


def script_namespaces(directory: str) -> CreateDigest:
    """The files of a script that has several namespaces, to put on the classpath. `a.b` is in `a/b.clj`."""
    files = importlib.resources.files(__name__).joinpath(directory).iterdir()
    return CreateDigest(FileContent(f"{directory}/{file.name}", file.read_bytes()) for file in files if file.name.endswith(".clj"))


def settings_edn(**settings: EdnValue) -> str:
    """A map for a script to read, one setting to a line: `main_ns="a.b"` is `:main-ns "a.b"`."""
    return "{" + "\n ".join(f":{name.replace('_', '-')} {edn(value)}" for name, value in settings.items()) + "}\n"
