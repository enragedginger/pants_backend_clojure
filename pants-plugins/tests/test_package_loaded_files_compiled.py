"""End-to-end tests for which file a compiled deploy jar loads: see `test_package_loaded_files.py`."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from pants.testutil.rule_runner import RuleRunner
from tests.clojure_test_fixtures import open_built_jar, run_built_jar
from tests.loaded_files_fixtures import (
    FUTURE,
    OLD,
    EntryTime,
    check_your_namespace_beats_the_class_of_a_librarys,
    each_way_to_replace_a_namespace,
    loaded_files_rule_runner,
    loads_class,
    make_jar,
    package,
)


@pytest.fixture
def rule_runner() -> RuleRunner:
    return loaded_files_rule_runner()


@pytest.mark.parametrize("library_time", [OLD, FUTURE], ids=["old_library", "library_from_the_future"])
@pytest.mark.parametrize("reproducible", [False, True])
def test_compiled_jar_runs_its_compiled_code(rule_runner: RuleRunner, reproducible: bool, library_time: EntryTime) -> None:
    """Whatever the time of a library's source. It can be later than now: a JAR has the time of day of where it was built."""
    library = make_jar({"lib/source.clj": (library_time, '(ns lib.source)\n\n(defn who [] "library")\n')})

    built = package(rule_runner, "myapp.core", reproducible=reproducible, library=library)

    loaded = loads_class(rule_runner, built)
    # The application, a library that ships as source, and Clojure, which ships its classes.
    assert {"myapp/core", "myapp/portable", "lib/source", "clojure/core", "clojure/spec/alpha"} <= loaded.keys()
    assert [path for path, loads in loaded.items() if not loads] == []
    result = run_built_jar(rule_runner, built, "myapp.core")
    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode() == "library portable\n"
    with open_built_jar(rule_runner, built) as jar:
        # A library that only Clojure depends on, and that ships as source.
        assert "clojure/core/specs/alpha.clj" in jar.namelist()
        # The times are set, and not left to how long it took to compile.
        source, compiled = (datetime(*jar.getinfo(f"myapp/core{suffix}").date_time) for suffix in (".clj", "__init.class"))
    assert compiled - source == timedelta(seconds=2)


@each_way_to_replace_a_namespace
def test_your_namespace_beats_the_class_of_a_librarys(
    rule_runner: RuleRunner, reproducible: bool, slash: str, target: str, class_time: EntryTime
) -> None:
    check_your_namespace_beats_the_class_of_a_librarys(rule_runner, "myapp.core", reproducible, slash, target, class_time)
