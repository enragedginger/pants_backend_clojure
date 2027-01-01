"""Tests for Clojure namespace utility functions."""

from pants_backend_clojure.utils.namespace_parser import munge_namespace, namespace_to_paths, provides_namespace, root_needed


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


def test_munge_namespace():
    """Dashes become underscores; a name written with underscores is the same file."""
    assert munge_namespace("example.project-a.core") == "example.project_a.core"
    assert munge_namespace("example.project_a.core") == "example.project_a.core"
    assert munge_namespace("plain.name") == "plain.name"


def test_provides_namespace():
    """A file provides a namespace when its path ends with the namespace's path."""
    assert provides_namespace("example/project_a/core.clj", "example.project-a.core")
    assert provides_namespace("src/clj/example/project_a/core.cljc", "example.project-a.core")
    assert not provides_namespace("src/other_example/project_a/core.clj", "example.project-a.core")
    assert not provides_namespace("example/project_a/core.clj", "example.project-a.other")
    assert not provides_namespace("example/project_a/core.cljs", "example.project-a.core")


def test_root_needed():
    assert root_needed("my_app/core.clj", "my-app.core") == "."
    assert root_needed("src/clj/my_app/core.cljc", "my-app.core") == "src/clj"
    assert root_needed("src/my_app/other.clj", "my-app.core") is None
