"""What the build script of a deploy jar is told. That it makes the right jar is tested with the `package` goal."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from pants.build_graph.address import Address
from pants.engine.fs import EMPTY_DIGEST, FileContent
from pants.jvm.classpath import Classpath
from pants.jvm.compile import ClasspathEntry
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.target_types import JvmJdkField
from pants_backend_clojure.scripts import read_script, script_namespaces
from pants_backend_clojure.tools_build_uberjar import (
    AOT_ENTRY,
    AOT_ENTRY_DIRECTORY,
    AOT_NAMESPACES_FILE,
    BUILD_SETTINGS_FILE,
    SCRIPT_WARNING,
    ToolsBuildUberjarRequest,
    build_settings,
    jars_in_precedence_order,
)
from pants_backend_clojure.utils.namespace_parser import munge_namespace


def _settings(
    compile_jars: Iterable[str] = (),
    runtime_jars: Iterable[str] = (),
    compile_jvm_options: tuple[str, ...] = (),
    **fields: Any,
) -> str:
    def classpath(jars: Iterable[str]) -> Classpath:
        return Classpath((ClasspathEntry(EMPTY_DIGEST, jars),), CoursierResolveKey("jvm-default", "default.lock", EMPTY_DIGEST))

    defaults = {"main_namespace": "my.app.core", "aot": True, "third_party_jars": frozenset(), "jar_name": "server.jar"}
    request = ToolsBuildUberjarRequest(
        compile_classpath=classpath(compile_jars),
        runtime_classpath=classpath(runtime_jars),
        source_digest=EMPTY_DIGEST,
        provided_source_digest=EMPTY_DIGEST,
        jdk=JvmJdkField(None, Address("a")),
        **{**defaults, **fields},
    )
    return build_settings(request, compile_jvm_options)


def test_build_settings() -> None:
    """What the build script is told, in Clojure's own notation."""
    settings = _settings(direct_linking=True)

    assert ':main-ns "my.app.core"\n' in settings
    assert ':uber-file "__out/server.jar"\n' in settings
    assert ":aot true\n" in settings
    assert ":direct-linking true\n" in settings
    assert ":reproducible false\n" in settings
    assert ":manifest {}\n" in settings
    assert f':warning-marker "{SCRIPT_WARNING}"\n' in settings


def test_source_only_jar_compiles_against_nothing_and_says_what_it_is() -> None:
    settings = _settings(
        ["a.jar", "b.jar"],
        ["a.jar", "b.jar"],
        main_namespace="clojure.main",
        aot=False,
        manifest=(("Created-By", "me"),),
        left_out_jars=frozenset({"b.jar"}),
    )

    assert ":compile-jars []" in settings
    assert ":left-out-jars []" in settings
    assert ':uber-jars ["uber-libs/a.jar"]' in settings
    assert ':manifest {"Created-By" "me", "X-Source-Only" "true"}' in settings


def _build_script() -> str:
    return "".join(file.content.decode() for file in script_namespaces("deploy_jar") if isinstance(file, FileContent))


def test_build_script_reads_every_setting_that_there_is() -> None:
    script = _build_script()

    assert f'(slurp "{BUILD_SETTINGS_FILE}")' in script
    written = set(re.findall(r"^[{ ](:[a-z-]+) ", _settings(), re.MULTILINE))
    assert len(written) == 15
    destructured = [f":{name}" for names in re.findall(r"\{:keys \[(.+?)\]\} settings", script) for name in names.split()]
    assert written == {*re.findall(r"\((:[a-z-]+) settings\)", script), *destructured}


def test_scripts_have_the_names_that_python_has() -> None:
    """Each of these is written in Python and in Clojure."""
    build = _build_script()

    assert f'(io/file "{AOT_NAMESPACES_FILE}")' in build
    assert f'["{AOT_ENTRY_DIRECTORY}"]' in build
    assert f"'{AOT_ENTRY})" in build
    assert f'(resource-path "{AOT_ENTRY}")' in build
    entry = read_script(f"{munge_namespace(AOT_ENTRY)}.clj").decode()
    assert f"(ns {AOT_ENTRY})" in entry
    assert f'(slurp "{AOT_NAMESPACES_FILE}")' in entry


def test_build_settings_are_data_and_not_code() -> None:
    """A namespace or a file name with a quote or a parenthesis in it stays a string."""
    settings = _settings(
        main_namespace='my.app") (System/exit 1) ("',
        compile_jvm_options=('-Dgreeting="hello there"',),
        manifest=(("Add-Opens", 'a "b"'), ("X", "y")),
    )

    assert r""":main-ns "my.app\") (System/exit 1) (\"" """.strip() in settings
    assert r""":compile-jvm-options ["-Dgreeting=\"hello there\""]""" in settings
    assert r""":manifest {"Add-Opens" "a \"b\"", "X" "y"}""" in settings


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

    assert (
        ":compile-jars ["
        + " ".join(f'"compile-libs/{jar}.jar"' for jar in ("own", "own-provided", "lib-z", "unlinked", "left-out", "lib-a"))
        in settings
    )
    assert ':uber-jars ["uber-libs/own.jar" "uber-libs/lib-z.jar" "uber-libs/lib-a.jar"]' in settings
    assert ':left-out-jars ["compile-libs/own-provided.jar" "compile-libs/left-out.jar"]' in settings
    assert ":own-jars-count 1" in settings
    assert "listFiles" not in _build_script()


def test_jars_in_precedence_order_puts_first_party_jars_before_third_party_ones() -> None:
    classpath = ["lib_b_1.0.jar", "myapp/core.clj", "src.myapp.res.resources.jar", "lib_a_1.0.jar", "src.java.javac.jar", "lib_b_1.0.jar"]

    ordered = jars_in_precedence_order(classpath, third_party_jars={"lib_a_1.0.jar", "lib_b_1.0.jar"})

    # First-party before third-party; within each, the order they came in; loose files and
    # repeats dropped.
    assert ordered == ("src.myapp.res.resources.jar", "src.java.javac.jar", "lib_b_1.0.jar", "lib_a_1.0.jar")
