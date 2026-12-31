"""Tests of what `generate-deps-edn` writes: the dependencies, the repositories, and the EDN itself.

Each claim about what the Clojure CLI makes of a deps.edn was tried with the Clojure CLI
(1.12.0.1530) before it was written down here; the last test has Clojure read a generated file.
"""

from __future__ import annotations

from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.engine.fs import FileDigest
from pants.jvm.resolve.coordinate import Coordinate, Coordinates
from pants.jvm.resolve.coursier_fetch import CoursierLockfileEntry
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.goals.generate_deps import (
    GENERATED_HEADER,
    DeclaredArtifact,
    DepsEdn,
    deps_of_resolve,
    format_deps_edn,
    lib_symbol,
    mvn_repos,
)
from pants_backend_clojure.utils.edn import edn_string
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    deploy_jar_rule_runner,
    package_deploy_jar,
    run_built_jar,
)


def _entry(coordinate: str, *, remote_url: str | None = None, pants_address: str | None = None) -> CoursierLockfileEntry:
    coord = Coordinate.from_coord_str(coordinate)
    return CoursierLockfileEntry(
        coord=coord,
        file_name=f"{coord.group}_{coord.artifact}_{coord.version}.jar",
        direct_dependencies=Coordinates(),
        dependencies=Coordinates(),
        file_digest=FileDigest("0" * 64, 0),
        remote_url=remote_url,
        pants_address=pants_address,
    )


# -----------------------------------------------------------------------------------------------
# EDN
# -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, written",
    [
        ("src", '"src"'),
        ('say "hello"', '"say \\"hello\\""'),
        ("back\\slash", '"back\\\\slash"'),
        ("two\nlines\tand a tab", '"two\\nlines\\tand a tab"'),
        ("café ☕", '"café ☕"'),
    ],
)
def test_edn_string(text: str, written: str) -> None:
    assert edn_string(text) == written


@pytest.mark.parametrize(
    "group, artifact, classifier, symbol",
    [
        ("org.clojure", "clojure", None, "org.clojure/clojure"),
        ("com.google.errorprone", "error_prone_annotations", None, "com.google.errorprone/error_prone_annotations"),
        ("org.lwjgl", "lwjgl", "natives-linux", "org.lwjgl/lwjgl$natives-linux"),
        ("cheshire", "cheshire", None, "cheshire/cheshire"),
        # Maven allows these names and EDN does not: the Clojure CLI stops at "Invalid token".
        ("org.webjars.npm", "3d-force-graph", None, None),
        ("7zip", "sevenzip", None, None),
        ("org.example", "-1st", None, None),
        ("org example", "thing", None, None),
    ],
)
def test_lib_symbol(group: str, artifact: str, classifier: str | None, symbol: str | None) -> None:
    assert lib_symbol(group, artifact, classifier) == symbol


# -----------------------------------------------------------------------------------------------
# :deps
# -----------------------------------------------------------------------------------------------

_LOCKFILE = [
    _entry("cheshire:cheshire:5.13.0"),
    _entry("com.fasterxml.jackson.core:jackson-core:2.17.0"),
    _entry("com.fasterxml.jackson.dataformat:jackson-dataformat-cbor:2.17.0"),
    _entry("org.clojure:clojure:1.12.3"),
    _entry("org.clojure:spec.alpha:0.5.238"),
]


def test_dependencies_are_the_declared_artifacts_at_the_versions_of_the_lockfile() -> None:
    """What the declared artifacts bring is in the lockfile, and is not written.

    Written, each as a dependency of its own, it would bring back what a library's POM leaves
    out of its dependencies: jackson-dataformat-cbor, named at the top, comes with the
    jackson-databind that cheshire excludes from it.
    """
    declared = {("cheshire", "cheshire"): DeclaredArtifact(), ("org.clojure", "clojure"): DeclaredArtifact()}

    deps, warnings = deps_of_resolve(_LOCKFILE, declared, "")

    assert deps == {"cheshire/cheshire": '{:mvn/version "5.13.0"}', "org.clojure/clojure": '{:mvn/version "1.12.3"}'}
    assert warnings == []


def test_no_dependency_has_the_exclusion_that_excludes_nothing() -> None:
    """`:exclusions [*/*]` was on every dependency. tools.deps looks an exclusion up by name, and nothing is named `*/*`."""
    deps, _ = deps_of_resolve(_LOCKFILE, {("org.clojure", "clojure"): DeclaredArtifact()}, "")

    assert "*/*" not in "".join(deps.values())


def test_exclusions_of_a_jvm_artifact_are_exclusions_of_the_dependency() -> None:
    declared = {
        ("cheshire", "cheshire"): DeclaredArtifact(
            exclusions=(("tigris", "tigris"), ("com.fasterxml.jackson.core", "jackson-core"), ("org.slf4j", None))
        )
    }

    deps, warnings = deps_of_resolve(_LOCKFILE, declared, "")

    assert deps == {"cheshire/cheshire": '{:mvn/version "5.13.0" :exclusions [com.fasterxml.jackson.core/jackson-core tigris/tigris]}'}
    # A whole group cannot be left out in deps.edn, and the user is told that it was not.
    [warning] = warnings
    assert "cheshire:cheshire excludes every artifact of the group `org.slf4j`" in warning


def test_jar_of_the_repository_is_a_local_root_from_where_the_file_is_written() -> None:
    lockfile = [_entry("com.acme:vendored:1.0", pants_address="3rdparty/jvm:vendored")]
    declared = {("com.acme", "vendored"): DeclaredArtifact(jar="3rdparty/jvm/lib/vendored 1.0.jar")}

    assert deps_of_resolve(lockfile, declared, "")[0] == {"com.acme/vendored": '{:local/root "3rdparty/jvm/lib/vendored 1.0.jar"}'}
    assert deps_of_resolve(lockfile, declared, "ide/clojure")[0] == {
        "com.acme/vendored": '{:local/root "../../3rdparty/jvm/lib/vendored 1.0.jar"}'
    }


@pytest.mark.parametrize(
    "lockfile, declared, said",
    [
        pytest.param(
            [_entry("com.acme:by-url:1.0", remote_url="https://deploy:s3cr3t@example.com/by-url.jar")],
            {("com.acme", "by-url"): DeclaredArtifact(url="https://deploy:s3cr3t@example.com/by-url.jar")},
            # The user and password of the URL are not in the message.
            "com.acme:by-url is left out: it is fetched from a URL (https://example.com/by-url.jar)",
            id="an artifact fetched from a URL",
        ),
        pytest.param(
            [_entry("org.webjars.npm:3d-force-graph:1.70.5")],
            {("org.webjars.npm", "3d-force-graph"): DeclaredArtifact()},
            "org.webjars.npm:3d-force-graph is left out: `org.webjars.npm/3d-force-graph` is not a name deps.edn can hold",
            id="an artifact id that is not a symbol",
        ),
        pytest.param(
            [],
            {("com.acme", "new"): DeclaredArtifact()},
            "com.acme:new is left out: the lockfile of the resolve does not have it",
            id="an artifact the lockfile does not have yet",
        ),
    ],
)
def test_what_cannot_be_written_is_left_out_and_said(
    lockfile: list[CoursierLockfileEntry], declared: dict[tuple[str, str], DeclaredArtifact], said: str
) -> None:
    """One dependency the Clojure CLI cannot read makes the whole file unreadable to it, so it is not written."""
    deps, warnings = deps_of_resolve(
        [*lockfile, _entry("org.clojure:clojure:1.12.3")], {**declared, ("org.clojure", "clojure"): DeclaredArtifact()}, ""
    )

    assert deps == {"org.clojure/clojure": '{:mvn/version "1.12.3"}'}
    [warning] = warnings
    assert warning.startswith(said)


def test_exclusion_that_cannot_be_written_is_said() -> None:
    declared = {("cheshire", "cheshire"): DeclaredArtifact(exclusions=(("org.webjars.npm", "3d-force-graph"),))}

    deps, warnings = deps_of_resolve(_LOCKFILE, declared, "")

    assert deps == {"cheshire/cheshire": '{:mvn/version "5.13.0"}'}
    [warning] = warnings
    assert warning.startswith("cheshire:cheshire excludes org.webjars.npm:3d-force-graph, which is not a name deps.edn can hold")


# -----------------------------------------------------------------------------------------------
# :mvn/repos
# -----------------------------------------------------------------------------------------------


def test_repositories_are_named_after_their_hosts() -> None:
    repos, had_credentials = mvn_repos(
        [
            "https://repo.clojars.org/",
            "https://maven-central.storage-download.googleapis.com/maven2",
            "https://repo1.maven.org/maven2",
            "https://nexus.example.com:8443/repository/releases",
            "https://[::1]:8081/Mixed/Case",
        ]
    )

    # Each URL is written as it was given.
    assert repos == {
        "clojars": "https://repo.clojars.org/",
        "central": "https://maven-central.storage-download.googleapis.com/maven2",
        "central-1": "https://repo1.maven.org/maven2",
        "nexus-example-com-8443": "https://nexus.example.com:8443/repository/releases",
        "1-8081": "https://[::1]:8081/Mixed/Case",
    }
    assert had_credentials is False


def test_credentials_in_a_repository_url_are_not_written() -> None:
    """They used to be written twice: in the URL, and in the name made from it."""
    repos, had_credentials = mvn_repos(["https://deploy:s3cr3t@nexus.example.com/repository/releases?x=1", "https://token@[::1]:8081/r"])

    assert repos == {"nexus-example-com": "https://nexus.example.com/repository/releases?x=1", "1-8081": "https://[::1]:8081/r"}
    assert had_credentials is True
    content = format_deps_edn(DepsEdn("r", "pants generate-deps-edn --resolve=r", (), (), {}, repos, "1.4.0", "0.1.4"))
    assert "s3cr3t" not in content
    assert "token" not in content


# -----------------------------------------------------------------------------------------------
# The file
# -----------------------------------------------------------------------------------------------


def test_the_file() -> None:
    content = format_deps_edn(
        DepsEdn(
            resolve="java17",
            regenerate="pants generate-deps-edn --resolve=java17 --output-path=ide/java17/deps.edn",
            paths=("projects/a/resources", "projects/a/src"),
            test_paths=("projects/a/test",),
            deps={"org.clojure/clojure": '{:mvn/version "1.12.3"}', "cheshire/cheshire": '{:mvn/version "5.13.0"}'},
            repos={"clojars": "https://repo.clojars.org/"},
            nrepl_version="1.4.0",
            rebel_version="0.1.4",
        )
    )

    # The first line is how the file is known for a generated one, and has the command that wrote it.
    assert content.startswith(f"{GENERATED_HEADER} (pants generate-deps-edn --resolve=java17 --output-path=ide/java17/deps.edn)\n")
    assert "This is not a lockfile" in content
    body = content[content.index("{:paths") :]
    assert body == dedent(
        """\
        {:paths ["projects/a/resources"
                 "projects/a/src"]

         :deps {cheshire/cheshire {:mvn/version "5.13.0"}
                org.clojure/clojure {:mvn/version "1.12.3"}}

         :mvn/repos {"clojars" {:url "https://repo.clojars.org/"}}

         :aliases {:test {:extra-paths ["projects/a/test"]}
                   ;; clj -M:nrepl starts an nREPL server and writes .nrepl-port
                   :nrepl {:extra-deps {nrepl/nrepl {:mvn/version "1.4.0"}}
                           :main-opts ["-m" "nrepl.cmdline"]}
                   ;; clj -M:rebel starts a Rebel Readline REPL
                   :rebel {:extra-deps {com.bhauman/rebel-readline {:mvn/version "0.1.4"}}
                           :main-opts ["-m" "rebel-readline.main"]}}}
        """
    )


def test_the_file_with_nothing_in_it() -> None:
    content = format_deps_edn(DepsEdn("jvm-default", "pants generate-deps-edn --resolve=jvm-default", (), (), {}, {}, "1.4.0", "0.1.4"))

    assert "{:paths []\n\n :deps {}\n\n :aliases {:test {:extra-paths []}" in content
    assert ":mvn/repos" not in content


def test_clojure_reads_the_file_whatever_is_in_the_strings() -> None:
    """A deps.edn with every awkward thing a string can hold, read back by `clojure.edn`.

    The strings come from directory names, from `[coursier].repos` and from options. They were
    once written between quotes as they were, and one `"` in any of them made a file that
    nothing could read.
    """
    awkward = 'we"ird\\ dir'
    content = format_deps_edn(
        DepsEdn(
            resolve="jvm-default",
            regenerate="pants generate-deps-edn --resolve=jvm-default",
            paths=(awkward, "src"),
            test_paths=("te st",),
            deps={"com.acme/vendored": f"{{:local/root {edn_string(awkward + '/a.jar')}}}"},
            repos={'odd "name"': 'https://example.com/a"b\\c'},
            nrepl_version='1.4.0"',
            rebel_version="0.1.4",
        )
    )
    rule_runner: RuleRunner = deploy_jar_rule_runner()
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "src/reader/BUILD": 'clojure_sources(name="lib")\nclojure_deploy_jar(name="jar", dependencies=[":lib"], main="reader.core")\n',
            "src/reader/core.clj": dedent(
                """\
                (ns reader.core
                  (:require [clojure.edn :as edn])
                  (:gen-class))

                (defn -main [file]
                  (let [deps (edn/read-string (slurp file))]
                    (doseq [value [(:paths deps)
                                   (get-in deps [:aliases :test :extra-paths])
                                   (get-in deps [:deps 'com.acme/vendored :local/root])
                                   (:mvn/repos deps)
                                   (get-in deps [:aliases :nrepl :extra-deps 'nrepl/nrepl :mvn/version])
                                   (get-in deps [:aliases :rebel :main-opts])]]
                      (println (pr-str value)))))
                """
            ),
        }
    )
    built = package_deploy_jar(rule_runner, Address("src/reader", target_name="jar"))

    result = run_built_jar(rule_runner, built, ["reader.core", "provided/deps.edn"], {"deps.edn": content})

    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().splitlines() == [
        '["we\\"ird\\\\ dir" "src"]',
        '["te st"]',
        '"we\\"ird\\\\ dir/a.jar"',
        '{"odd \\"name\\"" {:url "https://example.com/a\\"b\\\\c"}}',
        '"1.4.0\\""',
        '["-m" "rebel-readline.main"]',
    ]
