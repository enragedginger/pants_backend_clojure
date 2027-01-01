"""Tests for finding the Clojure namespaces a JAR provides."""

from __future__ import annotations

import pytest
from pants_backend_clojure.utils.jar_analyzer import namespace_for_jar_entry, namespaces_for_jar_entries

# ===== Which entries provide a namespace =====


@pytest.mark.parametrize(
    ("entry", "namespace"),
    [
        ("clojure/data/json.clj", "clojure.data.json"),
        ("medley/core.cljc", "medley.core"),
        ("clojure/data/json__init.class", "clojure.data.json"),
        # A dash in a namespace is an underscore in its path. The path is not turned back into a
        # name: `my_app.core` stands for `my-app.core` and `my_app.core` alike, as it does for
        # `require`.
        ("my_app/core.clj", "my_app.core"),
        ("ring/middleware/anti_forgery__init.class", "ring.middleware.anti_forgery"),
        # Single-segment namespaces exist: potemkin, java-time, primitive-math, ...
        ("potemkin.clj", "potemkin"),
        ("java_time__init.class", "java_time"),
    ],
)
def test_entry_that_provides_a_namespace(entry: str, namespace: str) -> None:
    assert namespace_for_jar_entry(entry) == namespace


@pytest.mark.parametrize(
    "entry",
    [
        # Other classes of an AOT-compiled namespace.
        "clojure/data/json.class",
        "clojure/data/json$read_str.class",
        "clojure/data/json$fn__123.class",
        "com/example/Utils.class",
        # Not Clojure, or not Clojure on the JVM.
        "clojure/data/json.cljs",
        "some/lib.clje",
        "README.md",
        "deps.edn",
        # Files `require` never loads.
        "META-INF/leiningen/medley/medley/project.clj",
        "META-INF/MANIFEST.MF",
        "project.clj",
        "data_readers.clj",
        "data_readers.cljc",
        # Not a path a namespace can have: a dot or a dash in a segment.
        "clj-kondo.exports/medley/medley/hooks.clj",
        "sample.project.clj",
        "my-app/core.clj",
        # A directory entry.
        "clojure/data/",
    ],
)
def test_entry_that_provides_no_namespace(entry: str) -> None:
    assert namespace_for_jar_entry(entry) is None


def test_nested_project_or_data_readers_file_is_a_namespace() -> None:
    """Only the root-level files are special: `lein/project.clj` is the namespace `lein.project`."""
    assert namespace_for_jar_entry("lein/project.clj") == "lein.project"
    assert namespace_for_jar_entry("my/data_readers.clj") == "my.data_readers"


# ===== Whole jars =====


def test_aot_only_jar() -> None:
    assert namespaces_for_jar_entries(
        [
            "my_app/core__init.class",
            "my_app/core$main.class",
            "my_app/core$fn__42.class",
            "my_app/util__init.class",
            "my_app/Record.class",
        ]
    ) == ("my_app.core", "my_app.util")


def test_source_and_aot_classes_of_one_namespace_count_once() -> None:
    assert namespaces_for_jar_entries(
        ["lib/core.clj", "lib/core.cljc", "lib/core__init.class", "lib/aot_only__init.class", "lib/src_only.clj"]
    ) == (
        "lib.aot_only",
        "lib.core",
        "lib.src_only",
    )


def test_jar_without_clojure() -> None:
    assert namespaces_for_jar_entries(["com/example/Main.class", "META-INF/MANIFEST.MF", "application.properties"]) == ()


def test_empty_jar() -> None:
    assert namespaces_for_jar_entries([]) == ()
