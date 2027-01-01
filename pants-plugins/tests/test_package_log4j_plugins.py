"""End-to-end tests for the lists of Log4j plugins that several JARs of a deploy jar have.

Each JAR with plugins for Log4j 2 lists them in a binary file at one and the same path. In a
deploy jar there is one file, which has to list the plugins of them all.
"""

from __future__ import annotations

import io
import logging
import struct
import zipfile
from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.testutil.rule_runner import RuleRunner
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    deploy_jar_rule_runner,
    local_jar_artifacts,
    open_built_jar,
    package_deploy_jar,
)

_PATH = "META-INF/org/apache/logging/log4j/core/config/plugins/Log4j2Plugins.dat"

# Category -> key -> class name, plugin name, printable, defer children
_Plugins = dict[str, dict[str, tuple[str, str, bool, bool]]]

_CORE: _Plugins = {
    "core": {
        "patternlayout": ("org.example.PatternLayout", "PatternLayout", True, False),
        "properties": ("org.example.Properties", "properties", False, True),
    },
    "lookup": {"env": ("org.example.EnvLookup", "env", False, False)},
}
_TEMPLATE: _Plugins = {
    "core": {
        "jsontemplatelayout": ("org.example.JsonTemplateLayout", "JsonTemplateLayout", True, False),
        "patternlayout": ("org.example.OtherPatternLayout", "PatternLayout", False, False),
    },
    # Java writes text here with a two-byte length, and this is more than one byte a letter.
    "jsontemplateresolverfactory": {"événement": ("org.example.EventResolver", "Événement", False, False)},
}


def _text(value: str) -> bytes:
    encoded = value.encode()  # The same as Java's modified UTF-8 for the characters used here.
    return struct.pack(">H", len(encoded)) + encoded


def _write(plugins: _Plugins) -> bytes:
    """In alphabetical order, as the jar has them."""
    out = struct.pack(">i", len(plugins))
    for category, entries in sorted(plugins.items()):
        out += _text(category) + struct.pack(">i", len(entries))
        for key, (class_name, name, printable, defer) in sorted(entries.items()):
            out += _text(key) + _text(class_name) + _text(name) + struct.pack(">??", printable, defer)
    return out


def _jar(content: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as jar:
        jar.writestr(_PATH, content)
    return out.getvalue()


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner()


def _packaged(rule_runner: RuleRunner, *lists: bytes, main: str = "clojure.main") -> bytes:
    """The list of plugins in a deploy jar whose libraries have these, in order of precedence."""
    names = [f"plugins{index}" for index in range(len(lists))]
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            **local_jar_artifacts(
                {name: _jar(content) for name, content in zip(names, lists, strict=True)},
                resolve="java17",
                directory="3rdparty/local",
                lockfile="locks/jvm/java17.lock.jsonc",
                extra_lockfile=CLOJURE_LOCKFILE,
            ),
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n(defn -main [& _])\n",
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies={[f"3rdparty/local:{name}" for name in names]!r})
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"])
                """
            ),
        }
    )
    built = package_deploy_jar(rule_runner, Address("src/myapp", target_name="jar"))
    with open_built_jar(rule_runner, built) as jar:
        assert jar.namelist().count(_PATH) == 1
        return jar.read(_PATH)


@pytest.mark.parametrize("main", ["clojure.main", "myapp.core"], ids=["source_only", "compiled"])
def test_plugins_of_all_jars_are_listed(rule_runner: RuleRunner, main: str) -> None:
    third: _Plugins = {"lookup": {"k8s": ("org.example.K8s", "k8s", False, False)}}

    listed = _packaged(rule_runner, _write(_CORE), _write(_TEMPLATE), _write(third), main=main)

    # Of a plugin that two list, the first is kept: what Log4j does when it reads several files.
    assert listed == _write(
        {
            "core": {**_CORE["core"], "jsontemplatelayout": _TEMPLATE["core"]["jsontemplatelayout"]},
            "lookup": {**_CORE["lookup"], **third["lookup"]},
            "jsontemplateresolverfactory": _TEMPLATE["jsontemplateresolverfactory"],
        }
    )


def test_list_of_a_single_jar_is_left_as_it_is(rule_runner: RuleRunner) -> None:
    assert _packaged(rule_runner, _write(_CORE)) == _write(_CORE)


@pytest.mark.parametrize("position", [0, 1, 2])
def test_list_that_cannot_be_read_is_left_out(rule_runner: RuleRunner, caplog, position: int) -> None:
    lists = [_write(_CORE), _write(_TEMPLATE)]
    lists.insert(position, _write({"lost": {"lost": ("org.example.Lost", "lost", False, False)}})[:-5])

    listed = _packaged(rule_runner, *lists)

    assert b"jsontemplatelayout" in listed
    assert b"properties" in listed
    assert b"lost" not in listed
    [warning] = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert f"`{_PATH}`, and the one in __jars/com.example_plugins{position}_1.0.jar cannot be read" in warning
