"""End-to-end tests for which copy of a file a deploy jar gets, and for reproducible jars.

A deploy jar is one classpath root made out of many. When two of them have a file at the same
path only one copy can go in, and which one must not be an accident of the file system or of
how many JARs there are. The rule:

1. the application's own sources and compiled classes,
2. then JARs built from first-party targets (resources, Java),
3. then third-party JARs, in the order Pants gives the classpath.

The libraries here are JARs built in the test, so each test says exactly what collides.
"""

from __future__ import annotations

import time
from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.core.goals.package import BuiltPackage
from pants.engine.addresses import Addresses
from pants.engine.rules import QueryRule
from pants.jvm.classpath import Classpath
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

# With the Clojure runtime's three JARs, no fillers keeps the jar under eight JARs and six
# takes it over. Eight is where a Clojure map stops keeping the order it was built in, which
# is what used to decide these cases.
_FEW, _MANY = 0, 6


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner(
        QueryRule(Classpath, [Addresses]),
    )


def _libraries(jars: dict[str, dict[str, str]], fillers: int = 0, **kwargs) -> tuple[dict, list[str]]:
    """The files for the libraries `jars` and `fillers` more that collide with nothing, and all their addresses."""
    jars = {**jars, **{f"filler{i}": {f"filler{i}/core.clj": f"(ns filler{i}.core)\n"} for i in range(fillers)}}
    files = {
        "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
        **local_jar_artifacts(
            jars,
            resolve="java17",
            directory="3rdparty/local",
            lockfile="locks/jvm/java17.lock.jsonc",
            extra_lockfile=CLOJURE_LOCKFILE,
            **kwargs,
        ),
    }
    return files, [f"3rdparty/local:{name}" for name in jars]


def _read(rule_runner: RuleRunner, built, path: str) -> str:
    with open_built_jar(rule_runner, built) as jar:
        return jar.read(path).decode()


_SHADOWING_APP = {
    "src/myapp/core.clj": dedent(
        """\
        (ns myapp.core
          (:require [shadow.core :as shadow])
          (:gen-class))

        (defn -main [& args]
          (println shadow/who))
        """
    ),
    # The application's own copy of a namespace that a library ships too.
    "src/shadow/BUILD": 'clojure_source(name="core", source="core.clj")\n',
    "src/shadow/core.clj": '(ns shadow.core)\n\n(def who "application")\n',
}
_SHADOWED_LIBRARY = {"shadowlib": {"shadow/core.clj": '(ns shadow.core)\n\n(def who "library")\n'}}


@pytest.mark.parametrize("fillers", [_FEW, _MANY], ids=["few_jars", "many_jars"])
def test_the_applications_file_beats_a_librarys_in_a_source_only_jar(rule_runner: RuleRunner, fillers: int) -> None:
    """A first-party namespace that shadows a library's is the one in the jar, however many JARs there are."""
    libraries, addresses = _libraries(_SHADOWED_LIBRARY, fillers)
    rule_runner.write_files(
        {
            **libraries,
            **_SHADOWING_APP,
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["src/shadow:core", *{addresses!r}])
                clojure_deploy_jar(name="jar", main="clojure.main", dependencies=[":core"])
                """
            ),
        }
    )

    built = package_deploy_jar(rule_runner, _JAR)

    assert '"application"' in _read(rule_runner, built, "shadow/core.clj")
    result = run_built_jar(rule_runner, built, ["clojure.main", "-m", "myapp.core"])
    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().strip() == "application"


@pytest.mark.parametrize("fillers", [_FEW, _MANY], ids=["few_jars", "many_jars"])
def test_the_applications_file_beats_a_librarys_in_a_compiled_jar(rule_runner: RuleRunner, fillers: int) -> None:
    """The same for a compiled jar: the source in it, and the classes compiled, are the application's."""
    libraries, addresses = _libraries(_SHADOWED_LIBRARY, fillers)
    rule_runner.write_files(
        {
            **libraries,
            **_SHADOWING_APP,
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["src/shadow:core", *{addresses!r}])
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"])
                """
            ),
        }
    )

    built = package_deploy_jar(rule_runner, _JAR)

    assert '"application"' in _read(rule_runner, built, "shadow/core.clj")
    result = run_built_jar(rule_runner, built, "myapp.core")
    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().strip() == "application"


@pytest.mark.parametrize("fillers", [_FEW, _MANY], ids=["few_jars", "many_jars"])
@pytest.mark.parametrize("file_names", [("aaa", "zzz"), ("zzz", "aaa")], ids=["first_is_aaa.jar", "first_is_zzz.jar"])
def test_between_two_libraries_the_one_first_on_the_classpath_wins(
    rule_runner: RuleRunner, file_names: tuple[str, str], fillers: int
) -> None:
    """Two libraries ship `shared/which.txt`. The copy kept is that of the artifact Pants puts first.

    Pants orders a target's dependencies by address, so `3rdparty/local:first` comes before
    `3rdparty/local:second`. What the JAR files are called has nothing to do with it: the two
    cases give them each other's names, and the winner is the other file.
    """
    libraries, addresses = _libraries(
        {"first": {"shared/which.txt": "first"}, "second": {"shared/which.txt": "second"}},
        fillers,
        coordinates={"first": ("com.example", file_names[0]), "second": ("com.example", file_names[1])},
    )
    rule_runner.write_files(
        {
            **libraries,
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies={list(reversed(addresses))!r})
                clojure_deploy_jar(name="jar", main="clojure.main", dependencies=[":core"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core)\n",
        }
    )

    built = package_deploy_jar(rule_runner, _JAR)

    assert _read(rule_runner, built, "shared/which.txt") == "first"

    # And that is the order of the classpath that `test`, `check` and `repl` give the code:
    # asked of Pants here, not assumed.
    classpath = list(rule_runner.request(Classpath, [Addresses([Address("src/myapp", target_name="core")])]).args())
    first_jar, second_jar = (f"com.example_{name}_1.0.jar" for name in file_names)
    assert classpath.index(first_jar) < classpath.index(second_jar)


@pytest.mark.parametrize("resources_name", ["config", "settings"])
@pytest.mark.parametrize("fillers", [_FEW, _MANY], ids=["few_jars", "many_jars"])
def test_a_first_party_resource_beats_a_librarys_file(rule_runner: RuleRunner, resources_name: str, fillers: int) -> None:
    """A `resources` target's `logback.xml` or `config.edn` is the one in the jar, not a library's.

    It reaches the jar as a JAR too (`...resources.jar`), beside the libraries' on the
    classpath, and is told from them by not being in the lockfile.

    The target's name is part of that JAR's file name, and the order of a directory listing is
    what used to decide this. On macOS, which lists by a hash of the name, a target called
    `settings` lost to this library and one called `config` won.
    """
    libraries, addresses = _libraries({"configured": {"myapp/config.edn": "{:from :library}\n"}}, fillers)
    rule_runner.write_files(
        {
            **libraries,
            "src/myapp/BUILD": dedent(
                f"""\
                resources(name={resources_name!r}, sources=["config.edn"])
                clojure_source(name="core", source="core.clj", dependencies=[":{resources_name}", *{addresses!r}])
                clojure_deploy_jar(name="jar", main="clojure.main", dependencies=[":core"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core)\n",
            "src/myapp/config.edn": "{:from :application}\n",
        }
    )

    built = package_deploy_jar(rule_runner, _JAR)

    assert _read(rule_runner, built, "myapp/config.edn") == "{:from :application}\n"


def test_what_an_artifact_depends_on_comes_right_after_it(rule_runner: RuleRunner) -> None:
    """`spec.alpha` has no target. It is on the classpath as Clojure depends on it, and so before the library."""
    libraries, [late] = _libraries({"late": {"clojure/spec/test/alpha.clj": "(ns clojure.spec.test.alpha)\n(def late 1)\n"}})
    rule_runner.write_files(
        {
            **libraries,
            "src/myapp/core.clj": "(ns myapp.core)\n",
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["3rdparty/jvm:org.clojure_clojure", "{late}"])
                clojure_deploy_jar(name="jar", main="clojure.main", dependencies=[":core"])
                """
            ),
        }
    )

    built = package_deploy_jar(rule_runner, _JAR)

    assert "(def late 1)" not in _read(rule_runner, built, "clojure/spec/test/alpha.clj")


def test_a_target_generator_in_a_cycle(rule_runner: RuleRunner) -> None:
    """No code is in a cycle here: all files of `a` need `b`, as its BUILD file says, and a file of `b` needs `a.x`."""
    libraries, _ = _libraries({})
    rule_runner.write_files(
        {
            **libraries,
            "src/a/BUILD": 'clojure_sources(name="a", dependencies=["src/b"])\n',
            "src/a/x.clj": "(ns a.x)\n(def x 1)\n",
            "src/b/BUILD": 'clojure_sources(name="b")\n',
            "src/b/y.clj": "(ns b.y (:require [a.x :as x]))\n(def y x/x)\n",
            "src/myapp/core.clj": "(ns myapp.core (:require [b.y :as y]) (:gen-class))\n(defn -main [& _] (println y/y))\n",
            "src/myapp/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj")
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"])
                """
            ),
        }
    )

    built = package_deploy_jar(rule_runner, _JAR)

    assert run_built_jar(rule_runner, built, "myapp.core").stdout.decode().strip() == "1"


def test_a_data_reader_tag_declared_twice_goes_to_the_first_declaration(rule_runner: RuleRunner) -> None:
    """`data_readers.clj` files are merged into one map, and a tag can only map to one reader.

    The same precedence decides: the application's reader for a tag beats a library's, and
    between two libraries the first on the classpath wins. Tags declared once are all kept.
    """
    libraries, addresses = _libraries(
        {
            "first": {"data_readers.clj": "{shared/tag first.core/read-it, libs/tag first.core/read-it, first/only first.core/read-it}\n"},
            "second": {"data_readers.clj": "{shared/tag second.core/read-it, libs/tag second.core/read-it}\n"},
        }
    )
    rule_runner.write_files(
        {
            **libraries,
            "src/BUILD": 'clojure_source(name="readers", source="data_readers.clj")\n',
            "src/data_readers.clj": "{shared/tag myapp.core/read-it, app/only myapp.core/read-it}\n",
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["src:readers", *{addresses!r}])
                clojure_deploy_jar(name="jar", main="clojure.main", dependencies=[":core"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core)\n\n(defn read-it [x] x)\n",
        }
    )

    built = package_deploy_jar(rule_runner, _JAR)

    readers = dict(pair.split() for pair in _read(rule_runner, built, "data_readers.clj").strip().strip("{}").split(","))
    assert readers == {
        "shared/tag": "myapp.core/read-it",
        "app/only": "myapp.core/read-it",
        "libs/tag": "first.core/read-it",
        "first/only": "first.core/read-it",
    }


@pytest.mark.parametrize("main", ["myapp.core", "clojure.main"])
def test_the_only_data_readers_are_kept_as_they_are(rule_runner: RuleRunner, main: str) -> None:
    """Merging understands less than Clojure does: this file would not survive it."""
    readers = "#?(:clj {my/tag myapp.core/read-it} :cljs {my/tag other/read-it}) ; for both\n"
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "src/BUILD": 'resources(name="readers", sources=["data_readers.cljc"])\n',
            "src/data_readers.cljc": readers,
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["src:readers"])
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n\n(defn read-it [x] x)\n\n(defn -main [& args])\n",
        }
    )

    assert _read(rule_runner, package_deploy_jar(rule_runner, _JAR), "data_readers.cljc") == readers


def test_data_readers_with_nothing_in_them(rule_runner: RuleRunner) -> None:
    libraries, addresses = _libraries({name: {"data_readers.clj": "; none yet\n"} for name in ("first", "second")})
    rule_runner.write_files(
        {
            **libraries,
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies={addresses!r})
                clojure_deploy_jar(name="jar", main="clojure.main", dependencies=[":core"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core)\n",
        }
    )

    assert _read(rule_runner, package_deploy_jar(rule_runner, _JAR), "data_readers.clj").strip() == "{}"


def _build(rule_runner: RuleRunner, build: int, reproducible: bool, timezone: str = "UTC") -> tuple[bytes, BuiltPackage]:
    """Build `src/myapp:jar` as build number `build`: its bytes, and the package.

    Pants caches a process by what goes into it, so a second identical build is the first one
    handed back, and comparing the two proves nothing. A JVM option that does nothing
    (`-Dbuild=1`, `-Dbuild=2`) is part of the command line of every JVM process, so builds with
    different numbers are each really run.
    """
    set_deploy_jar_options(
        rule_runner,
        [
            f"--jvm-global-options=['-Dbuild={build}', '-Duser.timezone={timezone}']",
            f"--jvm-reproducible-jars={'true' if reproducible else 'false'}",
        ],
    )
    built = package_deploy_jar(rule_runner, _JAR)
    with open_built_jar(rule_runner, built) as jar:
        assert jar.fp is not None
        jar.fp.seek(0)
        return jar.fp.read(), built


@pytest.mark.parametrize("main", ["clojure.main", "myapp.core"], ids=["source_only", "compiled"])
def test_reproducible_jars_gives_the_same_bytes_from_two_real_builds(rule_runner: RuleRunner, main: str) -> None:
    """With `[jvm].reproducible_jars`, building this small application twice gives the same jar, byte for byte.

    The compiler does not promise that: it can order the fields of a class differently where a
    function uses more than eight locals from around it.

    Without it the two differ, which is also what shows that the second build here is a build
    and not the first one out of the cache.
    """
    libraries, addresses = _libraries(
        {
            "driver-a": {
                "a/core.clj": "(ns a.core)\n",
                "META-INF/services/java.sql.Driver": "a.Driver\n",
                "data_readers.clj": "{a/tag a.core/read}\n",
            },
            "driver-b": {
                "b/core.clj": "(ns b.core)\n",
                "META-INF/services/java.sql.Driver": "b.Driver\n",
                "data_readers.clj": "{b/tag b.core/read}\n",
            },
        },
        _MANY,
    )
    rule_runner.write_files(
        {
            **libraries,
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies={addresses!r})
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"])
                """
            ),
            "src/myapp/core.clj": dedent(
                """\
                (ns myapp.core
                  (:require [a.core] [b.core] [filler0.core])
                  (:gen-class))

                (defprotocol Greeter (greet [this]))
                (defrecord Friendly [name] Greeter (greet [_] (str "hello " name)))

                (defn -main [& args]
                  (println (greet (->Friendly "world")) (map #(* % %) [1 2 3])))
                """
            ),
        }
    )

    # Two builds, more than two seconds apart: a jar's timestamps are no finer than that.
    plain_one, _ = _build(rule_runner, 1, reproducible=False)
    time.sleep(2.5)
    plain_two, _ = _build(rule_runner, 2, reproducible=False)
    assert plain_one != plain_two, "the second build came out of the cache: this test proves nothing"

    # Two builds with the option on, the second where the clock on the wall shows another time.
    reproducible_one, _ = _build(rule_runner, 1, reproducible=True)
    time.sleep(2.5)
    reproducible_two, built = _build(rule_runner, 2, reproducible=True, timezone="Asia/Kolkata")
    assert reproducible_one == reproducible_two

    # What was done to the jar to get there: the entries have a fixed time, and are sorted but
    # for the manifest. (Compiled namespaces have a later one: see test_package_loaded_files.py.)
    with open_built_jar(rule_runner, built) as jar:
        assert {info.date_time for info in jar.infolist()} <= {(2000, 1, 1, 0, 0, 0), (2000, 1, 1, 0, 0, 2)}
        assert not any(info.extra for info in jar.infolist())
        first, *names = jar.namelist()
        assert first == "META-INF/MANIFEST.MF"
        assert names == sorted(names)
        manifest = jar.read("META-INF/MANIFEST.MF").decode()
    assert f"Main-Class: {main}" in manifest
    assert ("X-Source-Only: true" in manifest) == (main == "clojure.main")

    # And it is still a jar that runs, with the merged files in it.
    result = run_built_jar(rule_runner, built, ["clojure.main", "-m", "myapp.core"] if main == "clojure.main" else "myapp.core")
    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().strip() == "hello world (1 4 9)"
    with open_built_jar(rule_runner, built) as jar:
        assert jar.read("META-INF/services/java.sql.Driver").decode().split() == ["a.Driver", "b.Driver"]
