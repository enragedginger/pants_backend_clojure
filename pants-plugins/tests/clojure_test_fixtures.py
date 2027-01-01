"""Shared test fixtures for Clojure backend tests.

This module provides common lockfiles, constants and helpers used across tests.
"""

from __future__ import annotations

import hashlib
import io
import zipfile
from collections.abc import Iterable, Mapping
from typing import Any

from pants.build_graph.address import Address
from pants.core import target_types as core_target_types
from pants.core.goals import package as core_package
from pants.core.goals import test as core_test
from pants.core.goals.package import BuiltPackage
from pants.core.target_types import (
    FilesGeneratorTarget,
    FileTarget,
    GenericTarget,
    RelocatedFiles,
    ResourcesGeneratorTarget,
    ResourceTarget,
)
from pants.core.util_rules import config_files, distdir, external_tool, source_files, stripped_source_files, system_binaries
from pants.engine.fs import Digest, DigestContents, FileDigest, MergeDigests
from pants.engine.internals.parametrize import Parametrize
from pants.engine.process import FallibleProcessResult, Process
from pants.engine.rules import QueryRule, Rule
from pants.engine.target import Target
from pants.engine.unions import UnionRule
from pants.jvm import classpath, jdk_rules, jvm_common, non_jvm_dependencies
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.dependency_inference import symbol_mapper as jvm_symbol_mapper
from pants.jvm.jdk_rules import JdkEnvironment, JdkRequest, JvmProcess
from pants.jvm.resolve import coursier_fetch, jvm_tool
from pants.jvm.resolve.coordinate import Coordinate, Coordinates
from pants.jvm.resolve.coursier_fetch import CoursierLockfileEntry, CoursierResolvedLockfile
from pants.jvm.resolve.lockfile_metadata import JVMLockfileMetadataV1
from pants.jvm.util_rules import rules as jdk_util_rules
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants.util.ordered_set import FrozenOrderedSet
from pants_backend_clojure import compile_clj
from pants_backend_clojure.dependency_inference import rules as dependency_inference_rules
from pants_backend_clojure.git_dependencies import ClojureGitDepTarget
from pants_backend_clojure.goals.package import ClojureDeployJarFieldSet
from pants_backend_clojure.goals.package import rules as package_rules
from pants_backend_clojure.target_types import (
    ClojureDeployJarTarget,
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestsGeneratorTarget,
    ClojureTestTarget,
)

# Clojure version used for tests
CLOJURE_VERSION = "1.12.3"

# The rules of Pants itself that the plugin's rules call. `rules()` of a module of the plugin brings
# the plugin's own rules that it needs, and these are what a real Pants has beside them.
_PANTS_RULES: tuple[Rule | UnionRule, ...] = (
    *artifact_mapper.rules(),
    *classpath.rules(),
    *config_files.rules(),
    *core_package.rules(),
    *core_target_types.rules(),
    *core_test.rules(),
    *coursier_fetch.rules(),
    *distdir.rules(),
    *external_tool.rules(),
    *jdk_rules.rules(),
    *jdk_util_rules(),
    *jvm_common.rules(),
    *jvm_symbol_mapper.rules(),
    *jvm_tool.rules(),
    *non_jvm_dependencies.rules(),
    *source_files.rules(),
    *stripped_source_files.rules(),
    *system_binaries.rules(),
)

_TARGET_TYPES: tuple[type[Target], ...] = (
    ClojureDeployJarTarget,
    ClojureGitDepTarget,
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestsGeneratorTarget,
    ClojureTestTarget,
    FilesGeneratorTarget,
    FileTarget,
    GenericTarget,
    RelocatedFiles,
    ResourcesGeneratorTarget,
    ResourceTarget,
    *jvm_common.target_types(),
)


def clojure_rule_runner(
    *rules: Any,
    extra_target_types: Iterable[type[Target]] = (),
    options: Iterable[str] = (),
    bootstrap_args: Iterable[str] = (),
    **kwargs: Any,
) -> RuleRunner:
    """A RuleRunner with the targets of this plugin and of Pants, and the rules that Clojure code is compiled with.

    `rules` are those of what is tested, `check.rules()` say, and its `QueryRule`s. Dependencies
    are only inferred if `dependency_inference.rules()` is among them. Without `options`, there is
    the one resolve that Pants has by default: `jvm-default`, locked at `3rdparty/jvm/default.lock`.
    `bootstrap_args` are options that Pants has to have before it starts, such as `pants_ignore`.
    """
    rule_runner = RuleRunner(
        rules=[*_PANTS_RULES, *compile_clj.rules(), *rules],
        target_types=[*_TARGET_TYPES, *extra_target_types],
        objects={"parametrize": Parametrize, **jvm_common.build_file_aliases().objects},
        bootstrap_args=bootstrap_args,
        **kwargs,
    )
    set_options(rule_runner, options)
    return rule_runner


def set_options(rule_runner: RuleRunner, options: Iterable[str] = ()) -> None:
    """Give a runner other options than it has. Those that are not in `options` are as they are by default."""
    rule_runner.set_options(list(options), env_inherit=PYTHON_BOOTSTRAP_ENV)


# Lockfile with Clojure 1.12.3 and correct fingerprints
CLOJURE_LOCKFILE = """\
# This lockfile was autogenerated by Pants. To regenerate, run:
#
#    pants generate-lockfiles
#
# --- BEGIN PANTS LOCKFILE METADATA: DO NOT EDIT OR REMOVE ---
# {
#   "version": 1,
#   "generated_with_requirements": [
#     "org.clojure:clojure:1.12.3,url=not_provided,jar=not_provided"
#   ]
# }
# --- END PANTS LOCKFILE METADATA ---

[[entries]]
file_name = "org.clojure_clojure_1.12.3.jar"
[[entries.directDependencies]]
group = "org.clojure"
artifact = "core.specs.alpha"
version = "0.4.74"
packaging = "jar"

[[entries.directDependencies]]
group = "org.clojure"
artifact = "spec.alpha"
version = "0.5.238"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "core.specs.alpha"
version = "0.4.74"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "spec.alpha"
version = "0.5.238"
packaging = "jar"


[entries.coord]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"
[entries.file_digest]
fingerprint = "cb2a1a3db1c2cd76ef4fa4a545d5a65f10b1b48b7f7672f0a109f5476f057166"
serialized_bytes_length = 4230055
[[entries]]
file_name = "org.clojure_core.specs.alpha_0.4.74.jar"
[[entries.directDependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"


[entries.coord]
group = "org.clojure"
artifact = "core.specs.alpha"
version = "0.4.74"
packaging = "jar"
[entries.file_digest]
fingerprint = "eb73ac08cf49ba840c88ba67beef11336ca554333d9408808d78946e0feb9ddb"
serialized_bytes_length = 4306
[[entries]]
file_name = "org.clojure_spec.alpha_0.5.238.jar"
[[entries.directDependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"


[entries.coord]
group = "org.clojure"
artifact = "spec.alpha"
version = "0.5.238"
packaging = "jar"
[entries.file_digest]
fingerprint = "94cd99b6ea639641f37af4860a643b6ed399ee5a8be5d717cff0b663c8d75077"
serialized_bytes_length = 636643
"""

# Common BUILD file for 3rdparty Clojure dependency
CLOJURE_3RDPARTY_BUILD = f"""\
jvm_artifact(
    name="org.clojure_clojure",
    group="org.clojure",
    artifact="clojure",
    version="{CLOJURE_VERSION}",
)
"""

# Lockfile with Clojure 1.12.3 and JSR305 (for testing provided dependencies)
LOCKFILE_WITH_JSR305 = """\
# This lockfile was autogenerated by Pants. To regenerate, run:
#
#    pants generate-lockfiles
#
# --- BEGIN PANTS LOCKFILE METADATA: DO NOT EDIT OR REMOVE ---
# {
#   "version": 1,
#   "generated_with_requirements": [
#     "com.google.code.findbugs:jsr305:3.0.2,url=not_provided,jar=not_provided",
#     "org.clojure:clojure:1.12.3,url=not_provided,jar=not_provided"
#   ]
# }
# --- END PANTS LOCKFILE METADATA ---

[[entries]]
directDependencies = []
dependencies = []
file_name = "com.google.code.findbugs_jsr305_3.0.2.jar"

[entries.coord]
group = "com.google.code.findbugs"
artifact = "jsr305"
version = "3.0.2"
packaging = "jar"
[entries.file_digest]
fingerprint = "766ad2a0783f2687962c8ad74ceecc38a28b9f72a2d085ee438b7813e928d0c7"
serialized_bytes_length = 19936
[[entries]]
file_name = "org.clojure_clojure_1.12.3.jar"
[[entries.directDependencies]]
group = "org.clojure"
artifact = "core.specs.alpha"
version = "0.4.74"
packaging = "jar"

[[entries.directDependencies]]
group = "org.clojure"
artifact = "spec.alpha"
version = "0.5.238"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "core.specs.alpha"
version = "0.4.74"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "spec.alpha"
version = "0.5.238"
packaging = "jar"


[entries.coord]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"
[entries.file_digest]
fingerprint = "cb2a1a3db1c2cd76ef4fa4a545d5a65f10b1b48b7f7672f0a109f5476f057166"
serialized_bytes_length = 4230055
[[entries]]
file_name = "org.clojure_core.specs.alpha_0.4.74.jar"
[[entries.directDependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"


[entries.coord]
group = "org.clojure"
artifact = "core.specs.alpha"
version = "0.4.74"
packaging = "jar"
[entries.file_digest]
fingerprint = "eb73ac08cf49ba840c88ba67beef11336ca554333d9408808d78946e0feb9ddb"
serialized_bytes_length = 4306
[[entries]]
file_name = "org.clojure_spec.alpha_0.5.238.jar"
[[entries.directDependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"


[entries.coord]
group = "org.clojure"
artifact = "spec.alpha"
version = "0.5.238"
packaging = "jar"
[entries.file_digest]
fingerprint = "94cd99b6ea639641f37af4860a643b6ed399ee5a8be5d717cff0b663c8d75077"
serialized_bytes_length = 636643
"""


# data.json, a small library whose `ns` form carries metadata before the name, as most of
# clojure-contrib does. For tests of third-party namespace inference.
DATA_JSON_VERSION = "2.5.1"

# BUILD file for 3rdparty Clojure and data.json dependencies
CLOJURE_AND_DATA_JSON_3RDPARTY_BUILD = (
    CLOJURE_3RDPARTY_BUILD
    + f"""\
jvm_artifact(
    name="org.clojure_data.json",
    group="org.clojure",
    artifact="data.json",
    version="{DATA_JSON_VERSION}",
)
"""
)

# Lockfile with Clojure 1.12.3 and data.json 2.5.1. Generated with `pants generate-lockfiles`
# from the two artifacts above. A lockfile is valid for any subset of the requirements it was
# generated with, so it also serves a BUILD file that declares Clojure alone.
LOCKFILE_WITH_DATA_JSON = """\
# This lockfile was autogenerated by Pants. To regenerate, run:
#
#    pants generate-lockfiles
#
# --- BEGIN PANTS LOCKFILE METADATA: DO NOT EDIT OR REMOVE ---
# {
#   "version": 1,
#   "generated_with_requirements": [
#     "org.clojure:clojure:1.12.3,url=not_provided,jar=not_provided",
#     "org.clojure:data.json:2.5.1,url=not_provided,jar=not_provided"
#   ]
# }
# --- END PANTS LOCKFILE METADATA ---

[[entries]]
file_name = "org.clojure_clojure_1.12.3.jar"
[[entries.directDependencies]]
group = "org.clojure"
artifact = "core.specs.alpha"
version = "0.4.74"
packaging = "jar"

[[entries.directDependencies]]
group = "org.clojure"
artifact = "spec.alpha"
version = "0.5.238"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "core.specs.alpha"
version = "0.4.74"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "spec.alpha"
version = "0.5.238"
packaging = "jar"


[entries.coord]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"
[entries.file_digest]
fingerprint = "cb2a1a3db1c2cd76ef4fa4a545d5a65f10b1b48b7f7672f0a109f5476f057166"
serialized_bytes_length = 4230055
[[entries]]
file_name = "org.clojure_core.specs.alpha_0.4.74.jar"
[[entries.directDependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "spec.alpha"
version = "0.5.238"
packaging = "jar"


[entries.coord]
group = "org.clojure"
artifact = "core.specs.alpha"
version = "0.4.74"
packaging = "jar"
[entries.file_digest]
fingerprint = "eb73ac08cf49ba840c88ba67beef11336ca554333d9408808d78946e0feb9ddb"
serialized_bytes_length = 4306
[[entries]]
file_name = "org.clojure_data.json_2.5.1.jar"
[[entries.directDependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "core.specs.alpha"
version = "0.4.74"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "spec.alpha"
version = "0.5.238"
packaging = "jar"


[entries.coord]
group = "org.clojure"
artifact = "data.json"
version = "2.5.1"
packaging = "jar"
[entries.file_digest]
fingerprint = "6da57351e334173c85dea1696c7d4847a4f3e11dbaeb397da65e7a26849e94b3"
serialized_bytes_length = 10235
[[entries]]
file_name = "org.clojure_spec.alpha_0.5.238.jar"
[[entries.directDependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "clojure"
version = "1.12.3"
packaging = "jar"

[[entries.dependencies]]
group = "org.clojure"
artifact = "core.specs.alpha"
version = "0.4.74"
packaging = "jar"


[entries.coord]
group = "org.clojure"
artifact = "spec.alpha"
version = "0.5.238"
packaging = "jar"
[entries.file_digest]
fingerprint = "94cd99b6ea639641f37af4860a643b6ed399ee5a8be5d717cff0b663c8d75077"
serialized_bytes_length = 636643
"""


def _lockfile(entries: Iterable[CoursierLockfileEntry], requirements: Iterable[str]) -> str:
    """A lockfile as `pants generate-lockfiles` writes it: the entries, under a metadata header."""
    metadata = JVMLockfileMetadataV1(FrozenOrderedSet(sorted(requirements)))
    return metadata.add_header_to_lockfile(
        CoursierResolvedLockfile(entries=tuple(entries)).to_serialized(),
        regenerate_command="(built by tests/clojure_test_fixtures.py)",
        delimeter="#",
    ).decode()


# A valid lockfile that pins nothing, for tests whose artifacts are found some other way than
# through their JARs (a `packages` field, or Pants' own mapping of Java classes). Dependency
# inference needs the lockfile of the resolve it works in to be readable.
EMPTY_LOCKFILE = _lockfile([], [])


def write_clojure_project(rule_runner: RuleRunner, files: Mapping[str, str]) -> None:
    """Write `files` plus the third-party setup nearly every Clojure test needs.

    Adds `3rdparty/jvm/BUILD` (the `3rdparty/jvm:org.clojure_clojure` artifact) and its lockfile
    at `3rdparty/jvm/default.lock`, the path tests map the `jvm-default` resolve to. An entry in
    `files` for either path replaces the default.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/jvm/default.lock": CLOJURE_LOCKFILE,
            **files,
        }
    )


def open_built_jar(rule_runner: RuleRunner, built_package: BuiltPackage) -> zipfile.ZipFile:
    """Open the jar a package rule built, for reading its entries.

    The jar is the package's first artifact. Use as a context manager:

        with open_built_jar(rule_runner, result) as jar:
            entries = jar.namelist()
            manifest = jar.read("META-INF/MANIFEST.MF").decode()
    """
    jar_path = built_package.artifacts[0].relpath
    digest_contents = rule_runner.request(DigestContents, [built_package.digest])
    jar_content = next((fc.content for fc in digest_contents if fc.path == jar_path), None)
    assert jar_content is not None, f"Could not find JAR file {jar_path} in digest"
    return zipfile.ZipFile(io.BytesIO(jar_content), "r")


def local_jar_artifacts(
    jars: Mapping[str, Iterable[str] | Mapping[str, str] | bytes],
    *,
    packages: Mapping[str, list[str]] | None = None,
    resolve: str | None = None,
    directory: str = "3rdparty/jvm",
    lockfile: str = "3rdparty/jvm/default.lock",
    coordinates: Mapping[str, tuple[str, str]] | None = None,
    depends_on: Mapping[str, Iterable[str]] | None = None,
    listed_dependencies: Mapping[str, Iterable[str]] | None = None,
    undeclared: Iterable[str] = (),
    extra_lockfile: str | None = None,
) -> dict[str, str | bytes]:
    """Files for `jvm_artifact` targets whose jars are built here, with a lockfile that pins them.

    `jars` maps a target name to the entry paths of its jar (empty files), to a mapping of entry
    path to content (a library with real source in it), or to bytes to use as the jar file as
    they are (for a file that is not a jar at all). Each becomes the artifact
    `com.example:<name>:1.0` at `<directory>:<name>`, declared with `jar=`, so nothing is
    downloaded. Use it when a test needs to say exactly what a jar holds, for instance two
    artifacts that ship the same namespace:

        rule_runner.write_files({**local_jar_artifacts({"x": ["lib/core.clj"], "y": ["lib/core.clj"]}), ...})

    `packages` gives a target its `packages` field. `resolve`, `directory` and `lockfile` place
    the artifacts in another resolve; call once per resolve, with a directory for each.

    `coordinates` gives an artifact another group and artifact name than `com.example:<name>`
    (the Clojure runtime must be `org.clojure:clojure`).

    `depends_on` gives the lockfile its dependency edges, by name: each entry's
    `directDependencies` is what is given, and its `dependencies` is the transitive closure of
    that, as Coursier writes it. `listed_dependencies` overrides an entry's `dependencies`, for a
    lockfile whose two fields disagree. A name in `undeclared` gets its lockfile entry but no
    `jvm_artifact` target: a dependency of a declared artifact that nothing declares.

    `extra_lockfile` is the text of another lockfile whose entries go into this one as well,
    for a resolve that has real artifacts (`CLOJURE_LOCKFILE`, say) beside the local ones. The
    `jvm_artifact` targets for those are the caller's to write.
    """
    packages = packages or {}
    assert packages.keys() <= jars.keys(), f"`packages` names artifacts that are not in `jars`: {sorted(packages.keys() - jars.keys())}"
    coordinates = coordinates or {}
    depends_on = {name: list(deps) for name, deps in (depends_on or {}).items()}
    listed_dependencies = listed_dependencies or {}
    undeclared = set(undeclared)
    for mapping in (coordinates, depends_on, listed_dependencies):
        assert mapping.keys() <= jars.keys(), f"not in `jars`: {sorted(mapping.keys() - jars.keys())}"
    assert undeclared <= jars.keys(), f"`undeclared` names artifacts that are not in `jars`: {sorted(undeclared - jars.keys())}"
    for mapping in (depends_on, listed_dependencies):
        named = {dependency for dependencies in mapping.values() for dependency in dependencies}
        assert named <= jars.keys(), f"dependencies that are not in `jars`: {sorted(named - jars.keys())}"

    def coordinate(name: str) -> Coordinate:
        group, artifact = coordinates.get(name, ("com.example", name))
        return Coordinate(group=group, artifact=artifact, version="1.0")

    def closure(name: str) -> list[str]:
        seen: dict[str, None] = {}
        todo = list(depends_on.get(name, ()))
        while todo:
            dependency = todo.pop(0)
            if dependency != name and dependency not in seen:
                seen[dependency] = None
                todo.extend(depends_on.get(dependency, ()))
        return list(seen)

    build_lines = []
    entries = []
    requirements = []
    files: dict[str, str | bytes] = {}
    for name, jar_entries in jars.items():
        if isinstance(jar_entries, bytes):
            content = jar_entries
        else:
            contents = jar_entries if isinstance(jar_entries, Mapping) else dict.fromkeys(jar_entries, "")
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as jar:
                for entry, text in contents.items():
                    jar.writestr(entry, text)
            content = buffer.getvalue()
        coord = coordinate(name)
        declared = name not in undeclared
        if declared:
            files[f"{directory}/{name}.jar"] = content
            fields = [f"name={name!r}", f"group={coord.group!r}", f"artifact={coord.artifact!r}", "version='1.0'", f"jar='{name}.jar'"]
            if name in packages:
                fields.append(f"packages={packages[name]!r}")
            if resolve is not None:
                fields.append(f"resolve={resolve!r}")
            build_lines.append(f"jvm_artifact({', '.join(fields)})\n")
            requirements.append(f"{coord.group}:{coord.artifact}:1.0,url=not_provided,jar={directory}:{name}")

        entries.append(
            CoursierLockfileEntry(
                coord=coord,
                file_name=f"{coord.group}_{coord.artifact}_1.0.jar",
                direct_dependencies=Coordinates(coordinate(d) for d in depends_on.get(name, ())),
                dependencies=Coordinates(coordinate(d) for d in listed_dependencies.get(name, closure(name))),
                file_digest=FileDigest(hashlib.sha256(content).hexdigest(), len(content)),
                pants_address=f"{directory}:{name}" if declared else None,
            )
        )

    if extra_lockfile is not None:
        extra = CoursierResolvedLockfile.from_serialized(extra_lockfile.encode())
        entries.extend(extra.entries)
        requirements.extend(extra.metadata.requirements)  # type: ignore[union-attr]

    files[f"{directory}/BUILD"] = "".join(build_lines)
    files[lockfile] = _lockfile(entries, requirements)
    return files


def deploy_jar_rule_runner(*rules: Any, options: Iterable[str] = (), **kwargs: Any) -> RuleRunner:
    """A RuleRunner that builds `clojure_deploy_jar` targets as a user's Pants would.

    Dependencies are inferred, so Clojure targets depend on the Clojure runtime and on what they
    require without saying so. The one resolve is `java17`, locked at
    `locks/jvm/java17.lock.jsonc`. It can also run a built jar: see `run_built_jar`. What it takes
    is what `clojure_rule_runner` takes.
    """
    rule_runner = clojure_rule_runner(
        *package_rules(),
        *dependency_inference_rules(),
        *rules,
        QueryRule(BuiltPackage, [ClojureDeployJarFieldSet]),
        QueryRule(JdkEnvironment, [JdkRequest]),
        QueryRule(Process, [JvmProcess]),
        QueryRule(FallibleProcessResult, [Process]),
        QueryRule(Digest, [MergeDigests]),
        **kwargs,
    )
    set_deploy_jar_options(rule_runner, options)
    return rule_runner


def set_deploy_jar_options(rule_runner: RuleRunner, options: Iterable[str] = ()) -> None:
    """`set_options` for a runner from `deploy_jar_rule_runner`, whose resolve has another name."""
    set_options(rule_runner, ["--jvm-resolves={'java17': 'locks/jvm/java17.lock.jsonc'}", "--jvm-default-resolve=java17", *options])


def package_deploy_jar(rule_runner: RuleRunner, address: Address) -> BuiltPackage:
    """Build the `clojure_deploy_jar` at `address`. For a runner from `deploy_jar_rule_runner`."""
    return rule_runner.request(BuiltPackage, [ClojureDeployJarFieldSet.create(rule_runner.get_target(address))])


def built_jar_entries(rule_runner: RuleRunner, built: BuiltPackage) -> set[str]:
    with open_built_jar(rule_runner, built) as jar:
        return set(jar.namelist())


def jar_path(built: BuiltPackage) -> str:
    """Where the one jar of a built `clojure_deploy_jar` is, from the directory it was written to."""
    [artifact] = built.artifacts
    assert artifact.relpath is not None
    return artifact.relpath


def run_built_jar(
    rule_runner: RuleRunner, built: BuiltPackage, argv: str | list[str], supplied_at_runtime: Mapping[str, str] | None = None
) -> FallibleProcessResult:
    """Run `java -cp <jar>:provided <argv>`, with `supplied_at_runtime` as the files in `provided/`.

    `argv` is the main class, or the main class and its arguments. The `provided/` directory
    stands for what the place the jar is deployed to supplies: the things the jar was told to
    leave out. For a runner from `deploy_jar_rule_runner`.
    """
    supplied = rule_runner.make_snapshot({f"provided/{path}": content for path, content in (supplied_at_runtime or {}).items()})
    digest = rule_runner.request(Digest, [MergeDigests([built.digest, supplied.digest])])
    jdk = rule_runner.request(JdkEnvironment, [JdkRequest.SOURCE_DEFAULT])
    process = rule_runner.request(
        Process,
        [
            JvmProcess(
                jdk=jdk,
                classpath_entries=[jar_path(built), "provided"],
                argv=[argv] if isinstance(argv, str) else argv,
                input_digest=digest,
                description="Run the built jar",
                use_nailgun=False,
            )
        ],
    )
    return rule_runner.request(FallibleProcessResult, [process])
