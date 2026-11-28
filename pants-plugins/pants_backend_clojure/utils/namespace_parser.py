"""Utilities for Clojure namespace and file path conversions.

This module provides utility functions for converting between Clojure
namespace names and file paths.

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


def provides_namespace(file_path: str, namespace: str) -> bool:
    """Whether a file that declares `namespace` is the file `require` would load for it.

    `require` finds a namespace by path, relative to a classpath root: `my-app.core` is
    `my_app/core.clj` or `.cljc`. A file that declares a namespace but sits elsewhere is never
    loaded by a `require` of it, so it does not provide it. The file's source root is not
    consulted; the path only has to end with the namespace's path.
    """
    return any(file_path == candidate or file_path.endswith(f"/{candidate}") for candidate in namespace_to_paths(namespace))


def path_to_namespace(file_path: str) -> str:
    """Convert a file path to a Clojure namespace.

    Args:
        file_path: The file path (relative or absolute).

    Returns:
        The expected namespace name for the file.

    Example:
        "example/project_a/core.clj" -> "example.project-a.core"

    Note:
        Clojure uses hyphens in namespaces for underscores in file paths.
    """
    # Remove .clj or .cljc extension
    path = file_path
    if path.endswith(".clj"):
        path = path[:-4]
    elif path.endswith(".cljc"):
        path = path[:-5]

    # Convert path separators to dots and underscores to hyphens
    namespace = path.replace("/", ".").replace("_", "-")
    return namespace


def class_to_path(class_name: str) -> str:
    """Convert a Java class name to its expected file path.

    Args:
        class_name: The fully-qualified Java class name.

    Returns:
        The expected file path for the class.

    Examples:
        "com.example.Foo" -> "com/example/Foo.java"
        "java.util.HashMap" -> "java/util/HashMap.java"
        "java.util.Map$Entry" -> "java/util/Map.java" (inner class)

    Note:
        Inner classes (containing $) are mapped to their outer class file.
    """
    # Handle inner classes by taking only the outer class
    if "$" in class_name:
        class_name = class_name.split("$")[0]

    path = class_name.replace(".", "/")
    return f"{path}.java"
