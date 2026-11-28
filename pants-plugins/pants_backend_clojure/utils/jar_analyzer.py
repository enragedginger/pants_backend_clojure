"""Finding the Clojure namespaces a JAR provides.

Dependency inference maps a required namespace to the `jvm_artifact` whose JAR provides it.
What a JAR provides is read from its entry paths, not from the text of its source files:
`require` loads by path, and a JAR's entries are exactly the paths it can serve.
"""

from __future__ import annotations

import os
import zipfile
from dataclasses import dataclass
from typing import IO

# How an entry that `require` can load ends: source for the JVM, or the class that loads an
# AOT-compiled namespace.
_NAMESPACE_ENTRY_SUFFIXES = (".clj", ".cljc", "__init.class")

# Root-level files that are never namespaces: Leiningen puts the project file in the jars it
# builds, and Clojure reads data_readers files itself.
_ROOT_FILES_THAT_ARE_NOT_NAMESPACES = frozenset({"project", "data_readers"})


def namespace_for_jar_entry(entry: str) -> str | None:
    """The namespace a JAR entry provides, in munged form, or None if it provides none.

    `require` finds a namespace by path: `my-app.core` is `my_app/core.clj`, `.cljc`, or, when
    AOT-compiled, `my_app/core__init.class`. So an entry at such a path provides the namespace,
    whatever the file's text says, and no other entry does.

    The result is munged, with dashes as underscores (`my_app.core`). It is deliberately not
    turned back into a name: `my_app/core.clj` serves a require of `my-app.core` and of
    `my_app.core` alike, and nothing in the path says which the author wrote. Look namespaces
    up with `munge_namespace`.
    """
    if entry.startswith("META-INF/"):
        return None
    for suffix in _NAMESPACE_ENTRY_SUFFIXES:
        if entry.endswith(suffix):
            path = entry[: -len(suffix)]
            break
    else:
        return None
    # A namespace's path has no dot or dash in it (those are the slashes and underscores), and
    # `$` marks the other classes of a compiled namespace. This also rules out directories that
    # merely hold Clojure files, such as `clj-kondo.exports/`.
    if not path or path.endswith("/") or any(char in path for char in ".-$"):
        return None
    if path in _ROOT_FILES_THAT_ARE_NOT_NAMESPACES:
        return None
    return path.replace("/", ".")


@dataclass(frozen=True)
class JarNamespaceAnalysis:
    """The Clojure namespaces a JAR provides.

    Attributes:
        namespaces: The namespaces, in munged form (see `namespace_for_jar_entry`), sorted.
    """

    namespaces: tuple[str, ...]


def analyze_jar_for_namespaces(jar: str | os.PathLike[str] | IO[bytes]) -> JarNamespaceAnalysis:
    """Find the namespaces a JAR provides, from its entry paths.

    Source and AOT-compiled namespaces both count, once each. A file that is not a readable JAR
    provides nothing.

    Args:
        jar: Path to the JAR, or a file object open on it.
    """
    try:
        with zipfile.ZipFile(jar, "r") as jar_file:
            entries = jar_file.namelist()
    except (zipfile.BadZipFile, OSError):
        return JarNamespaceAnalysis(namespaces=())

    namespaces = {namespace for entry in entries if (namespace := namespace_for_jar_entry(entry)) is not None}
    return JarNamespaceAnalysis(namespaces=tuple(sorted(namespaces)))
