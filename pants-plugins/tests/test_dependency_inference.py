"""Tests for Clojure namespace utility functions."""

from pants_backend_clojure.utils.namespace_parser import (
    class_to_path,
    namespace_to_paths,
    path_to_namespace,
)


def test_namespace_to_paths():
    """Test converting namespace to candidate file paths."""
    assert namespace_to_paths("example.project-a.core") == (
        "example/project_a/core.clj",
        "example/project_a/core.cljc",
    )
    assert namespace_to_paths("foo.bar-baz.qux") == (
        "foo/bar_baz/qux.clj",
        "foo/bar_baz/qux.cljc",
    )


def test_path_to_namespace():
    """Test converting file path to namespace."""
    assert path_to_namespace("example/project_a/core.clj") == "example.project-a.core"
    assert path_to_namespace("foo/bar_baz/qux.clj") == "foo.bar-baz.qux"
    assert path_to_namespace("example/core.cljc") == "example.core"


def test_namespace_path_roundtrip():
    """Test that namespace -> path -> namespace conversion is reversible."""
    namespace = "example.project-a.core-utils"
    paths = namespace_to_paths(namespace)
    for path in paths:
        assert path_to_namespace(path) == namespace


# ===== class_to_path tests =====


def test_class_to_path_simple():
    """Test converting simple class names to paths."""
    assert class_to_path("com.example.Foo") == "com/example/Foo.java"
    assert class_to_path("java.util.HashMap") == "java/util/HashMap.java"


def test_class_to_path_nested_packages():
    """Test converting classes in deeply nested packages."""
    assert class_to_path("com.fasterxml.jackson.databind.ObjectMapper") == "com/fasterxml/jackson/databind/ObjectMapper.java"


def test_class_to_path_inner_class():
    """Test converting inner class names (strips after $)."""
    assert class_to_path("java.util.Map$Entry") == "java/util/Map.java"
    assert class_to_path("com.example.Outer$Inner$Nested") == "com/example/Outer.java"
