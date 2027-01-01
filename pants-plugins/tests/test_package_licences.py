"""End-to-end tests for the licence and notice files of dependencies in a deploy jar.

A deploy jar redistributes its dependencies, and most licences ask that their text go along.
The files are called `LICENSE`, `NOTICE` and the like, at the root of a JAR or under
`META-INF`, and several dependencies have one at the same path: they are merged.
"""

from __future__ import annotations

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

_JAR = Address("src/myapp", target_name="jar")
_MODES = pytest.mark.parametrize("main", ["clojure.main", "myapp.core"], ids=["source_only", "compiled"])


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner()


def _package(rule_runner: RuleRunner, jars: dict[str, dict[str, str]], main: str) -> dict[str, str]:
    """Package an application with the libraries `jars`. The jar's licence-like entries, by path."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            **local_jar_artifacts(
                jars,
                resolve="java17",
                directory="3rdparty/local",
                lockfile="locks/jvm/java17.lock.jsonc",
                extra_lockfile=CLOJURE_LOCKFILE,
            ),
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies={[f"3rdparty/local:{name}" for name in jars]!r})
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n\n(defn -main [& args])\n",
        }
    )
    built = package_deploy_jar(rule_runner, _JAR)
    with open_built_jar(rule_runner, built) as jar:
        return {
            name: jar.read(name).decode()
            for name in jar.namelist()
            if not name.endswith("/") and any(word in name.lower() for word in ("license", "notice", "copyright", "copying"))
        }


@_MODES
def test_licence_files_with_bare_names_are_kept_and_merged(rule_runner: RuleRunner, main: str) -> None:
    """`LICENSE` and `META-INF/LICENSE`, with no extension, are how most libraries name theirs."""
    found = _package(
        rule_runner,
        {
            "apache-one": {"one/a.txt": "", "META-INF/LICENSE": "Apache License, as one has it\n", "LICENSE": "Shared root licence\n"},
            "apache-two": {"two/a.txt": "", "META-INF/LICENSE": "Apache License, as two has it\n", "LICENSE": "Shared root licence\n"},
            "mit": {"mit/a.txt": "", "META-INF/NOTICE": "Notice of the MIT library\n"},
        },
        main,
    )

    # Each text once: different texts one after the other, the same text not repeated.
    assert found["META-INF/LICENSE"].split("\n\n") == ["Apache License, as one has it", "Apache License, as two has it\n"]
    assert found["LICENSE"] == "Shared root licence\n"
    assert found["META-INF/NOTICE"] == "Notice of the MIT library\n"


@_MODES
def test_files_and_directories_of_one_name_all_get_into_the_jar(rule_runner: RuleRunner, main: str) -> None:
    """A file `META-INF/LICENSE` in one library, a directory `META-INF/license/` in another, and a file `META-INF/license` in a third."""
    found = _package(
        rule_runner,
        {
            "file": {"file/a.txt": "", "META-INF/LICENSE": "Licence text of file\n"},
            "directory": {"dir/a.txt": "", "META-INF/license/NOTICE.harmony.txt": "Harmony notice\n", "COPYING/a": "", "license": "b"},
            "lower": {"lower/a.txt": "", "META-INF/license": "Licence text of lower\n", "COPYING": "Copying text of lower\n"},
        },
        main,
    )

    assert found == {
        "META-INF/LICENSE": "Licence text of file\n",
        "META-INF/license": "Licence text of lower\n",
        "META-INF/license/NOTICE.harmony.txt": "Harmony notice\n",
        "COPYING": "Copying text of lower\n",
        "COPYING/a": "",
        "license": "b",
    }
