"""End-to-end tests for which file of a namespace a deploy jar loads: its source or its class.

Where a jar has both, Clojure goes by the times of the entries, and loads the class only when
it is newer than the source. Whatever sets the times in a jar decides that too.
"""

from __future__ import annotations

import io
import struct
import zipfile
from datetime import datetime, timedelta, timezone
from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.core.goals.package import BuiltPackage
from pants.core.target_types import ResourcesGeneratorTarget, ResourceTarget
from pants.jvm import resources
from pants.testutil.rule_runner import RuleRunner
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    deploy_jar_rule_runner,
    local_jar_artifacts,
    open_built_jar,
    package_deploy_jar,
    run_built_jar,
    set_deploy_jar_options,
)

_JAR = Address("src/myapp", target_name="jar")
_OLD, _NEW, _FUTURE = (2020, 1, 1, 0, 0, 0), (2021, 1, 1, 0, 0, 0), (2090, 1, 1, 0, 0, 0)

_CORE = dedent(
    """\
    (ns myapp.core
      (:require [lib.source :as source] [myapp.portable :as portable])
      (:gen-class))

    (defmacro loaded-from [] (println "compiled as it is loaded") nil)
    (loaded-from)

    (defn -main [& _args]
      (println (source/who) (portable/who)))
    """
)


def _jar(entries: dict[str, tuple[tuple[int, int, int, int, int, int], str]]) -> bytes:
    """A JAR of entries with their times."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as jar:
        for name, (date_time, content) in entries.items():
            jar.writestr(zipfile.ZipInfo(name, date_time), content)
    return out.getvalue()


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner(extra_rules=resources.rules(), extra_target_types=[ResourceTarget, ResourcesGeneratorTarget])


def _package(
    rule_runner: RuleRunner,
    main: str,
    *,
    reproducible: bool,
    library: bytes | dict[str, bytes],
    files: dict[str, str] | None = None,
    options: tuple[str, ...] = (),
) -> BuiltPackage:
    libraries = {"lib": library} if isinstance(library, bytes) else library
    others = ["src/lib"] if "src/lib/BUILD" in (files or {}) else []
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            **local_jar_artifacts(
                libraries,
                resolve="java17",
                directory="3rdparty/local",
                lockfile="locks/jvm/java17.lock.jsonc",
                extra_lockfile=CLOJURE_LOCKFILE,
            ),
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_sources(name="app", sources=["*.clj", "*.cljc"], dependencies={[f"3rdparty/local:{name}" for name in libraries]!r})
                clojure_deploy_jar(name="jar", main={main!r}, dependencies={[":app", *others]!r})
                """
            ),
            "src/myapp/core.clj": _CORE,
            "src/myapp/portable.cljc": '(ns myapp.portable)\n\n(defn who [] "portable")\n',
            **(files or {}),
        }
    )
    set_deploy_jar_options(rule_runner, [f"--jvm-reproducible-jars={reproducible}", *options])
    return package_deploy_jar(rule_runner, _JAR)


def _loads_class(rule_runner: RuleRunner, built: BuiltPackage) -> dict[str, bool]:
    """For each namespace that the jar has compiled, whether Clojure loads the class. As in `clojure.lang.RT/load`."""
    with open_built_jar(rule_runner, built) as jar:
        times = {info.filename: info.date_time for info in jar.infolist()}
    result = {}
    for name, time in times.items():
        if name.endswith("__init.class"):
            path = name.removesuffix("__init.class")
            source = times.get(f"{path}.clj", times.get(f"{path}.cljc"))
            result[path] = source is None or time > source
    return result


_SOURCE_LIBRARY = _jar({"lib/source.clj": (_OLD, '(ns lib.source)\n\n(defn who [] "library")\n')})


@pytest.mark.parametrize("library_time", [_OLD, _FUTURE], ids=["old_library", "library_from_the_future"])
@pytest.mark.parametrize("reproducible", [False, True])
def test_compiled_jar_runs_its_compiled_code(
    rule_runner: RuleRunner, reproducible: bool, library_time: tuple[int, int, int, int, int, int]
) -> None:
    """Whatever the time of a library's source. It can be later than now: a JAR has the time of day of where it was built."""
    library = _jar({"lib/source.clj": (library_time, '(ns lib.source)\n\n(defn who [] "library")\n')})

    built = _package(rule_runner, "myapp.core", reproducible=reproducible, library=library)

    loads_class = _loads_class(rule_runner, built)
    # The application, a library that ships as source, and Clojure, which ships its classes.
    assert {"myapp/core", "myapp/portable", "lib/source", "clojure/core", "clojure/spec/alpha"} <= loads_class.keys()
    assert [path for path, loads in loads_class.items() if not loads] == []
    result = run_built_jar(rule_runner, built, "myapp.core")
    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode() == "library portable\n"
    # The times are set, and not left to how long it took to compile.
    with open_built_jar(rule_runner, built) as jar:
        source, compiled = (datetime(*jar.getinfo(f"myapp/core{suffix}").date_time) for suffix in (".clj", "__init.class"))
    assert compiled - source == timedelta(seconds=2)


def test_time_of_a_class_that_a_library_ships_is_kept_in_order(rule_runner: RuleRunner) -> None:
    """A reproducible jar loads what an ordinary one loads, for each way in which a library can have both files."""
    not_a_class = "Clojure would fail to load this."
    library = _jar(
        {
            "lib/source.clj": (_OLD, '(ns lib.source)\n\n(defn who [] "library")\n'),
            "lib/newer__init.class": (_NEW, not_a_class),
            "lib/newer.clj": (_OLD, "(ns lib.newer)\n"),
            "lib/newer.cljc": (_NEW, "(ns lib.newer)\n"),
            "lib/same__init.class": (_OLD, not_a_class),
            "lib/same.clj": (_OLD, "(ns lib.same)\n"),
            "lib/older__init.class": (_OLD, not_a_class),
            "lib/older.cljc": (_NEW, "(ns lib.older)\n"),
            "lib/alone__init.class": (_OLD, not_a_class),
        }
    )
    ordinary = _loads_class(rule_runner, _package(rule_runner, "clojure.main", reproducible=False, library=library))
    reproducible = _loads_class(rule_runner, _package(rule_runner, "clojure.main", reproducible=True, library=library))

    assert reproducible == ordinary
    assert {path: loads for path, loads in ordinary.items() if path.startswith("lib/")} == {
        "lib/newer": True,
        "lib/same": False,
        "lib/older": False,
        "lib/alone": True,
    }


@pytest.mark.parametrize("class_time", [_NEW, _FUTURE], ids=["old_class", "class_from_the_future"])
@pytest.mark.parametrize("target", ["clojure_sources", "resources"])
@pytest.mark.parametrize("slash", ["", "/"], ids=["", "names_with_slash"])
@pytest.mark.parametrize("main", ["clojure.main", "myapp.core"], ids=["source_only", "compiled"])
@pytest.mark.parametrize("reproducible", [False, True])
def test_your_namespace_beats_the_class_of_a_librarys(
    rule_runner: RuleRunner, reproducible: bool, main: str, slash: str, target: str, class_time: tuple[int, int, int, int, int, int]
) -> None:
    """Also where the names in the library's JAR start with a slash, as they do in a few."""
    library = _jar(
        {
            f"{slash}lib/source.clj": (_OLD, '(ns lib.source)\n\n(defn who [] "library")\n'),
            f"{slash}lib/source__init.class": (class_time, "Clojure would fail to load this."),
        }
    )
    files = {
        "src/lib/BUILD": f'{target}(sources=["*.clj"])\n',
        "src/lib/source.clj": '(ns lib.source)\n\n(defn who [] "application")\n',
    }

    built = _package(rule_runner, main, reproducible=reproducible, library=library, files=files)

    result = run_built_jar(rule_runner, built, ["clojure.main", "-m", "myapp.core"] if main == "clojure.main" else "myapp.core")
    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().splitlines()[-1] == "application portable"


@pytest.mark.parametrize("main", ["clojure.main", "myapp.core"], ids=["source_only", "compiled"])
@pytest.mark.parametrize("reproducible", [False, True])
def test_class_that_one_library_has_of_anothers_namespace_is_loaded(rule_runner: RuleRunner, reproducible: bool, main: str) -> None:
    """As on a classpath. The library is compiled against that class, and not against the source of the other library."""
    source = '(ns lib.source)\n\n(defn who [] "library")\n'
    libraries = {
        "lib": _jar({"lib/source.clj": (_OLD, source)}),
        "other": _jar({"lib/source__init.class": (_NEW, "Compiled along with the other library.")}),
    }

    # Nothing of the application requires it: the class here is not one that could be loaded.
    core = "(ns myapp.core (:gen-class))\n\n(defn -main [& _args])\n"
    built = _package(rule_runner, main, reproducible=reproducible, library=libraries, files={"src/myapp/core.clj": core})

    with open_built_jar(rule_runner, built) as jar:
        assert jar.read("lib/source.clj").decode() == source
    assert _loads_class(rule_runner, built)["lib/source"]


def test_reproducible_jar_does_not_depend_on_the_time_zone(rule_runner: RuleRunner) -> None:
    """One library has the source, with a time as on the clock, and another the class, with an exact time.

    The class is an hour newer if the clock showed UTC, and three hours older if it was in New York,
    which is the time zone that the build is told to be in.
    """
    source = _jar({"lib/other.clj": ((2020, 6, 1, 12, 0, 0), "(ns lib.other)\n")})
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as jar:
        entry = zipfile.ZipInfo("lib/other__init.class", (2020, 6, 1, 12, 0, 0))
        exact_time = int(datetime(2020, 6, 1, 13, tzinfo=timezone.utc).timestamp())
        entry.extra = struct.pack("<HHBl", 0x5455, 5, 1, exact_time)
        jar.writestr(entry, "not a class")

    built = _package(
        rule_runner,
        "clojure.main",
        reproducible=True,
        library={"lib": _SOURCE_LIBRARY, "one": source, "two": out.getvalue()},
        options=("--jvm-global-options=-Duser.timezone=America/New_York",),
    )

    assert _loads_class(rule_runner, built)["lib/other"]
