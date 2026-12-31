"""What the tests of which file a deploy jar loads share: see `test_package_loaded_files.py`."""

from __future__ import annotations

import io
import zipfile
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

EntryTime = tuple[int, int, int, int, int, int]

_JAR = Address("src/myapp", target_name="jar")
OLD, NEW, FUTURE = (2020, 1, 1, 0, 0, 0), (2021, 1, 1, 0, 0, 0), (2090, 1, 1, 0, 0, 0)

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


def make_jar(entries: dict[str, tuple[EntryTime, str]]) -> bytes:
    """A JAR of entries with their times."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as jar:
        for name, (date_time, content) in entries.items():
            jar.writestr(zipfile.ZipInfo(name, date_time), content)
    return out.getvalue()


def loaded_files_rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner(extra_rules=resources.rules(), extra_target_types=[ResourceTarget, ResourcesGeneratorTarget])


def package(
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


def loads_class(rule_runner: RuleRunner, built: BuiltPackage) -> dict[str, bool]:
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


SOURCE_LIBRARY = make_jar({"lib/source.clj": (OLD, '(ns lib.source)\n\n(defn who [] "library")\n')})


def each_way_to_replace_a_namespace(test):
    """The cases of `check_your_namespace_beats_the_class_of_a_librarys`, for one kind of jar."""
    for name, values, ids in (
        ("class_time", [NEW, FUTURE], ["old_class", "class_from_the_future"]),
        ("target", ["clojure_sources", "resources"], None),
        ("slash", ["", "/"], ["", "names_with_slash"]),
        ("reproducible", [False, True], None),
    ):
        test = pytest.mark.parametrize(name, values, ids=ids)(test)
    return test


def check_your_namespace_beats_the_class_of_a_librarys(
    rule_runner: RuleRunner, main: str, reproducible: bool, slash: str, target: str, class_time: EntryTime
) -> None:
    """Build a jar with a library that ships a class for `lib.source`, and your own source of it, and run the jar.

    Also where the names in the library's JAR start with a slash, as they do in a few.
    """
    library = make_jar(
        {
            f"{slash}lib/source.clj": (OLD, '(ns lib.source)\n\n(defn who [] "library")\n'),
            f"{slash}lib/source__init.class": (class_time, "Clojure would fail to load this."),
        }
    )
    files = {
        "src/lib/BUILD": f'{target}(sources=["*.clj"])\n',
        "src/lib/source.clj": '(ns lib.source)\n\n(defn who [] "application")\n',
    }

    built = package(rule_runner, main, reproducible=reproducible, library=library, files=files)

    result = run_built_jar(rule_runner, built, ["clojure.main", "-m", "myapp.core"] if main == "clojure.main" else "myapp.core")
    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().splitlines()[-1] == "application portable"
