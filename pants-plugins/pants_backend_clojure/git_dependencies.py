"""Libraries that are used at a commit of their git repository, as with `:git/sha` in a deps.edn.

Coursier, which resolves third-party JARs for Pants, only knows Maven repositories. So the `fetch-git-deps`
goal packs the library's files in a JAR, and that JAR is an artifact like those of `jvm_artifact`: it is in
the lockfile, and so it replaces the released version that other libraries ask for.

A JAR made like this has no POM to say what the library needs. The user lists that in the `dependencies` of
the `clojure_git_dep`, and dependency inference adds it wherever the library is used.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from pants.base.build_root import BuildRoot
from pants.engine.addresses import Address
from pants.engine.fs import EMPTY_DIGEST, PathGlobs
from pants.engine.internals.graph import resolve_targets
from pants.engine.intrinsics import path_globs_to_digest, path_globs_to_paths
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import (
    COMMON_TARGET_FIELDS,
    BoolField,
    Dependencies,
    DependenciesRequest,
    FieldSet,
    GeneratedTargets,
    GenerateTargetsRequest,
    InvalidFieldException,
    RequiredFieldMissingException,
    StringField,
    StringSequenceField,
    Target,
    TargetGenerator,
)
from pants.engine.unions import UnionRule
from pants.jvm.dependency_inference.artifact_mapper import AllJvmArtifactTargets
from pants.jvm.goals.lockfile import ValidateJvmArtifactsForResolveRequest, ValidateJvmArtifactsForResolveResult
from pants.jvm.resolve.coursier_fetch import CoursierLockfileEntry, get_coursier_lockfile_for_resolve
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import (
    JvmArtifactArtifactField,
    JvmArtifactGroupField,
    JvmArtifactJarSourceField,
    JvmArtifactPackagesField,
    JvmArtifactResolveField,
    JvmArtifactTarget,
    JvmArtifactVersionField,
    JvmResolveField,
)
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel
from pants.util.strutil import help_text

# ---------------------------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------------------------


class GitUrlField(StringField):
    alias = "git_url"
    required = True
    value: str
    help = help_text(
        """
        The URL of the library's git repository, as `git fetch` takes it: `https://github.com/metosin/malli`, or
        `git@github.com:acme/private.git`.

        It cannot have a password or a token in it. For a private repository, git has to find the credentials
        by itself, with an SSH agent or a credential helper.
        """
    )

    @classmethod
    def compute_value(cls, raw_value: str | None, address: Address) -> str:
        url = super().compute_value(raw_value, address)
        assert url is not None
        if url.startswith("-"):
            raise InvalidFieldException(f"The `git_url` of {address} is not a URL.")
        # A user without a password is common with SSH, and is no secret there. With HTTP, it can be a token.
        if "://" in url and ((parts := urlsplit(url)).password or (parts.username and parts.scheme.startswith("http"))):
            raise InvalidFieldException(
                f"The `git_url` of {address} has credentials in it. They would end up in logs and in generated files. "
                "Remove them, and set up an SSH agent or a git credential helper."
            )
        return url


class GitShaField(StringField):
    alias = "git_sha"
    required = True
    value: str
    help = "The full id of the commit, with 40 characters (64 in a repository that uses SHA-256)."

    @classmethod
    def compute_value(cls, raw_value: str | None, address: Address) -> str:
        sha = super().compute_value(raw_value, address)
        assert sha is not None
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
            raise InvalidFieldException(
                f"The `git_sha` of {address} has to be the full id of a commit, in lower case, but it is `{sha}`. "
                "`git rev-parse <tag or short id>^{commit}` prints it."
            )
        return sha


class GitDepsRootField(StringField):
    alias = "deps_root"
    help = "The directory of the library in its repository, if that is not the root. The same as `:deps/root` in a deps.edn."

    @classmethod
    def compute_value(cls, raw_value: str | None, address: Address) -> str | None:
        root = super().compute_value(raw_value, address)
        return _path_in_repository(root, cls.alias, address) if root else None


class GitPathsField(StringSequenceField):
    alias = "paths"
    help = help_text(
        """
        The directories with the library's sources and resources, relative to `deps_root`.

        By default, those that `:paths` in the library's deps.edn names, or else `src`.
        """
    )

    @classmethod
    def compute_value(cls, raw_value: Iterable[str] | None, address: Address) -> tuple[str, ...] | None:
        paths = super().compute_value(raw_value, address)
        return tuple(_path_in_repository(path, cls.alias, address) for path in paths) if paths else None


def _path_in_repository(path: str, alias: str, address: Address) -> str:
    normal = posixpath.normpath(path)
    if normal.startswith(("/", "../")) or normal == "..":
        raise InvalidFieldException(f"The `{alias}` of {address} has to stay in the library's repository, but it is `{path}`.")
    return normal


class GitLibraryDependenciesField(Dependencies):
    help = help_text(
        """
        The libraries that this library needs: the `jvm_artifact` and `clojure_git_dep` targets for what `:deps`
        in its deps.edn names. `pants fetch-git-deps` tells you which are missing.

        Clojure code that uses the library, or another library that needs it, depends on them as well.
        """
    )


class GitJarField(JvmArtifactJarSourceField):
    """The JAR that `fetch-git-deps` makes. Its path follows from the other fields."""


class ClojureGitArtifactTarget(Target):
    alias = "_clojure_git_artifact"
    core_fields = (
        *(field for field in JvmArtifactTarget.core_fields if field is not JvmArtifactJarSourceField),
        GitJarField,
        GitUrlField,
        GitShaField,
        GitDepsRootField,
        GitPathsField,
        GitLibraryDependenciesField,
    )
    help = "The artifact that a `clojure_git_dep` stands for."


class IsGitDepField(BoolField):
    """Only the generator has it, so that a field set can tell it from the artifact that it generates."""

    alias = "_is_clojure_git_dep"
    default = True
    help = "Not to be set."


class ClojureGitDepTarget(TargetGenerator):
    alias = "clojure_git_dep"
    generated_target_cls = ClojureGitArtifactTarget
    core_fields = (*COMMON_TARGET_FIELDS, IsGitDepField)
    copied_fields = COMMON_TARGET_FIELDS
    moved_fields = (
        JvmArtifactGroupField,
        JvmArtifactArtifactField,
        JvmArtifactPackagesField,
        JvmArtifactResolveField,
        GitUrlField,
        GitShaField,
        GitDepsRootField,
        GitPathsField,
        GitLibraryDependenciesField,
    )
    help = help_text(
        """
        A Clojure library at a commit of its git repository.

        It is what `{:git/url "..." :git/sha "..."}` is in a deps.edn. `pants fetch-git-deps` makes a JAR of the
        library, in the directory `git` beside the BUILD file. Then `pants generate-lockfiles` puts it in the lockfile, where
        it takes the place of every released version.

        `group` and `artifact` are the two parts of the library's name in a deps.edn: `metosin/malli` has the group
        `metosin` and the artifact `malli`. If other libraries need it, they have to be the names that these use.
        """
    )


class GenerateGitArtifactRequest(GenerateTargetsRequest):
    generate_from = ClojureGitDepTarget


# Coursier takes the highest version that is asked for. This is higher than any number in use, such as
# `20260814`, or `20100527104533` in a version that is a time.
_VERSION_PREFIX = "999999999999999-git-"


@rule
async def generate_git_artifact(request: GenerateGitArtifactRequest) -> GeneratedTargets:
    fields = request.template
    for field in (JvmArtifactGroupField, JvmArtifactArtifactField, GitUrlField, GitShaField):
        if fields.get(field.alias) is None:
            raise RequiredFieldMissingException(request.generator.address, field.alias)
    group, artifact = fields[JvmArtifactGroupField.alias], fields[JvmArtifactArtifactField.alias]
    # The version and the file name change with everything that decides what is in the JAR. So a JAR that
    # was made for other values is never taken for the right one.
    commit = str(fields[GitShaField.alias])[:12]
    deps_root, paths = fields.get(GitDepsRootField.alias), fields.get(GitPathsField.alias)
    if deps_root or paths:
        commit += "-" + hashlib.sha256(repr((deps_root, tuple(paths or ()))).encode()).hexdigest()[:8]
    address = request.template_address.create_generated(str(artifact))
    return GeneratedTargets(
        request.generator,
        [
            ClojureGitArtifactTarget(
                {
                    **fields,
                    JvmArtifactVersionField.alias: f"{_VERSION_PREFIX}{commit}",
                    GitJarField.alias: f"git/{group}_{artifact}-{commit}.jar",
                },
                address,
            )
        ],
    )


@dataclass(frozen=True)
class ClojureGitDepFieldSet(FieldSet):
    """The generator. A dependency on it is one on the artifact, which it depends on."""

    required_fields = (IsGitDepField,)

    is_git_dep: IsGitDepField


# ---------------------------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------------------------


class GitLibraryError(Exception):
    """Something about a `clojure_git_dep` that the user has to put right."""


def _coordinate(target: Target) -> tuple[str, str]:
    return target[JvmArtifactGroupField].value, target[JvmArtifactArtifactField].value


async def raise_if_git_jars_are_missing(jars: Iterable[JvmArtifactJarSourceField]) -> None:
    git_jars = {jar.file_path: jar.address for jar in jars if isinstance(jar, GitJarField) and jar.file_path}
    if not git_jars:
        return
    found = await path_globs_to_paths(PathGlobs(git_jars))
    missing = {path: address for path, address in git_jars.items() if path not in found.files}
    if not missing:
        return
    # Many repositories ignore all JARs. Pants then does not see these, and making them again is no help.
    ignored = [path for path in missing if os.path.exists(os.path.join(BuildRoot().path, path))]
    if ignored:
        directories = sorted({posixpath.dirname(path) for path in ignored})
        # Both lines: the second has no effect if a pattern ignores the directory.
        lines = "\n".join(f'  "!/{directory}/",\n  "!/{directory}/*.jar",' for directory in directories)
        raise GitLibraryError(
            f"Pants does not see {', '.join(sorted(ignored))}, because of a pattern in `.gitignore` or in "
            f"`[GLOBAL].pants_ignore`. Add this to pants.toml:\n\n[GLOBAL]\npants_ignore.add = [\n{lines}\n]\n"
        )
    files = "\n".join(f"  * {path} for {address}" for path, address in sorted(missing.items()))
    addresses = " ".join(sorted({address.maybe_convert_to_target_generator().spec for address in missing.values()}))
    raise GitLibraryError(f"These JARs of git libraries are missing:\n{files}\n\nRun `pants fetch-git-deps {addresses}`.")


def _raise_if_declared_twice(git_libraries: Iterable[Target], artifacts: Iterable[Target]) -> None:
    by_coordinate: defaultdict[tuple[str, str], set[Address]] = defaultdict(set)
    for target in artifacts:
        by_coordinate[_coordinate(target)].add(target.address)
    for target in git_libraries:
        addresses = by_coordinate[_coordinate(target)]
        if len(addresses) > 1:
            raise GitLibraryError(
                f"More than one target declares {':'.join(_coordinate(target))}, and one of them is for a git commit: "
                f"{', '.join(sorted(address.spec for address in addresses))}. A resolve can only have one. Remove the others."
            )


class ValidateGitLibrariesRequest(ValidateJvmArtifactsForResolveRequest):
    """Has `generate-lockfiles` check the git libraries first. Coursier's own errors do not say what to do."""


@rule
async def validate_git_libraries(
    request: ValidateGitLibrariesRequest, jvm: JvmSubsystem, all_artifacts: AllJvmArtifactTargets
) -> ValidateJvmArtifactsForResolveResult:
    in_resolve = [target for target in all_artifacts if target[JvmResolveField].normalized_value(jvm) == request.resolve_name]
    git_libraries = [target for target in in_resolve if target.has_field(GitJarField)]
    _raise_if_declared_twice(git_libraries, in_resolve)
    await raise_if_git_jars_are_missing(target[GitJarField] for target in git_libraries)
    return ValidateJvmArtifactsForResolveResult()


# ---------------------------------------------------------------------------------------------
# What git libraries need
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GitLibraryNeedsRequest:
    resolve: str


@dataclass(frozen=True)
class GitLibraryNeeds:
    """For each artifact that is a git library or brings one along: what the lockfile does not say it needs."""

    needs: FrozenDict[Address, tuple[Address, ...]] = FrozenDict()

    def of(self, addresses: Iterable[Address]) -> set[Address]:
        return {need for address in addresses for need in self.needs.get(address, ())}


def needs_of_git_libraries(
    artifacts: Mapping[tuple[str, str], Address],
    entries: Iterable[CoursierLockfileEntry],
    dependencies: Mapping[Address, Iterable[Address]],
) -> dict[Address, tuple[Address, ...]]:
    """`dependencies` has those that are written on each git library. The result has none without needs."""
    brings = {
        address: {address}
        for address in artifacts.values()  #
    }
    for entry in entries:
        address = artifacts.get((entry.coord.group, entry.coord.artifact))
        if address:
            brings[address].update(
                artifacts[coordinate]
                for dependency in entry.dependencies
                if (coordinate := (dependency.group, dependency.artifact)) in artifacts
            )
    result = {}
    for address in brings:
        needs: set[Address] = set()
        seen: set[Address] = set()
        to_do = {address}
        while to_do:
            seen |= to_do
            brought = set().union(*(brings.get(one, {one}) for one in to_do))
            more = {need for one in brought for need in dependencies.get(one, ())}
            needs |= more
            to_do = more - seen
        if needs - {address}:
            result[address] = tuple(sorted(needs - {address}))
    return result


@rule(desc="Find what libraries from git need", level=LogLevel.DEBUG)
async def find_needs_of_git_libraries(
    request: GitLibraryNeedsRequest, jvm: JvmSubsystem, all_artifacts: AllJvmArtifactTargets
) -> GitLibraryNeeds:
    in_resolve = [target for target in all_artifacts if target[JvmResolveField].normalized_value(jvm) == request.resolve]
    git_libraries = [target for target in in_resolve if target.has_field(GitShaField)]
    lockfile_path = jvm.resolves.get(request.resolve)
    if not git_libraries or not lockfile_path:
        return GitLibraryNeeds()
    _raise_if_declared_twice(git_libraries, in_resolve)

    digest = await path_globs_to_digest(PathGlobs([lockfile_path]))
    if digest == EMPTY_DIGEST:
        return GitLibraryNeeds()  # The search for the artifacts' namespaces reports this.
    lockfile = await get_coursier_lockfile_for_resolve(CoursierResolveKey(request.resolve, lockfile_path, digest))
    locked = {(entry.coord.group, entry.coord.artifact): entry.coord.version for entry in lockfile.entries}
    for target in git_libraries:
        wanted, version = target[JvmArtifactVersionField].value, locked.get(_coordinate(target))
        if version != wanted:
            has = f"has version {version} of it" if version else "does not have it"
            raise GitLibraryError(
                f"{target.address} is {':'.join(_coordinate(target))} at commit {target[GitShaField].value}, but the lockfile "
                f"{lockfile_path} {has}. Run `pants generate-lockfiles --resolve={request.resolve}`. If that does not help, "
                "another artifact forces that version."
            )

    # Without the generators: what is asked for is always an artifact.
    dependencies = await concurrently(
        resolve_targets(**implicitly(DependenciesRequest(target[GitLibraryDependenciesField]))) for target in git_libraries
    )
    needs = needs_of_git_libraries(
        {_coordinate(target): target.address for target in in_resolve},
        lockfile.entries,
        {target.address: [dependency.address for dependency in found] for target, found in zip(git_libraries, dependencies, strict=True)},
    )
    return GitLibraryNeeds(
        FrozenDict({written: needs_of_one for address, needs_of_one in needs.items() for written in _ways_to_write(address)})
    )


def _ways_to_write(address: Address) -> set[Address]:
    """How a BUILD file can name an artifact of a resolve: without `@resolve=...`, and by the target that generates it."""
    return {
        Address(address.spec_path, target_name=address.target_name, generated_name=generated_name, parameters=parameters)
        for generated_name in {address.generated_name, None}
        for parameters in (address.parameters, {})
    }


def rules():
    return [
        *collect_rules(),
        UnionRule(GenerateTargetsRequest, GenerateGitArtifactRequest),
        UnionRule(ValidateJvmArtifactsForResolveRequest, ValidateGitLibrariesRequest),
    ]
