"""Tests for finding the Clojure namespaces a JAR provides."""

from __future__ import annotations

import io
import zipfile

import pytest
from pants_backend_clojure.utils.jar_analyzer import analyze_jar_for_namespaces, namespace_for_jar_entry


def jar_of(entries: dict[str, str] | list[str]) -> io.BytesIO:
    """Build a jar in memory. `entries` is entry path -> content, or just entry paths."""
    files = entries if isinstance(entries, dict) else dict.fromkeys(entries, "")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as jar:
        for name, content in files.items():
            jar.writestr(name, content)
    buffer.seek(0)
    return buffer


def namespaces_in(entries: dict[str, str] | list[str]) -> tuple[str, ...]:
    return analyze_jar_for_namespaces(jar_of(entries)).namespaces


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


def test_source_jar() -> None:
    assert namespaces_in(
        {
            "clojure/tools/logging.clj": "(ns clojure.tools.logging)",
            "clojure/tools/logging/impl.clj": "(ns clojure.tools.logging.impl)",
            "META-INF/MANIFEST.MF": "Manifest-Version: 1.0\n",
        }
    ) == ("clojure.tools.logging", "clojure.tools.logging.impl")


def test_ns_form_with_metadata_before_the_name() -> None:
    """The clojure-contrib style, which a search of the source text for `(ns name` misses."""
    source = (
        '(ns ^{:author "Stuart Sierra"\n      :doc "JavaScript Object Notation (JSON) parser/generator."}\n'
        "  clojure.data.json\n  (:refer-clojure :exclude (read)))\n"
    )

    assert namespaces_in({"clojure/data/json.clj": source}) == ("clojure.data.json",)


def test_ns_form_inside_a_docstring_is_not_a_namespace() -> None:
    """clojure.core's own docstrings hold examples such as `(ns foo.bar ...)`.

    Its real `ns` form has metadata before the name, so a search of the text for `(ns name`
    skipped it and found the example instead.
    """
    source = (
        '(ns ^{:doc "The core Clojure language."\n       :author "Rich Hickey"}\n  clojure.core)\n\n'
        '(defmacro ns\n  "Sets *ns* to the namespace named by name. For example:\n\n(ns foo.bar\n  (:require [clojure.string]))\n"\n'
        "  [name & references])\n"
    )

    assert namespaces_in({"clojure/core.clj": source}) == ("clojure.core",)


def test_namespace_declared_at_another_path_is_not_provided() -> None:
    """What a file declares does not matter; `require` loads by path."""
    assert namespaces_in({"clj-kondo.exports/lib/hooks/core.clj": "(ns hooks.core)", "lib/core.clj": "(ns lib.core)"}) == ("lib.core",)


def test_aot_only_jar() -> None:
    assert namespaces_in(
        [
            "my_app/core__init.class",
            "my_app/core$main.class",
            "my_app/core$fn__42.class",
            "my_app/util__init.class",
            "my_app/Record.class",
        ]
    ) == ("my_app.core", "my_app.util")


def test_source_and_aot_classes_of_one_namespace_count_once() -> None:
    assert namespaces_in(["lib/core.clj", "lib/core.cljc", "lib/core__init.class", "lib/aot_only__init.class", "lib/src_only.clj"]) == (
        "lib.aot_only",
        "lib.core",
        "lib.src_only",
    )


def test_root_level_files_that_are_not_namespaces() -> None:
    assert namespaces_in(
        {
            "project.clj": '(defproject medley "1.4.0")',
            "data_readers.clj": "{foo/bar my.ns/reader}",
            "data_readers.cljc": "{}",
            "META-INF/leiningen/medley/medley/project.clj": '(defproject medley "1.4.0")',
            "medley/core.cljc": "(ns medley.core)",
            "potemkin.clj": "(ns potemkin)",
        }
    ) == ("medley.core", "potemkin")


def test_jar_without_clojure() -> None:
    assert namespaces_in(["com/example/Main.class", "META-INF/MANIFEST.MF", "application.properties"]) == ()


def test_empty_jar() -> None:
    assert namespaces_in([]) == ()


def test_file_that_is_not_a_jar() -> None:
    assert analyze_jar_for_namespaces(io.BytesIO(b"this is not a zip file")).namespaces == ()


def test_jar_on_disk(tmp_path) -> None:
    path = tmp_path / "lib.jar"
    path.write_bytes(jar_of(["lib/core.clj"]).getvalue())

    assert analyze_jar_for_namespaces(path).namespaces == ("lib.core",)
