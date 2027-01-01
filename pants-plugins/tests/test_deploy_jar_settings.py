"""What the build script of a deploy jar is told. That it makes the right jar is tested with the `package` goal."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from pants.build_graph.address import Address
from pants.engine.fs import EMPTY_DIGEST, FileContent
from pants.engine.process import Process
from pants.jvm.classpath import Classpath
from pants.jvm.compile import ClasspathEntry
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.target_types import JvmJdkField
from pants_backend_clojure.deploy_jar import (
    BUILD_SETTINGS_FILE,
    SCRIPT_WARNING,
    ClojureJarRequest,
    _classpath_of_the_build,
    _with_heap_of,
    build_settings,
    jars_in_precedence_order,
)
from pants_backend_clojure.scripts import script_namespaces


def _request(compile_jars: Iterable[str] = (), runtime_jars: Iterable[str] = (), **fields: Any) -> ClojureJarRequest:
    def classpath(jars: Iterable[str]) -> Classpath:
        return Classpath((ClasspathEntry(EMPTY_DIGEST, jars),), CoursierResolveKey("jvm-default", "default.lock", EMPTY_DIGEST))

    defaults = {
        "main_namespace": "my.app.core",
        "aot": True,
        "third_party_jars": frozenset(),
        "clojure_jars": frozenset(),
        "jar_name": "server.jar",
    }
    return ClojureJarRequest(
        compile_classpath=classpath(compile_jars),
        runtime_classpath=classpath(runtime_jars),
        source_digest=EMPTY_DIGEST,
        provided_source_digest=EMPTY_DIGEST,
        jdk=JvmJdkField(None, Address("a")),
        **{**defaults, **fields},
    )


def _settings(*args: Any, **fields: Any) -> str:
    return build_settings(_request(*args, **fields))


def test_build_settings() -> None:
    """What the build script is told, in Clojure's own notation."""
    settings = _settings(direct_linking=True)

    assert ':main-ns "my.app.core"\n' in settings
    assert ':uber-file "__out/server.jar"\n' in settings
    assert ":aot true\n" in settings
    assert ":direct-linking true\n" in settings
    assert ":reproducible false\n" in settings
    assert ':manifest {"Created-By" "Pants Build System"}\n' in settings
    assert f':warning-marker "{SCRIPT_WARNING}"\n' in settings


def test_source_only_jar_says_what_it_is() -> None:
    settings = _settings(
        ["a.jar", "b.jar"],
        ["a.jar", "b.jar"],
        main_namespace="clojure.main",
        aot=False,
        manifest=(("Created-By", "me"),),
        left_out_jars=frozenset({"b.jar"}),
    )

    assert ':left-out-jars ["__jars/b.jar"]' in settings
    assert ':uber-jars ["__jars/a.jar"]' in settings
    assert ':manifest {"Created-By" "me", "X-Source-Only" "true"}' in settings


def _build_script() -> str:
    return "".join(file.content.decode() for file in script_namespaces("pants_deploy_jar") if isinstance(file, FileContent))


def test_build_script_reads_every_setting_that_there_is() -> None:
    script = _build_script()

    assert f'(slurp "{BUILD_SETTINGS_FILE}")' in script
    written = set(re.findall(r"^[{ ](:[a-z-]+) ", _settings(), re.MULTILINE))
    assert len(written) == 12
    assert written == set(re.findall(r"\((:[a-z-]+) settings\)", script))


def test_build_settings_are_data_and_not_code() -> None:
    """A namespace or a file name with a quote or a parenthesis in it stays a string."""
    settings = _settings(
        main_namespace='my.app") (System/exit 1) ("',
        manifest=(("Add-Opens", 'a "b"'), ("X", "y")),
    )

    assert r""":main-ns "my.app\") (System/exit 1) (\"" """.strip() in settings
    assert r""":manifest {"Created-By" "Pants Build System", "Add-Opens" "a \"b\"", "X" "y"}""" in settings


def test_build_script_is_told_the_jars_and_their_order() -> None:
    """It does not list a directory to find them. Those to package are in the order of the compile classpath.

    A JAR that is only on that classpath is left out if it is first-party. A library, `unlinked` here, is not: kept code
    can need it by a link that the lockfile lacks, and what was compiled from it is then all that the jar has of it.
    """
    settings = _settings(
        compile_jars=["lib-z.jar", "unlinked.jar", "left-out.jar", "own.jar", "a.clj", "lib-a.jar", "own-provided.jar"],
        runtime_jars=["lib-a.jar", "own.jar", "a.clj", "left-out.jar", "lib-z.jar"],
        third_party_jars=frozenset({"lib-z.jar", "lib-a.jar", "unlinked.jar", "left-out.jar"}),
        left_out_jars=frozenset({"left-out.jar"}),
    )

    assert ':uber-jars ["__jars/own.jar" "__jars/lib-z.jar" "__jars/lib-a.jar"]' in settings
    assert ':left-out-jars ["__jars/own-provided.jar" "__jars/left-out.jar"]' in settings
    assert ":own-jars-count 1" in settings


def test_jars_in_precedence_order_puts_first_party_jars_before_third_party_ones() -> None:
    classpath = ["lib_b_1.0.jar", "myapp/core.clj", "src.myapp.res.resources.jar", "lib_a_1.0.jar", "src.java.javac.jar", "lib_b_1.0.jar"]

    ordered = jars_in_precedence_order(classpath, third_party_jars={"lib_a_1.0.jar", "lib_b_1.0.jar"})

    # First-party before third-party; within each, the order they came in; loose files and
    # repeats dropped.
    assert ordered == ("src.myapp.res.resources.jar", "src.java.javac.jar", "lib_b_1.0.jar", "lib_a_1.0.jar")


def test_classpath_that_compiles_is_that_of_the_application_with_its_code_first() -> None:
    request = _request(["lib.jar", "clojure.jar", "own.jar"], third_party_jars=frozenset({"lib.jar", "clojure.jar"}))

    assert _classpath_of_the_build(request) == (
        "__scripts",
        "classes",
        "provided-classes",
        "src",
        "provided-src",
        "__jars/own.jar",
        "__jars/lib.jar",
        "__jars/clojure.jar",
    )


def test_source_only_jar_is_written_with_clojure_alone_on_the_classpath() -> None:
    """With everything if the resolve has a fork of Clojure, whose name says nothing."""

    def classpath(clojure_jars: set[str]) -> tuple[str, ...]:
        return _classpath_of_the_build(_request((), ["lib.jar", "clojure.jar"], aot=False, clojure_jars=frozenset(clojure_jars)))

    assert classpath({"clojure.jar"}) == ("__scripts", "__jars/clojure.jar")
    assert classpath(set()) == ("__scripts", "__jars/lib.jar", "__jars/clojure.jar")


def test_heap_is_the_one_that_was_asked_for_or_the_jvms_own() -> None:
    process = Process(["java", "-Xmx512m", "-Da=b", "clojure.main"], description="")

    assert _with_heap_of(process, ["-Dc=d", "-Xmx4g"]).argv == ("java", "-Xmx4g", "-Da=b", "clojure.main")
    assert _with_heap_of(process, ["-Dc=d"]).argv == ("java", "-Da=b", "clojure.main")
