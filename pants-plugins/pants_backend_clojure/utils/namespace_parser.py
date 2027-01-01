"""Utilities for Clojure namespace and file path conversions.

This module provides utility functions for going from a Clojure namespace name
to the file paths it is loaded from.

For parsing Clojure source files to extract namespaces, requires, and imports,
use the ClojureNamespaceAnalysis rule from pants_backend_clojure.namespace_analysis,
which properly invokes clj-kondo inside the Pants sandbox.
"""

from __future__ import annotations

from pants_backend_clojure.config import CLOJURE_SOURCE_EXTENSIONS


def munge_namespace(namespace: str) -> str:
    """The form in which a namespace names files: dashes as underscores.

    `my-app.core` becomes `my_app.core`, which with its dots as slashes is the path `require`
    loads it from. `my-app.core` and `my_app.core` munge alike because they are the same file.
    This is all `require` changes in a name; the munged form cannot be turned back.
    """
    return namespace.replace("-", "_")


def namespace_to_paths(namespace: str) -> tuple[str, ...]:
    """Convert a Clojure namespace to all candidate file paths.

    Returns a tuple of candidate paths for each supported Clojure source extension,
    e.g. ("example/project_a/core.clj", "example/project_a/core.cljc")
    """
    stem = munge_namespace(namespace).replace(".", "/")
    return tuple(f"{stem}{ext}" for ext in CLOJURE_SOURCE_EXTENSIONS)


def root_needed(file_path: str, namespace: str) -> str | None:
    """The source root that a file has to be under for `require` to find `namespace` in it, and None if none would do.

    `require` finds a namespace by path, relative to a classpath root: `my-app.core` is
    `my_app/core.clj` or `.cljc`. A file that declares a namespace but sits elsewhere is never
    loaded by a `require` of it, so it does not provide it. Which source root the file has is not
    looked at here.
    """
    for candidate in namespace_to_paths(namespace):
        if file_path == candidate:
            return "."
        if file_path.endswith(f"/{candidate}"):
            return file_path[: -len(candidate) - 1]
    return None


def provides_namespace(file_path: str, namespace: str) -> bool:
    """Whether a file that declares `namespace` is the file `require` would load for it, from some source root."""
    return root_needed(file_path, namespace) is not None
