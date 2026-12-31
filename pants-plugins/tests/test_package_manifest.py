"""Tests for the `manifest` field of `clojure_deploy_jar`."""

from __future__ import annotations

from email.parser import Parser

import pytest
from pants.build_graph.address import Address
from pants.engine.target import InvalidFieldException, InvalidFieldTypeException
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.target_types import ClojureManifestField
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    deploy_jar_rule_runner,
    open_built_jar,
    package_deploy_jar,
    set_deploy_jar_options,
)

_ADDRESS = Address("src/myapp", target_name="jar")


def _manifest(rule_runner: RuleRunner, manifest: dict[str, str], *, main: str = "myapp.core") -> dict[str, str]:
    """The main section of the manifest of a deploy jar with this `manifest`."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n(defn -main [& _])\n",
            "src/myapp/BUILD": (
                f'clojure_source(name="core", source="core.clj")\n'
                f'clojure_deploy_jar(name="jar", main={main!r}, manifest={manifest!r}, dependencies=[":core"])\n'
            ),
        }
    )
    built = package_deploy_jar(rule_runner, _ADDRESS)
    with open_built_jar(rule_runner, built) as jar:
        text = jar.read("META-INF/MANIFEST.MF").decode()
    # A line of a manifest has at most 72 bytes; a longer one goes on after a line break and a space.
    return dict(Parser().parsestr(text.replace("\r\n ", "").strip()).items())


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner()


@pytest.mark.parametrize(
    ("main", "of_the_build"),
    [("myapp.core", {"Main-Class": "myapp.core"}), ("clojure.main", {"Main-Class": "clojure.main", "X-Source-Only": "true"})],
    ids=["compiled", "source_only"],
)
@pytest.mark.parametrize("reproducible", [False, True])
def test_attributes_are_in_the_jar(rule_runner: RuleRunner, main: str, of_the_build: dict[str, str], reproducible: bool) -> None:
    set_deploy_jar_options(rule_runner, [f"--jvm-reproducible-jars={reproducible}"])
    asked_for = {
        "Add-Opens": "java.base/java.nio java.base/java.lang",
        "Implementation-Title": 'My "app" \\ Crème',
        "X-Long": " ".join(f"word{index}" for index in range(100)),
    }

    manifest = _manifest(rule_runner, asked_for, main=main)

    assert manifest.items() >= {**asked_for, **of_the_build, "Manifest-Version": "1.0"}.items()


@pytest.mark.parametrize("main", ["myapp.core", "clojure.main"])
def test_attribute_that_the_build_has_a_default_for(rule_runner: RuleRunner, main: str) -> None:
    """Whatever the case it is written in: a manifest has one value for a name."""
    manifest = _manifest(
        rule_runner, {"created-by": "Me", "Multi-release": "true", "X-A": "1", "X-B": "2", "X-C": "3", "X-D": "4"}, main=main
    )

    assert manifest["Created-By"] == "Me"
    assert manifest["Multi-Release"] == "true"


@pytest.mark.parametrize(
    ("manifest", "problem"),
    [
        ({"Main-Class": "a.b"}, "cannot set `Main-Class`. The class that starts the JAR comes from the `:gen-class`"),
        ({"main-class": "a.b"}, "cannot set `main-class`"),
        ({"Manifest-Version": "2.0"}, "cannot set `Manifest-Version`"),
        ({"X-Source-Only": "true"}, "cannot set `X-Source-Only`"),
        ({"Add-Opens": "a", "add-opens": "b"}, "has both `Add-Opens` and `add-opens`"),
        ({"Add Opens": "a"}, "has the name 'Add Opens'"),
        ({"": "a"}, "has the name ''"),
        ({"X" * 71: "a"}, "has the name 'XXX"),
        ({"X-A": "one\ntwo"}, r"has the value 'one\ntwo' for `X-A`"),
        ({"X-A": " "}, "has the value ' ' for `X-A`"),
    ],
)
def test_attributes_that_are_refused(manifest: dict[str, str], problem: str) -> None:
    with pytest.raises(InvalidFieldException) as raised:
        ClojureManifestField(manifest, _ADDRESS)
    assert problem in str(raised.value)
    assert "`manifest` field of the target src/myapp:jar" in str(raised.value)


def test_value_that_is_no_text() -> None:
    with pytest.raises(InvalidFieldTypeException):
        ClojureManifestField({"X-A": 1}, _ADDRESS)  # type: ignore[dict-item]


def test_no_attributes() -> None:
    assert ClojureManifestField(None, _ADDRESS).value is None
