"""Clojure namespace to JVM artifact mapping.

This module maps Clojure namespaces to the `jvm_artifact` targets that provide them, which is
what lets dependency inference find third-party Clojure libraries.

Two things say what an artifact provides:

- its `packages` field, where the BUILD file states it;
- its JAR, read from the JVM lockfile. This needs nothing beyond `pants generate-lockfiles`.

A `packages` pattern is a claim and wins outright: the JARs are consulted only for a namespace
that no pattern matches. See `ClojureNamespaceProviders`.

The mapping is built one resolve at a time, for the resolve of the target whose dependencies
are being inferred. A resolve that no Clojure target uses is never read.
"""

from __future__ import annotations

import io
import logging
import zipfile
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from pants.core.util_rules.system_binaries import UnzipBinary
from pants.engine.addresses import Address
from pants.engine.fs import EMPTY_DIGEST, Digest, PathGlobs
from pants.engine.intrinsics import execute_process, get_digest_contents, path_globs_to_digest
from pants.engine.process import Process
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import Target
from pants.jvm.dependency_inference.artifact_mapper import AllJvmArtifactTargets
from pants.jvm.resolve.coursier_fetch import (
    CoursierResolvedLockfile,
    coursier_fetch_one_coord,
    get_coursier_lockfile_for_resolve,
)
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import (
    JvmArtifactArtifactField,
    JvmArtifactGroupField,
    JvmArtifactPackagesField,
    JvmResolveField,
)
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel

from pants_backend_clojure.jvm_artifact_validation import validate_local_jar_paths
from pants_backend_clojure.utils.jar_analyzer import namespaces_for_jar_entries
from pants_backend_clojure.utils.namespace_parser import munge_namespace

logger = logging.getLogger(__name__)


class ClojureLockfileError(Exception):
    """The lockfile of a resolve that Clojure code uses is missing or cannot be read."""


def _parse_namespace_pattern(pattern: str) -> tuple[str, bool]:
    """Parse a namespace pattern into symbol and recursive flag.

    Args:
        pattern: A namespace pattern, optionally ending with `.**`

    Returns:
        Tuple of (symbol, recursive) where symbol is the base namespace
        and recursive indicates if the pattern includes sub-namespaces.

    Examples:
        >>> _parse_namespace_pattern("ring.core")
        ("ring.core", False)
        >>> _parse_namespace_pattern("ring.**")
        ("ring", True)
    """
    wildcard_suffix = ".**"
    if pattern.endswith(wildcard_suffix):
        return pattern[: -len(wildcard_suffix)], True
    else:
        return pattern, False


def _frozen(providers: Mapping[str, Iterable[Address]]) -> FrozenDict[str, tuple[Address, ...]]:
    return FrozenDict({namespace: tuple(sorted(set(addresses))) for namespace, addresses in sorted(providers.items())})


@dataclass(frozen=True)
class ClojureNamespaceProviders:
    """The artifacts that provide each third-party namespace, in one resolve.

    There are two sources, and the first that knows a namespace answers for it:

    1. `packages` patterns on `jvm_artifact` targets. A pattern is a claim: the artifact
       provides every namespace the pattern matches, whatever any JAR holds. `ring.core` matches
       that namespace alone; `ring.**` matches `ring` and everything under it. When patterns
       nest, the most specific one wins, so `ring.util.**` on one artifact takes
       `ring.util.codec` from `ring.**` on another. Artifacts that make the same claim to a
       namespace all provide it, and the caller reports the ambiguity.
    2. The namespaces found in the artifacts' JARs.

    Every key is a munged namespace (see `munge_namespace`): a JAR's entry paths give only that
    form, so the patterns are brought to it and so is each namespace looked up.
    """

    # From `packages` patterns without `.**`: the namespace itself.
    claimed: FrozenDict[str, tuple[Address, ...]]
    # From `packages` patterns with `.**`, keyed by the part before it: the namespace and all
    # under it.
    claimed_with_children: FrozenDict[str, tuple[Address, ...]]
    in_jars: FrozenDict[str, tuple[Address, ...]]

    @classmethod
    def create(
        cls,
        *,
        packages: Mapping[str, Iterable[Address]],
        in_jars: Mapping[str, Iterable[Address]],
    ) -> ClojureNamespaceProviders:
        """Build from `packages` patterns and from namespaces found in JARs.

        Args:
            packages: `packages` pattern -> the artifacts that declare it. Patterns may be
                written with dashes or underscores.
            in_jars: Munged namespace -> the artifacts whose JARs hold it.
        """
        claimed: defaultdict[str, set[Address]] = defaultdict(set)
        claimed_with_children: defaultdict[str, set[Address]] = defaultdict(set)
        for pattern, addresses in packages.items():
            symbol, recursive = _parse_namespace_pattern(pattern)
            (claimed_with_children if recursive else claimed)[munge_namespace(symbol)].update(addresses)
        return cls(claimed=_frozen(claimed), claimed_with_children=_frozen(claimed_with_children), in_jars=_frozen(in_jars))

    def addresses_for_namespace(self, namespace: str) -> tuple[Address, ...]:
        """The artifacts that provide `namespace`: none, one, or several if it is ambiguous."""
        munged = munge_namespace(namespace)
        return self._claimed_by_packages(munged) or self.in_jars.get(munged, ())

    def _claimed_by_packages(self, munged: str) -> tuple[Address, ...]:
        # Patterns that name the namespace itself are the most specific, and equally so with or
        # without `.**`.
        named = {*self.claimed.get(munged, ()), *self.claimed_with_children.get(munged, ())}
        if named:
            return tuple(sorted(named))
        # Then the nearest ancestor claimed with `.**`.
        ancestor = munged
        while "." in ancestor:
            ancestor = ancestor.rpartition(".")[0]
            if ancestor in self.claimed_with_children:
                return self.claimed_with_children[ancestor]
        return ()


# ============================================================================
# Listing the entries of a JAR
# ============================================================================


@dataclass(frozen=True)
class JarEntriesRequest:
    """Request for the entry paths of the JAR `filename` in `digest`."""

    digest: Digest
    filename: str


@dataclass(frozen=True)
class JarEntries:
    """The entry paths of a JAR, or why they could not be read."""

    entries: tuple[str, ...]
    error: str | None = None


@rule(desc="List the entries of a JAR", level=LogLevel.DEBUG)
async def list_jar_entries(request: JarEntriesRequest, unzip: UnzipBinary) -> JarEntries:
    """List a JAR's entries with `unzip`, in a process, so that the list is cached like any other.

    A process result is kept across pantsd restarts, keyed here by the JAR's digest, and the JAR
    itself never has to be loaded into this Python process. A JAR is listed again only when it
    changes.
    """
    result = await execute_process(
        Process(
            # -Z1: zipinfo mode, one entry name per line and nothing else.
            argv=[unzip.path, "-Z1", request.filename],
            input_digest=request.digest,
            description=f"List the entries of {request.filename}",
            level=LogLevel.DEBUG,
        ),
        **implicitly(),
    )
    if result.exit_code == 0:
        # One name per line. Not `splitlines`, which would also split a name at other characters.
        return JarEntries(tuple(name for name in result.stdout.decode(errors="replace").split("\n") if name))

    # `unzip` also fails on a JAR with no entries, which is a valid JAR, and an `unzip` built
    # without zipinfo mode cannot list anything. So read the file here before calling it broken.
    # Pants does not cache a failed process, so this path is taken again after a restart.
    contents = await get_digest_contents(request.digest)
    try:
        with zipfile.ZipFile(io.BytesIO(contents[0].content)) as jar:
            return JarEntries(tuple(jar.namelist()))
    except Exception as e:
        # Whatever is wrong with the file, the outcome is a warning about this one artifact;
        # it must not stop inference for the rest of the resolve.
        return JarEntries((), error=str(e) or type(e).__name__)


# ============================================================================
# The providers of a resolve's third-party namespaces
# ============================================================================


@dataclass(frozen=True)
class ClojureNamespaceProvidersRequest:
    """Request for the artifacts that provide each third-party namespace in a resolve."""

    resolve: str


async def _lockfile_of(resolve: str, lockfile_path: str) -> CoursierResolvedLockfile:
    """Load a resolve's lockfile, or raise ClojureLockfileError saying what to do about it."""
    regenerate = f"Run `pants generate-lockfiles --resolve={resolve}` to generate it."
    digest = await path_globs_to_digest(PathGlobs([lockfile_path]))
    if digest == EMPTY_DIGEST:
        raise ClojureLockfileError(
            f"The lockfile `{lockfile_path}` of the resolve `{resolve}` does not exist. It is needed to infer "
            f"dependencies on third-party Clojure libraries: it says which JARs the resolve has. {regenerate}"
        )
    try:
        return await get_coursier_lockfile_for_resolve(CoursierResolveKey(resolve, lockfile_path, digest))
    except Exception as e:
        raise ClojureLockfileError(
            f"The lockfile `{lockfile_path}` of the resolve `{resolve}` cannot be read ({type(e).__name__}: {e}). It is "
            f"needed to infer dependencies on third-party Clojure libraries: it says which JARs the resolve has. {regenerate}"
        ) from e


@rule(desc="Map third-party Clojure namespaces to artifacts", level=LogLevel.DEBUG)
async def map_third_party_clojure_namespaces(
    request: ClojureNamespaceProvidersRequest,
    jvm: JvmSubsystem,
    all_jvm_artifact_tgts: AllJvmArtifactTargets,
) -> ClojureNamespaceProviders:
    """Find what provides each third-party namespace in one resolve.

    This rule:
    1. Collects the `packages` patterns of the resolve's `jvm_artifact` targets
    2. Loads the resolve's lockfile
    3. Fetches the JARs of those targets (not of their undeclared dependencies, which nothing
       could be mapped to) and lists the entries of each
    4. Maps the namespaces the entries stand for to the targets

    An artifact's JAR is read whether or not the artifact sets `packages`. The field is shared
    with Java inference and is often set for one contested namespace, so it cannot be taken as
    a full list of what the artifact provides.
    """
    # (group, artifact) -> Address of the declared jvm_artifact targets. Lockfile entries don't
    # carry pants_address for Coursier-resolved artifacts, so they are matched by coordinates.
    coord_to_address: dict[tuple[str, str], Address] = {}
    packages: defaultdict[str, list[Address]] = defaultdict(list)
    resolve_artifact_tgts: list[Target] = []
    for tgt in all_jvm_artifact_tgts:
        if tgt[JvmResolveField].normalized_value(jvm) != request.resolve:
            continue
        resolve_artifact_tgts.append(tgt)
        coord_to_address[(tgt[JvmArtifactGroupField].value, tgt[JvmArtifactArtifactField].value)] = tgt.address
        for pattern in tgt[JvmArtifactPackagesField].value or ():
            packages[pattern].append(tgt.address)

    lockfile_path = jvm.resolves.get(request.resolve)
    if not lockfile_path:
        logger.debug(f"No lockfile is configured for resolve '{request.resolve}'")
        return ClojureNamespaceProviders.create(packages=packages, in_jars={})

    lockfile = await _lockfile_of(request.resolve, lockfile_path)

    # Surface missing local `jar=` files with a precise error before Coursier
    # fails deep inside pants with a cryptic IndexError.
    await validate_local_jar_paths(resolve_artifact_tgts)

    # Only the declared artifacts: the lockfile also pins their transitive dependencies, which
    # have no target to map a namespace to and so are not worth fetching here.
    declared = [
        (entry, address) for entry in lockfile.entries if (address := coord_to_address.get((entry.coord.group, entry.coord.artifact)))
    ]
    classpath_entries = await concurrently(coursier_fetch_one_coord(entry, **implicitly()) for entry, _ in declared)
    all_jar_entries = await concurrently(
        list_jar_entries(JarEntriesRequest(classpath_entry.digest, classpath_entry.filenames[0]), **implicitly())
        for classpath_entry in classpath_entries
    )

    in_jars: defaultdict[str, set[Address]] = defaultdict(set)
    for (entry, address), jar_entries in zip(declared, all_jar_entries):
        if jar_entries.error is not None:
            logger.warning(
                f"Could not read the JAR of {address} ({entry.coord.to_coord_str()}) to find the Clojure namespaces it "
                f"provides: {jar_entries.error}. No dependency on it will be inferred from the namespaces a file "
                "requires; if it does provide Clojure namespaces, name them in its `packages` field."
            )
            continue
        for namespace in namespaces_for_jar_entries(jar_entries.entries):
            in_jars[namespace].add(address)

    return ClojureNamespaceProviders.create(packages=packages, in_jars=in_jars)


def rules():
    return collect_rules()
