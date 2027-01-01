"""Tests of `clojure_git_dep`, with git repositories that are made here. Nothing but Clojure itself is downloaded."""

from __future__ import annotations

import io
import os
import subprocess
import zipfile
from pathlib import Path

import pytest
from pants.core.goals.generate_lockfiles import GenerateLockfilesGoal
from pants.core.goals.generate_lockfiles import rules as generate_lockfiles_rules
from pants.engine.addresses import Address, Addresses
from pants.engine.fs import FileDigest, PathGlobs, Paths
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.engine.target import Dependencies, DependenciesRequest, InvalidFieldException
from pants.jvm.classpath import Classpath
from pants.jvm.resolve.coordinate import Coordinate, Coordinates
from pants.jvm.resolve.coursier_fetch import CoursierLockfileEntry
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, GoalRuleResult, RuleRunner
from pants_backend_clojure.dependency_inference import rules as dependency_inference_rules
from pants_backend_clojure.git_dependencies import (
    GitDepsRootField,
    GitLibraryError,
    GitLibraryNeeds,
    GitLibraryNeedsRequest,
    GitPathsField,
    GitShaField,
    GitUrlField,
    needs_of_git_libraries,
)
from pants_backend_clojure.goals.fetch_git_deps import (
    _FETCH,
    Commit,
    FetchGitDeps,
    LibraryDepsEdn,
    make_jar,
    missing_dependencies,
    read_library_deps_edn,
)
from pants_backend_clojure.goals.fetch_git_deps import rules as fetch_git_deps_rules
from pants_backend_clojure.goals.generate_deps import GenerateDepsEdn
from pants_backend_clojure.goals.generate_deps import rules as generate_deps_rules
from tests.clojure_test_fixtures import CLOJURE_3RDPARTY_BUILD, CLOJURE_LOCKFILE, clojure_rule_runner, local_jar_artifacts


@pytest.fixture
def rule_runner() -> RuleRunner:
    return clojure_rule_runner(
        *dependency_inference_rules(),
        *fetch_git_deps_rules(),
        *generate_deps_rules(),
        *generate_lockfiles_rules(),
        QueryRule(Addresses, [DependenciesRequest]),
        QueryRule(Classpath, [Addresses]),
        QueryRule(GitLibraryNeeds, [GitLibraryNeedsRequest]),
        QueryRule(Paths, [PathGlobs]),
    )


def _git(repository: Path, *args: str) -> str:
    env = {
        **os.environ,
        **{f"GIT_{who}_{what}": "a@b.c" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")},
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    done = subprocess.run(["git", *args], cwd=repository, env=env, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def _commit(repository: Path, files: dict[str, str]) -> str:
    """Make a commit that has these files and those that were there, and return its id."""
    if not (repository / ".git").exists():
        repository.mkdir()
        _git(repository, "init", "-q", "-b", "main")
    for path, content in files.items():
        file = repository / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)
    _git(repository, "add", "-A")
    _git(repository, "commit", "-q", "-m", "x")
    return _git(repository, "rev-parse", "HEAD")


def _target(repository: Path, sha: str, name: str = "lib", **fields: object) -> str:
    values = {"name": name, "group": "acme", "artifact": name, "git_url": f"file://{repository}", "git_sha": sha, **fields}
    return f"clojure_git_dep({', '.join(f'{key}={value!r}' for key, value in values.items())})\n"


def _run(rule_runner: RuleRunner, goal: type, *args: str) -> GoalRuleResult:
    return rule_runner.run_goal_rule(goal, args=args, env_inherit=PYTHON_BOOTSTRAP_ENV)


def _generate_lockfile(rule_runner: RuleRunner) -> None:
    assert _run(rule_runner, GenerateLockfilesGoal).exit_code == 0
    # Pants takes a moment to notice what a goal wrote. It knows at once what is written like this.
    lockfile = "3rdparty/jvm/default.lock"
    rule_runner.write_files({lockfile: Path(rule_runner.build_root, lockfile).read_text()})


def _jars(rule_runner: RuleRunner, directory: str = "3rdparty/jvm/git") -> dict[str, dict[str, str]]:
    """The JARs that are there, and what is in them."""
    result = {}
    for path in sorted(Path(rule_runner.build_root, directory).glob("*.jar")):
        with zipfile.ZipFile(io.BytesIO(path.read_bytes())) as jar:
            result[path.name] = {name: jar.read(name).decode() for name in jar.namelist() if not name.endswith("/")}
    return result


# -----------------------------------------------------------------------------------------------
# From the commit to the classpath
# -----------------------------------------------------------------------------------------------


def test_replaces_the_released_version(rule_runner: RuleRunner, tmp_path: Path) -> None:
    """Clojure asks for a release of spec.alpha. The resolve then has the one from git, once, and what that needs."""
    sha = _commit(tmp_path / "spec", {"deps.edn": '{:paths ["src"]}', "src/clojure/spec/alpha.clj": "(ns clojure.spec.alpha)\n"})
    needed = _commit(tmp_path / "needed", {"src/needed.clj": "(ns needed)\n"})
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD
            + _target(tmp_path / "spec", sha, "spec.alpha", group="org.clojure", dependencies=[":needed"])
            + _target(tmp_path / "needed", needed, "needed"),
            "src/BUILD": (
                "clojure_source(name='a', source='a.clj')\n"
                "clojure_source(name='b', source='b.clj', dependencies=['3rdparty/jvm:spec.alpha'])\n"
            ),
            "src/a.clj": "(ns a\n  (:require [clojure.spec.alpha]))\n",
            "src/b.clj": "(ns b)\n",
        }
    )

    assert _run(rule_runner, FetchGitDeps, "::").exit_code == 0
    _generate_lockfile(rule_runner)

    for name in ("a", "b"):
        classpath = rule_runner.request(Classpath, [Addresses([Address("src", target_name=name)])])
        # Pants 2.33 lists a JAR twice that is a dependency both directly and by way of another library.
        names = sorted({Path(path).name for path in classpath.args()})
        assert [path for path in names if "spec.alpha" in path and "core" not in path] == [
            f"org.clojure_spec.alpha_999999999999999-git-{sha[:12]}.jar"
        ], names
        assert f"acme_needed_999999999999999-git-{needed[:12]}.jar" in names


def test_needs_with_several_resolves(rule_runner: RuleRunner, tmp_path: Path) -> None:
    """However the BUILD file names the library, or a released one that brings it along."""
    build = CLOJURE_3RDPARTY_BUILD.replace("jvm_artifact(", "jvm_artifact(resolve=parametrize('jvm-default', 'other'),", 1)
    sha = _commit(tmp_path / "spec", {"src/clojure/spec/alpha.clj": "(ns clojure.spec.alpha)\n"})
    needed = _commit(tmp_path / "needed", {"src/needed.clj": "(ns needed)\n"})
    targets = _target(tmp_path / "spec", sha, "spec.alpha", group="org.clojure", dependencies=[":needed"]) + _target(
        tmp_path / "needed", needed, "needed"
    )
    build += targets.replace("clojure_git_dep(", "clojure_git_dep(resolve=parametrize('jvm-default', 'other'), ")
    written = [
        Address("3rdparty/jvm", target_name=name, generated_name=generated, parameters=parameters)
        for name, generated in (("org.clojure_clojure", None), ("spec.alpha", None), ("spec.alpha", "spec.alpha"))
        for parameters in ({}, {"resolve": "jvm-default"})
    ]
    resolves = "--jvm-resolves={'jvm-default': '3rdparty/jvm/default.lock', 'other': '3rdparty/jvm/default.lock'}"
    rule_runner.write_files({"3rdparty/jvm/BUILD": build})
    options = {"global_args": [resolves], "env_inherit": PYTHON_BOOTSTRAP_ENV}
    result = rule_runner.run_goal_rule(FetchGitDeps, args=["::"], **options)  # type: ignore[arg-type]
    assert result.stdout.count("Wrote") == 2
    rule_runner.run_goal_rule(GenerateLockfilesGoal, args=["--resolve=jvm-default"], **options)  # type: ignore[arg-type]
    lockfile = "3rdparty/jvm/default.lock"
    rule_runner.write_files(
        {
            lockfile: Path(rule_runner.build_root, lockfile).read_text(),
            "src/BUILD": "".join(
                f"clojure_source(name='s{number}', source='s{number}.clj', resolve='jvm-default', dependencies=[{one.spec!r}])\n"
                for number, one in enumerate(written)
            ),
            **{f"src/s{number}.clj": f"(ns s{number})\n" for number in range(len(written))},
        }
    )

    for number, one in enumerate(written):
        # Clojure is a dependency of every file, and brings the library along. What is asked for here is the map itself.
        needs = rule_runner.request(GitLibraryNeeds, [GitLibraryNeedsRequest("jvm-default")])
        address = rule_runner.request(Addresses, [DependenciesRequest(_dependencies_field(rule_runner, f"s{number}"))])
        assert "3rdparty/jvm:needed#needed@resolve=jvm-default" in [found.spec for found in address], one
        assert needs.of([one]), one


@pytest.mark.parametrize("missing", ["group", "artifact", "git_url", "git_sha"])
def test_missing_field(rule_runner: RuleRunner, missing: str) -> None:
    fields = {"group": "acme", "artifact": "lib", "git_url": "https://example.com/lib.git", "git_sha": "a" * 40}
    del fields[missing]
    rule_runner.write_files({"3rdparty/jvm/BUILD": f"clojure_git_dep(name='lib', **{fields})\n"})
    with pytest.raises(ExecutionError, match=f"The '{missing}' field in target 3rdparty/jvm:lib must be defined"):
        rule_runner.get_target(Address("3rdparty/jvm", target_name="lib", generated_name="lib"))


def _dependencies_field(rule_runner: RuleRunner, name: str) -> Dependencies:
    return rule_runner.get_target(Address("src", target_name=name))[Dependencies]


def test_pants_sees_the_jars_at_once(rule_runner: RuleRunner, tmp_path: Path) -> None:
    """With its daemon, Pants had looked at the directories before, and could take them to be without JARs for a moment."""
    sha = _commit(tmp_path / "lib", {"src/a.clj": "1"})
    directories = [f"3rdparty/d{number}" for number in range(10)]
    rule_runner.write_files({f"{directory}/BUILD": _target(tmp_path / "lib", sha) for directory in directories})
    unseen = []
    for directory in directories:
        path = f"{directory}/git/acme_lib-{sha[:12]}.jar"
        assert rule_runner.request(Paths, [PathGlobs([path])]).files == ()
        assert _run(rule_runner, FetchGitDeps, f"{directory}::").exit_code == 0
        if rule_runner.request(Paths, [PathGlobs([path])]).files != (path,):
            unseen.append(directory)
    assert unseen == []


def test_missing_jar(rule_runner: RuleRunner, tmp_path: Path) -> None:
    sha = "a" * 40
    rule_runner.write_files({"3rdparty/jvm/BUILD": _target(tmp_path, sha)})

    with pytest.raises(ExecutionError) as error:
        _run(rule_runner, GenerateLockfilesGoal)

    assert f"3rdparty/jvm/git/acme_lib-{sha[:12]}.jar" in str(error.value)
    assert "Run `pants fetch-git-deps 3rdparty/jvm:lib`" in str(error.value)


@pytest.mark.parametrize("goal", [GenerateLockfilesGoal, None])
def test_declared_twice(rule_runner: RuleRunner, tmp_path: Path, goal: type | None) -> None:
    files = local_jar_artifacts({"lib": ["lib.clj"]}, coordinates={"lib": ("acme", "lib")}, extra_lockfile=CLOJURE_LOCKFILE)
    files["3rdparty/jvm/git/BUILD"] = CLOJURE_3RDPARTY_BUILD + _target(tmp_path, "a" * 40)
    rule_runner.write_files({**files, "src/BUILD": "clojure_source(name='a', source='a.clj')", "src/a.clj": "(ns a)\n"})

    def run() -> object:
        return _run(rule_runner, goal) if goal else _dependencies(rule_runner, "a")

    with pytest.raises(ExecutionError, match="More than one target declares acme:lib"):
        run()


def test_lockfile_with_another_version(rule_runner: RuleRunner, tmp_path: Path) -> None:
    """The lockfile was not made again, or a higher version won. The released library must not be used silently."""
    files = local_jar_artifacts({"lib": ["lib.clj"]}, coordinates={"lib": ("acme", "lib")}, extra_lockfile=CLOJURE_LOCKFILE)
    files["3rdparty/jvm/BUILD"] = CLOJURE_3RDPARTY_BUILD + _target(tmp_path, "a" * 40)
    files[f"3rdparty/jvm/git/acme_lib-{'a' * 12}.jar"] = ""
    rule_runner.write_files({**files, "src/BUILD": "clojure_source(name='a', source='a.clj')", "src/a.clj": "(ns a)\n"})

    with pytest.raises(ExecutionError, match="the lockfile 3rdparty/jvm/default.lock has version 1.0 of it"):
        _dependencies(rule_runner, "a")


def _dependencies(rule_runner: RuleRunner, name: str) -> list[str]:
    target = rule_runner.get_target(Address("src", target_name=name))
    return [address.spec for address in rule_runner.request(Addresses, [DependenciesRequest(target[Dependencies])])]


# -----------------------------------------------------------------------------------------------
# What git libraries need
# -----------------------------------------------------------------------------------------------


def _entry(name: str, *dependencies: str) -> CoursierLockfileEntry:
    def coordinate(name: str) -> Coordinate:
        return Coordinate("g", name, "1")

    needed = Coordinates(coordinate(dependency) for dependency in dependencies)
    return CoursierLockfileEntry(coordinate(name), f"{name}.jar", needed, needed, FileDigest("0" * 64, 1))


@pytest.mark.parametrize(
    "locked, written, expected",
    [
        ({}, {}, {}),
        ({}, {"git": ["x"]}, {"git": ["x"]}),
        # A released library that uses the one from git.
        ({"y": ["git"]}, {"git": ["x"]}, {"git": ["x"], "y": ["x"]}),
        # What it needs uses another one.
        ({"x": ["git2"]}, {"git": ["x"], "git2": ["z"]}, {"git": ["x", "z"], "git2": ["z"], "x": ["z"]}),
        # In a circle.
        ({}, {"git": ["git2"], "git2": ["git"]}, {"git": ["git2"], "git2": ["git"]}),
        # A dependency that no target declares.
        ({"y": ["undeclared", "git"]}, {"git": ["x"]}, {"git": ["x"], "y": ["x"]}),
    ],
)
def test_needs(locked: dict[str, list[str]], written: dict[str, list[str]], expected: dict[str, list[str]]) -> None:
    names = ("git", "git2", "x", "y", "z")

    def address(name: str) -> Address:
        return Address("a", target_name=name)

    needs = needs_of_git_libraries(
        {("g", name): address(name) for name in names},
        [_entry(name, *locked.get(name, ())) for name in names],
        {address(name): [address(need) for need in needs] for name, needs in written.items()},
    )

    assert {one.target_name: [need.target_name for need in needs_of_one] for one, needs_of_one in needs.items()} == expected


# -----------------------------------------------------------------------------------------------
# `fetch-git-deps`
# -----------------------------------------------------------------------------------------------


def test_makes_the_jar_of_that_commit(rule_runner: RuleRunner, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Not that of the latest one, and with the `:paths` of the library's deps.edn."""
    repository = tmp_path / "lib"
    deps_edn = (
        '{:paths ["src" "more" :also] :aliases {:also ["also"]} :deps {org.clojure/clojure {:mvn/version "1"} b/c {:mvn/version "2"}}}'
    )
    sha = _commit(
        repository,
        {
            "deps.edn": deps_edn,
            **{"src/a.clj": "1", "more/a.clj": "hidden", "more/b/c.edn": "2", "also/d": "3", "test/e.clj": "4"},
        },
    )
    _commit(repository, {"src/a.clj": "later"})
    rule_runner.write_files({"3rdparty/jvm/BUILD": _target(repository, sha)})

    result = _run(rule_runner, FetchGitDeps, "::")

    assert result.exit_code == 0
    assert _jars(rule_runner) == {f"acme_lib-{sha[:12]}.jar": {"a.clj": "1", "b/c.edn": "2", "d": "3"}}
    assert f"Wrote 3rdparty/jvm/git/acme_lib-{sha[:12]}.jar (3 files)" in result.stdout
    assert 'asks for libraries that its `dependencies` do not name: b:c (:mvn/version "2")' in caplog.text

    again = _run(rule_runner, FetchGitDeps, "::")
    assert again.stdout == "1 JAR already there. To make one again, and be told again what it needs, use `--force`.\n"


def test_what_a_library_needs_is_told_if_the_first_run_fails(
    rule_runner: RuleRunner, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    repository = tmp_path / "lib"
    sha = _commit(repository, {"deps.edn": '{:deps {b/c {:mvn/version "2"}}}', "src/a.clj": "1"})
    rule_runner.write_files({"3rdparty/jvm/BUILD": _target(repository, sha, dependencies=[":not-there"])})
    with pytest.raises(ExecutionError, match="not-there"):
        _run(rule_runner, FetchGitDeps, "::")

    rule_runner.write_files({"3rdparty/jvm/BUILD": _target(repository, sha)})
    assert "Wrote" in _run(rule_runner, FetchGitDeps, "::").stdout
    assert "b:c" in caplog.text


def test_paths_and_root(rule_runner: RuleRunner, tmp_path: Path) -> None:
    """Two libraries of one repository. Their JARs have different names, and so have those with other paths."""
    repository = tmp_path / "lib"
    sha = _commit(repository, {"one/src/a.clj": "1", "two/src/a.clj": "2", "two/x/b.clj": "3"})
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": _target(repository, sha, "one", artifact="lib", deps_root="one")
            + _target(repository, sha, "two", artifact="lib", deps_root="two")
            + _target(repository, sha, "x", artifact="lib", deps_root="two", paths=["x"])
        }
    )

    assert _run(rule_runner, FetchGitDeps, "::").exit_code == 0

    assert sorted(map(str, _jars(rule_runner).values())) == ["{'a.clj': '1'}", "{'a.clj': '2'}", "{'b.clj': '3'}"]


def test_library_with_the_directories_of_maven(rule_runner: RuleRunner, tmp_path: Path) -> None:
    """In a JAR of `src`, its namespaces would be in the wrong place."""
    repository = tmp_path / "lib"
    sha = _commit(repository, {"pom.xml": "<project/>", "src/main/clojure/a.clj": "1", "src/test/clojure/b.clj": "2"})
    rule_runner.write_files(
        {"3rdparty/jvm/BUILD": _target(repository, sha), "x/BUILD": _target(repository, sha, paths=["src/main/clojure"])}
    )

    with pytest.raises(ExecutionError, match=r"Set `paths`, for example to \['src/main/clojure'\]"):
        _run(rule_runner, FetchGitDeps, "3rdparty/jvm::")
    assert _run(rule_runner, FetchGitDeps, "x::").exit_code == 0

    assert list(_jars(rule_runner, "x/git").values()) == [{"a.clj": "1"}]


def test_file_and_directory_of_one_name(rule_runner: RuleRunner, tmp_path: Path) -> None:
    repository = tmp_path / "lib"
    sha = _commit(repository, {"src/a": "1", "res/a/b": "2"})
    rule_runner.write_files({"3rdparty/jvm/BUILD": _target(repository, sha, paths=["src", "res"])})

    assert _run(rule_runner, FetchGitDeps, "::").exit_code == 0

    assert list(_jars(rule_runner).values()) == [{"a": "1", "a/b": "2"}]


def test_symbolic_links(rule_runner: RuleRunner, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """They are followed, as they are for the Clojure CLI, but not out of the repository."""
    repository = tmp_path / "lib"
    _commit(repository, {"real/deps.edn": '{:paths ["source" "none"]}', "real/res/a.edn": "1", "real/res/deep/b.edn": "2"})
    for link, target in {
        **{"deps.edn": "real/deps.edn", "source": "real/res", "real/res/c.edn": "a.edn", "real/res/more": "deep"},
        **{"real/res/circle": "../res", "real/res/out": "../../../outside", "real/res/dead": "nothing"},
    }.items():
        (repository / link).symlink_to(target)
    (repository / "top").symlink_to("nothing")
    sha = _commit(repository, {})
    rule_runner.write_files({"3rdparty/jvm/BUILD": _target(repository, sha), "all/BUILD": _target(repository, sha, paths=["."])})

    assert _run(rule_runner, FetchGitDeps, "all::").exit_code == 0
    assert "are left out: real/res/dead, real/res/out, top." in caplog.text
    assert _run(rule_runner, FetchGitDeps, "3rdparty::").exit_code == 0

    assert _jars(rule_runner) == {
        f"acme_lib-{sha[:12]}.jar": {"a.edn": "1", "c.edn": "1", "deep/b.edn": "2", "more/b.edn": "2"},
    }
    assert "are left out: real/res/dead, real/res/out." in caplog.text
    assert "No files found in these paths: none." in caplog.text


@pytest.mark.parametrize("format", ["sha1", "sha256"])
def test_settings_of_the_user(rule_runner: RuleRunner, tmp_path: Path, format: str) -> None:
    """The user's git may make other repositories by default, and use its own ssh."""
    repository = tmp_path / "lib"
    repository.mkdir()
    _git(repository, "init", "-q", "-b", "main", f"--object-format={format}")
    sha = _commit(repository, {"src/a.clj": "1"})
    ssh = tmp_path / "ssh"
    ssh.write_text("#!/bin/sh\necho this is my ssh >&2\nexit 1\n")
    ssh.chmod(0o755)
    config = tmp_path / "gitconfig"
    other = "sha1" if format == "sha256" else "sha256"
    config.write_text(f"[init]\ndefaultObjectFormat = {other}\n[core]\nsshCommand = {ssh}\n")
    build = _target(repository, sha)
    rule_runner.write_files({"3rdparty/jvm/BUILD": build, "x/BUILD": build.replace("file://", "ssh://git@example.invalid")})

    def run(spec: str) -> GoalRuleResult:
        env = {"GIT_CONFIG_GLOBAL": str(config)}
        return rule_runner.run_goal_rule(FetchGitDeps, args=[spec], env=env, env_inherit=PYTHON_BOOTSTRAP_ENV)

    assert run("3rdparty/jvm::").exit_code == 0
    assert _jars(rule_runner) == {f"acme_lib-{sha[:12]}.jar": {"a.clj": "1"}}
    with pytest.raises(ExecutionError, match="this is my ssh"):
        run("x::")


def test_jar_has_what_the_commit_has(rule_runner: RuleRunner, tmp_path: Path) -> None:
    """Whatever the disk, the library's own archives and the user's settings would make of it."""
    repository = tmp_path / "lib"
    attributes = "no-export.clj export-ignore\nsubst.clj export-subst\nfiltered.clj filter=shout\nwindows.clj text eol=crlf\n"
    files = {"no-export.clj": "1", "subst.clj": "$Format:%H$", "filtered.clj": "quiet", "windows.clj": "a\n", "unix.clj": "a\n"}
    _commit(repository, {".gitattributes": attributes, **{f"src/{name}": content for name, content in files.items()}})
    # A Mac has one file for these two. And a submodule, which is not fetched.
    for name in ("foo.clj", "Foo.clj"):
        (tmp_path / "content").write_text(name)
        blob = _git(repository, "hash-object", "-w", str(tmp_path / "content"))
        _git(repository, "update-index", "--add", "--cacheinfo", f"100644,{blob},src/{name}")
    _git(repository, "update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},src/submodule")
    _git(repository, "commit", "-q", "-m", "x")
    sha = _git(repository, "rev-parse", "HEAD")
    config = tmp_path / "gitconfig"
    config.write_text('[core]\nautocrlf = true\n[filter "shout"]\nsmudge = tr a-z A-Z\nrequired = true\n')
    rule_runner.write_files({"3rdparty/jvm/BUILD": _target(repository, sha)})

    env = {"GIT_CONFIG_GLOBAL": str(config)}
    rule_runner.run_goal_rule(FetchGitDeps, args=["::"], env=env, env_inherit=PYTHON_BOOTSTRAP_ENV)

    assert list(_jars(rule_runner).values()) == [{**files, "windows.clj": "a\r\n", "foo.clj": "foo.clj", "Foo.clj": "Foo.clj"}]


def test_ids_that_are_not_of_a_commit(rule_runner: RuleRunner, tmp_path: Path) -> None:
    repository = tmp_path / "lib"
    _commit(repository, {"src/a.clj": "1"})
    _git(repository, "tag", "-a", "v1", "-m", "x")
    for sha, message in ((_git(repository, "rev-parse", "v1"), "is not the id of a commit"), ("b" * 40, "could not fetch commit")):
        rule_runner.write_files({"3rdparty/jvm/BUILD": _target(repository, sha)})

        with pytest.raises(ExecutionError, match=message):
            _run(rule_runner, FetchGitDeps, "::")

    assert _jars(rule_runner) == {}


@pytest.mark.parametrize("pattern", ["*.jar", "git/"])
@pytest.mark.parametrize("follow_advice", [False, True])
def test_jar_that_pants_ignores(tmp_path: Path, pattern: str, follow_advice: bool) -> None:
    """To say that the JAR is missing would send the user in a circle."""
    advice = ["!/3rdparty/jvm/git/", "!/3rdparty/jvm/git/*.jar"]
    rule_runner = clojure_rule_runner(
        *dependency_inference_rules(),
        *fetch_git_deps_rules(),
        *generate_lockfiles_rules(),
        bootstrap_args=[f"--pants-ignore={[pattern, *(advice if follow_advice else [])]}"],
    )
    sha = _commit(tmp_path / "lib", {"src/a.clj": "1"})
    rule_runner.write_files({"3rdparty/jvm/BUILD": _target(tmp_path / "lib", sha)})
    assert _run(rule_runner, FetchGitDeps, "::").exit_code == 0

    if follow_advice:
        _generate_lockfile(rule_runner)
    else:
        with pytest.raises(ExecutionError) as error:
            _run(rule_runner, GenerateLockfilesGoal)
        assert "".join(f'  "{line}",\n' for line in advice) in str(error.value)


def test_deps_edn(rule_runner: RuleRunner, tmp_path: Path) -> None:
    """The Clojure CLI gets the commit itself, but not if the target has other paths than the library says."""
    repository = tmp_path / "lib"
    sha = _commit(repository, {"src/a.clj": "1", "x/src/a.clj": "1"})
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": _target(repository, sha, "plain")
            + _target(repository, sha, "root", deps_root="x")
            + _target(repository, sha, "paths", paths=["src"])
        }
    )
    assert _run(rule_runner, FetchGitDeps, "::").exit_code == 0
    _generate_lockfile(rule_runner)

    assert _run(rule_runner, GenerateDepsEdn).exit_code == 0

    deps_edn = Path(rule_runner.build_root, "deps.edn").read_text()
    # Without `:deps/manifest`, the CLI refuses a library that has no deps.edn, like this one.
    assert f'acme/plain {{:git/url "file://{repository}" :git/sha "{sha}" :deps/manifest :deps}}' in deps_edn
    assert f'acme/root {{:git/url "file://{repository}" :git/sha "{sha}" :deps/root "x" :deps/manifest :deps}}' in deps_edn
    assert 'acme/paths {:local/root "3rdparty/jvm/git/acme_paths-' in deps_edn


# -----------------------------------------------------------------------------------------------
# Parts
# -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("{}", LibraryDepsEdn()),
        ('{:paths ["src/" "./res"]}', LibraryDepsEdn(paths=("src", "res"))),
        ("{:paths []}", LibraryDepsEdn(paths=())),
        (
            '{:deps {a/b {:mvn/version "1"} c {:git/sha "2" :exclusions [x/y]} d/e$f {:mvn/version "3"}} :deps/prep-lib {:alias :build}}',
            LibraryDepsEdn(
                deps=((("a", "b"), ':mvn/version "1"'), (("c", "c"), ':git/sha "2"'), (("d", "e"), ':mvn/version "3"')),
                needs_preparation=True,
            ),
        ),
    ],
)
def test_read_deps_edn(text: str, expected: LibraryDepsEdn) -> None:
    assert read_library_deps_edn(text) == expected


@pytest.mark.parametrize("text", ["{:paths", "{:paths [:unknown]}"])
def test_deps_edn_that_does_not_say_enough(text: str) -> None:
    assert read_library_deps_edn(text).problem


def test_missing_dependencies() -> None:
    deps_edn = LibraryDepsEdn(deps=((("a", "b"), ':mvn/version "1"'), (("c", "c"), "")))
    assert missing_dependencies(deps_edn, []) == ['a:b (:mvn/version "1")', "c:c"]
    assert missing_dependencies(deps_edn, [("a", "b"), ("x", "y")]) == ["c:c"]


def test_jar_has_the_same_bytes_every_time() -> None:
    assert make_jar({"b": b"1", "a": b"2"}) == make_jar({"a": b"2", "b": b"1"})


def test_jar_has_directories() -> None:
    """`(io/resource "a/b")` needs their entries."""
    with zipfile.ZipFile(io.BytesIO(make_jar({"a/b/c.edn": b"1", "d": b"2"}))) as jar:
        assert jar.namelist() == ["a/", "a/b/", "a/b/c.edn", "d"]
        assert jar.getinfo("a/").is_dir()


def test_archive_that_git_could_not_finish(tmp_path: Path) -> None:
    """The limit on the size of files stands for a full disk. Without `trap`, it would stop git."""
    sha = _commit(tmp_path / "lib", {"src/big.clj": "x" * 300_000})
    for limit, works in (("unlimited", True), ("100", False)):
        work = tmp_path / limit
        work.mkdir()
        argv = ["bash", "-c", f"trap '' XFSZ; ulimit -f {limit}\n{_FETCH}", "fetch", "git", f"file://{tmp_path}/lib", sha]
        done = subprocess.run(argv, cwd=work, env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"}, capture_output=True, text=True)
        assert (done.returncode == 0) == works, done.stderr


def test_links_that_multiply() -> None:
    links = {f"d{level}/{name}": f"../d{level + 1}" for level in range(40) for name in "ab"}
    with pytest.raises(GitLibraryError, match="more than 100000 files"):
        Commit({"d40/f": b""}, links).files_in("d0")


_ADDRESS = Address("a")


@pytest.mark.parametrize(
    "field, value",
    [
        (GitShaField, "abc123"),
        (GitShaField, "A" * 40),
        (GitUrlField, "https://token@github.com/a/b"),
        (GitUrlField, "ssh://me:secret@example.com/a"),
        (GitUrlField, "https://:secret@github.com/a/b"),
        (GitUrlField, "--upload-pack=x"),
        (GitDepsRootField, "../x"),
        (GitPathsField, ["src", "/etc"]),
    ],
)
def test_invalid_fields(field: type, value: object) -> None:
    with pytest.raises(InvalidFieldException) as error:
        field(value, _ADDRESS)
    assert "token@" not in str(error.value)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("url", ["https://github.com/a/b", "git@github.com:a/b.git", "ssh://git@github.com/a/b", "file:///a/b"])
def test_valid_urls(url: str) -> None:
    assert GitUrlField(url, _ADDRESS).value == url
