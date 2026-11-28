"""Clojure namespace to JVM artifact mapping.

This module maps Clojure namespaces to the `jvm_artifact` targets that provide them, which is
what lets dependency inference find third-party Clojure libraries.

Two things say what an artifact provides:

- its `packages` field, where the BUILD file states it;
- its JAR, read from the JVM lockfile. This needs nothing beyond `pants generate-lockfiles`.

A `packages` pattern is a claim and wins outright: the JARs are consulted only for a namespace
that no pattern matches. See `ClojureNamespaceProviders`.
"""

from __future__ import annotations

import logging
import tempfile
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from pants.engine.addresses import Address
from pants.engine.fs import PathGlobs
from pants.engine.intrinsics import get_digest_contents, path_globs_to_digest
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import Target
from pants.jvm.dependency_inference.artifact_mapper import AllJvmArtifactTargets
from pants.jvm.resolve.coursier_fetch import (
    CoursierResolvedLockfile,
    coursier_fetch_one_coord,
)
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
from pants_backend_clojure.utils.jar_analyzer import analyze_jar_for_namespaces
from pants_backend_clojure.utils.namespace_parser import munge_namespace

logger = logging.getLogger(__name__)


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


@dataclass(frozen=True)
class ClojureNamespaceMapping:
    """Mapping from Clojure namespaces to the jvm_artifact targets that provide them.

    Attributes:
        providers_per_resolve: Maps resolve name -> the providers of each namespace there.
    """

    providers_per_resolve: FrozenDict[str, ClojureNamespaceProviders]

    def addresses_for_namespace(
        self,
        namespace: str,
        resolve: str,
    ) -> tuple[Address, ...]:
        """Look up which jvm_artifact(s) provide a given Clojure namespace.

        Args:
            namespace: The Clojure namespace to look up (e.g., "clojure.data.json").
            resolve: The JVM resolve name (e.g., "default", "java17").

        Returns:
            Tuple of addresses that provide this namespace. Empty tuple if not found.
            Multiple addresses indicate ambiguity - the namespace is provided by
            multiple artifacts and needs disambiguation.

        Examples:
            >>> mapping.addresses_for_namespace("clojure.data.json", "default")
            (Address("3rdparty/jvm", target_name="data-json"),)

            >>> mapping.addresses_for_namespace("unknown.namespace", "default")
            ()

            >>> mapping.addresses_for_namespace("ring.middleware.cookies", "default")
            # Matches if "ring.**" or "ring.middleware.**" is declared in a `packages` field
            (Address("3rdparty/jvm", target_name="ring-core"),)
        """
        providers = self.providers_per_resolve.get(resolve)
        if providers is None:
            return ()
        return providers.addresses_for_namespace(namespace)


# ============================================================================
# Third-party namespace mapping via automatic JAR analysis
# ============================================================================


@dataclass(frozen=True)
class ThirdPartyClojureNamespaceMappingRequest:
    """Request to build namespace mapping for a resolve by analyzing JARs."""

    resolve_name: str


@dataclass(frozen=True)
class ThirdPartyClojureNamespaceMapping:
    """Mapping of Clojure namespaces to jvm_artifact addresses for a resolve.

    This is the result of analyzing all JARs in a lockfile to discover which
    Clojure namespaces they provide.
    """

    # munged namespace -> addresses (multiple if ambiguous). See `namespace_for_jar_entry`.
    mapping: FrozenDict[str, tuple[Address, ...]]


# ============================================================================
# Namespace claims via the `packages` field on jvm_artifact
# ============================================================================


@dataclass(frozen=True)
class AvailableClojureArtifactPackages:
    """The `packages` patterns declared on jvm_artifact targets.

    A pattern claims the namespaces it matches for its artifact, ahead of anything found in a
    JAR. `my.namespace.**` matches the namespace and all sub-namespaces.
    """

    # Maps (resolve, namespace_pattern) -> addresses
    # Multiple addresses if the same pattern is declared on multiple artifacts
    mapping: FrozenDict[tuple[str, str], tuple[Address, ...]]


@rule(desc="Extract packages from jvm_artifact targets", level=LogLevel.DEBUG)
async def find_clojure_artifact_packages(
    all_jvm_artifact_tgts: AllJvmArtifactTargets,
    jvm: JvmSubsystem,
) -> AvailableClojureArtifactPackages:
    """Extract packages field from jvm_artifact targets for Clojure namespace inference.

    This rule collects all explicitly declared `packages` fields from jvm_artifact
    targets. These declarations take precedence over automatic JAR analysis.

    Example BUILD file:
        jvm_artifact(
            name="cheshire",
            group="cheshire",
            artifact="cheshire",
            version="5.11.0",
            packages=["cheshire.**"],  # Manual namespace declaration
        )
    """
    # Maps (resolve, namespace_pattern) -> list of addresses
    mapping: dict[tuple[str, str], list[Address]] = {}

    for tgt in all_jvm_artifact_tgts:
        packages = tgt[JvmArtifactPackagesField].value
        if not packages:
            # Skip targets without explicit packages field
            continue

        resolve = tgt[JvmResolveField].normalized_value(jvm)

        for package_pattern in packages:
            key = (resolve, package_pattern)
            if key not in mapping:
                mapping[key] = []
            if tgt.address not in mapping[key]:
                mapping[key].append(tgt.address)

    return AvailableClojureArtifactPackages(FrozenDict({key: tuple(addrs) for key, addrs in mapping.items()}))


@rule(desc="Analyzing JARs for Clojure namespaces", level=LogLevel.DEBUG)
async def build_third_party_clojure_namespace_mapping(
    request: ThirdPartyClojureNamespaceMappingRequest,
    jvm: JvmSubsystem,
    all_jvm_artifact_tgts: AllJvmArtifactTargets,
) -> ThirdPartyClojureNamespaceMapping:
    """Build namespace mapping for a resolve by analyzing JARs from the lockfile.

    This rule:
    1. Loads the lockfile for the specified resolve
    2. Fetches all JARs (using Coursier cache)
    3. Analyzes each JAR for Clojure namespaces
    4. Maps discovered namespaces back to jvm_artifact targets by matching coordinates

    An artifact's JAR is read whether or not the artifact sets `packages`. The field is shared
    with Java inference and is often set for one contested namespace, so it cannot be taken as
    a full list of what the artifact provides.
    """
    # Get lockfile path for this resolve
    lockfile_path = jvm.resolves.get(request.resolve_name)
    if not lockfile_path:
        logger.debug(f"No lockfile found for resolve '{request.resolve_name}'")
        return ThirdPartyClojureNamespaceMapping(FrozenDict())

    # Read the lockfile
    try:
        lockfile_digest = await path_globs_to_digest(PathGlobs([lockfile_path]))
        lockfile_contents = await get_digest_contents(lockfile_digest)
        if not lockfile_contents:
            logger.debug(f"Lockfile at {lockfile_path} is empty")
            return ThirdPartyClojureNamespaceMapping(FrozenDict())
    except Exception as e:
        logger.warning(f"Could not read lockfile at {lockfile_path}: {e}")
        return ThirdPartyClojureNamespaceMapping(FrozenDict())

    # Parse lockfile
    try:
        lockfile = CoursierResolvedLockfile.from_serialized(lockfile_contents[0].content)
    except Exception as e:
        logger.warning(f"Could not parse lockfile at {lockfile_path}: {e}")
        return ThirdPartyClojureNamespaceMapping(FrozenDict())

    if not lockfile.entries:
        return ThirdPartyClojureNamespaceMapping(FrozenDict())

    # Build (group, artifact) -> Address lookup from declared jvm_artifact targets.
    # Lockfile entries don't carry pants_address for Coursier-resolved artifacts,
    # so we match by Maven coordinates instead.
    coord_to_address: dict[tuple[str, str], Address] = {}
    resolve_artifact_tgts: list[Target] = []
    for tgt in all_jvm_artifact_tgts:
        resolve = tgt[JvmResolveField].normalized_value(jvm)
        if resolve != request.resolve_name:
            continue
        resolve_artifact_tgts.append(tgt)
        group = tgt[JvmArtifactGroupField].value
        artifact = tgt[JvmArtifactArtifactField].value
        coord_to_address[(group, artifact)] = tgt.address

    # Surface missing local `jar=` files with a precise error before Coursier
    # fails deep inside pants with a cryptic IndexError. Scoped to this resolve's
    # artifacts since this rule runs once per resolve.
    await validate_local_jar_paths(resolve_artifact_tgts)

    # Fetch all JARs using Coursier (uses cache)
    classpath_entries = await concurrently(coursier_fetch_one_coord(entry, **implicitly()) for entry in lockfile.entries)

    # Analyze each JAR for Clojure namespaces
    mapping: dict[str, list[Address]] = {}
    for entry, classpath_entry in zip(lockfile.entries, classpath_entries):
        coord_key = (entry.coord.group, entry.coord.artifact)
        address = coord_to_address.get(coord_key)
        if not address:
            # Transitive dep not declared as a jvm_artifact — skip
            continue

        # Materialize JAR to analyze it
        try:
            jar_contents = await get_digest_contents(classpath_entry.digest)
            if not jar_contents:
                continue

            # Write to temp file and analyze
            with tempfile.NamedTemporaryFile(suffix=".jar", delete=False) as tmp_jar:
                tmp_jar.write(jar_contents[0].content)
                tmp_jar.flush()
                jar_path = Path(tmp_jar.name)

                try:
                    analysis = analyze_jar_for_namespaces(jar_path)
                    for namespace in analysis.namespaces:
                        if namespace not in mapping:
                            mapping[namespace] = []
                        if address not in mapping[namespace]:
                            mapping[namespace].append(address)

                finally:
                    jar_path.unlink(missing_ok=True)

        except Exception as e:
            coord_str = f"{entry.coord.group}:{entry.coord.artifact}:{entry.coord.version}"
            logger.debug(f"Error analyzing JAR for {coord_str}: {e}")
            continue

    return ThirdPartyClojureNamespaceMapping(FrozenDict({ns: tuple(addrs) for ns, addrs in mapping.items()}))


# ============================================================================
# Main mapping rule - combines `packages` claims with JAR analysis
# ============================================================================


@rule(desc="Build Clojure namespace mapping", level=LogLevel.DEBUG)
async def load_clojure_namespace_mapping(
    jvm: JvmSubsystem,
    artifact_packages: AvailableClojureArtifactPackages,
) -> ClojureNamespaceMapping:
    """Build the namespace mapping of every resolve.

    Each resolve gets a `ClojureNamespaceProviders` holding its `packages` patterns and the
    namespaces found in its JARs. The patterns win; see that class for how.
    """
    # Get all resolve names
    resolve_names = list(jvm.resolves.keys())

    if not resolve_names:
        return ClojureNamespaceMapping(providers_per_resolve=FrozenDict())

    # Build third-party mappings for all resolves in parallel
    third_party_mappings = await concurrently(
        build_third_party_clojure_namespace_mapping(
            ThirdPartyClojureNamespaceMappingRequest(resolve_name),
            **implicitly(),
        )
        for resolve_name in resolve_names
    )

    packages_per_resolve: dict[str, dict[str, tuple[Address, ...]]] = {resolve_name: {} for resolve_name in resolve_names}
    for (resolve, pattern), addresses in artifact_packages.mapping.items():
        if resolve in packages_per_resolve:
            packages_per_resolve[resolve][pattern] = addresses

    return ClojureNamespaceMapping(
        providers_per_resolve=FrozenDict(
            {
                resolve_name: ClojureNamespaceProviders.create(
                    packages=packages_per_resolve[resolve_name], in_jars=third_party_mapping.mapping
                )
                for resolve_name, third_party_mapping in zip(resolve_names, third_party_mappings)
            }
        )
    )


def rules():
    return collect_rules()
