"""End-to-end tests for which file of a namespace a deploy jar loads: its source or its class.

Where a jar has both, Clojure goes by the times of the entries, and loads the class only when
it is newer than the source. Whatever sets the times in a jar decides that too.

What takes a jar with a compiled application is in `test_package_loaded_files_compiled.py`, so that
neither file takes too long.
"""

from __future__ import annotations

import io
import struct
import zipfile
from datetime import datetime, timezone

import pytest
from pants.testutil.rule_runner import RuleRunner
from tests.clojure_test_fixtures import open_built_jar
from tests.loaded_files_fixtures import (
    NEW,
    OLD,
    SOURCE_LIBRARY,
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


def test_time_of_a_class_that_a_library_ships_is_kept_in_order(rule_runner: RuleRunner) -> None:
    """A reproducible jar loads what an ordinary one loads, for each way in which a library can have both files."""
    not_a_class = "Clojure would fail to load this."
    library = make_jar(
        {
            "lib/source.clj": (OLD, '(ns lib.source)\n\n(defn who [] "library")\n'),
            "lib/newer__init.class": (NEW, not_a_class),
            "lib/newer.clj": (OLD, "(ns lib.newer)\n"),
            "lib/newer.cljc": (NEW, "(ns lib.newer)\n"),
            "lib/same__init.class": (OLD, not_a_class),
            "lib/same.clj": (OLD, "(ns lib.same)\n"),
            "lib/older__init.class": (OLD, not_a_class),
            "lib/older.cljc": (NEW, "(ns lib.older)\n"),
            "lib/alone__init.class": (OLD, not_a_class),
        }
    )
    ordinary = loads_class(rule_runner, package(rule_runner, "clojure.main", reproducible=False, library=library))
    reproducible = loads_class(rule_runner, package(rule_runner, "clojure.main", reproducible=True, library=library))

    assert reproducible == ordinary
    assert {path: loads for path, loads in ordinary.items() if path.startswith("lib/")} == {
        "lib/newer": True,
        "lib/same": False,
        "lib/older": False,
        "lib/alone": True,
    }


@each_way_to_replace_a_namespace
def test_your_namespace_beats_the_class_of_a_librarys(
    rule_runner: RuleRunner, reproducible: bool, slash: str, target: str, class_time: EntryTime
) -> None:
    check_your_namespace_beats_the_class_of_a_librarys(rule_runner, "clojure.main", reproducible, slash, target, class_time)


@pytest.mark.parametrize("main", ["clojure.main", "myapp.core"], ids=["source_only", "compiled"])
@pytest.mark.parametrize("reproducible", [False, True])
def test_class_that_one_library_has_of_anothers_namespace_is_loaded(rule_runner: RuleRunner, reproducible: bool, main: str) -> None:
    """As on a classpath. The library is compiled against that class, and not against the source of the other library."""
    source = '(ns lib.source)\n\n(defn who [] "library")\n'
    libraries = {
        "lib": make_jar({"lib/source.clj": (OLD, source)}),
        "other": make_jar({"lib/source__init.class": (NEW, "Compiled along with the other library.")}),
    }

    # Nothing of the application requires it: the class here is not one that could be loaded.
    core = "(ns myapp.core (:gen-class))\n\n(defn -main [& _args])\n"
    built = package(rule_runner, main, reproducible=reproducible, library=libraries, files={"src/myapp/core.clj": core})

    with open_built_jar(rule_runner, built) as jar:
        assert jar.read("lib/source.clj").decode() == source
    assert loads_class(rule_runner, built)["lib/source"]


def test_reproducible_jar_does_not_depend_on_the_time_zone(rule_runner: RuleRunner) -> None:
    """One library has the source, with a time as on the clock, and another the class, with an exact time.

    The class is an hour newer if the clock showed UTC, and three hours older if it was in New York,
    which is the time zone that the build is told to be in.
    """
    source = make_jar({"lib/other.clj": ((2020, 6, 1, 12, 0, 0), "(ns lib.other)\n")})
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as jar:
        entry = zipfile.ZipInfo("lib/other__init.class", (2020, 6, 1, 12, 0, 0))
        exact_time = int(datetime(2020, 6, 1, 13, tzinfo=timezone.utc).timestamp())
        entry.extra = struct.pack("<HHBl", 0x5455, 5, 1, exact_time)
        jar.writestr(entry, "not a class")

    built = package(
        rule_runner,
        "clojure.main",
        reproducible=True,
        library={"lib": SOURCE_LIBRARY, "one": source, "two": out.getvalue()},
        options=("--jvm-global-options=-Duser.timezone=America/New_York",),
    )

    assert loads_class(rule_runner, built)["lib/other"]
