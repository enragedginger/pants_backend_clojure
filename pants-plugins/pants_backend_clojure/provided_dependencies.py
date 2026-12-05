"""What the `provided` field of a `clojure_deploy_jar` leaves out of the jar.

The rule, for targets and for lockfile coordinates alike: the jar holds what is reachable from
the deploy jar without passing through a provided target. Whatever is reachable only through a
provided target is left out, along with the provided targets themselves.

So a provided target does not take with it what the rest of the application uses too: the
Clojure runtime above all, which every Clojure target depends on.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from pants.base.glob_match_error_behavior import GlobMatchErrorBehavior
from pants.core.target_types import GenericTarget
from pants.engine.addresses import Address, Addresses
from pants.engine.fs import PathGlobs
from pants.engine.internals.graph import (
    resolve_targets,
    resolve_unparsed_address_inputs,
    transitive_targets,
)
from pants.engine.intrinsics import path_globs_to_digest
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import (
    Dependencies,
    DependenciesRequest,
    DepsTraversalBehavior,
    ShouldTraverseDepsPredicate,
    SpecialCasedDependencies,
    Target,
    TransitiveTargetsRequest,
)
from pants.jvm.resolve.coursier_fetch import CoursierLockfileEntry, get_coursier_lockfile_for_resolve
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmArtifactArtifactField, JvmArtifactGroupField
from pants.util.ordered_set import FrozenOrderedSet

from pants_backend_clojure.target_types import ClojureProvidedDependenciesField

logger = logging.getLogger(__name__)

# A lockfile coordinate without its version: (group, artifact). `provided` ignores versions.
_Coord = tuple[str, str]


@dataclass(frozen=True)
class ProvidedDependencies:
    """What a deploy jar's `provided` field leaves out of the jar.

    Attributes:
        roots: The provided targets themselves. A target generator named in `provided` is here
            as the targets it generates, which is what other targets depend on; a generic
            `target` is here with the targets it groups.
        addresses: Every target left out: the roots, and the targets reachable only through
            them. First-party targets among these are compiled against but not packaged:
            Clojure sources as sources, and other targets (Java, resources) as the JARs Pants
            builds from them.
        coordinates: The (group, artifact) of every lockfile entry left out. Packaging does not
            go by these: a JAR is left out by its exact file name, from `lockfile_entries`.
        lockfile_entries: Those lockfile entries. `file_name` is the name the JAR has on the
            classpath.
    """

    roots: FrozenOrderedSet[Address]
    addresses: FrozenOrderedSet[Address]
    coordinates: FrozenOrderedSet[_Coord]
    lockfile_entries: tuple[CoursierLockfileEntry, ...]


_NOTHING_PROVIDED = ProvidedDependencies(FrozenOrderedSet(), FrozenOrderedSet(), FrozenOrderedSet(), ())


@dataclass(frozen=True)
class ResolveProvidedDependenciesRequest:
    """Request for what `field`, the `provided` field of the deploy jar at `address`, leaves out."""

    address: Address
    field: ClojureProvidedDependenciesField
    resolve_name: str | None


@dataclass(frozen=True)
class _StopAtProvidedRoots(ShouldTraverseDepsPredicate):
    """Traverse dependencies as usual, but not those of a provided root.

    A walk with this predicate reaches the roots and goes no further through them, so what it
    returns, less the roots, is what is reachable without passing through one.
    """

    roots: frozenset[Address]

    def __call__(self, target: Target, field: Dependencies | SpecialCasedDependencies) -> DepsTraversalBehavior:
        if target.address in self.roots or not isinstance(field, Dependencies):
            return DepsTraversalBehavior.EXCLUDE
        return DepsTraversalBehavior.INCLUDE


def _coord_of(target: Target) -> _Coord | None:
    if not target.has_field(JvmArtifactGroupField):
        return None
    group, artifact = target[JvmArtifactGroupField].value, target[JvmArtifactArtifactField].value
    return (group, artifact) if group and artifact else None


def _key(coord) -> _Coord:
    return (coord.group, coord.artifact)


def _by_coordinate(entries: Iterable[CoursierLockfileEntry]) -> dict[_Coord, list[CoursierLockfileEntry]]:
    by_coord: dict[_Coord, list[CoursierLockfileEntry]] = {}
    for entry in entries:
        by_coord.setdefault(_key(entry.coord), []).append(entry)
    return by_coord


def _dependencies_of(
    by_coord: Mapping[_Coord, list[CoursierLockfileEntry]], coord: _Coord, *, listed: bool = True, direct: bool = True
) -> set[_Coord]:
    """A coordinate's dependencies as its lockfile entries give them, in either or both fields."""
    found: set[_Coord] = set()
    for entry in by_coord.get(coord, ()):
        if direct:
            found.update(_key(dependency) for dependency in entry.direct_dependencies)
        if listed:
            found.update(_key(dependency) for dependency in entry.dependencies)
    return found


def _closure(by_coord: Mapping[_Coord, list[CoursierLockfileEntry]], starts: Iterable[_Coord]) -> set[_Coord]:
    """`starts` and everything under them, by either field."""
    closure: set[_Coord] = set()
    todo = list(starts)
    while todo:
        coord = todo.pop()
        if coord not in closure:
            closure.add(coord)
            todo.extend(_dependencies_of(by_coord, coord))
    return closure


def lockfile_coordinates_left_out(
    entries: Iterable[CoursierLockfileEntry],
    *,
    kept: Iterable[_Coord],
    roots: Iterable[_Coord],
    provided_only: Iterable[_Coord] = (),
) -> set[_Coord]:
    """Which lockfile coordinates `provided` leaves out.

    Args:
        entries: The lockfile's entries.
        kept: Coordinates of the `jvm_artifact` targets the jar keeps.
        roots: Coordinates of the `jvm_artifact` targets named in `provided`.
        provided_only: Coordinates of `jvm_artifact` targets that are not provided themselves
            but are reachable only through provided targets.

    A coordinate is left out if it is a root, or if it is among the dependencies of a root or of
    a `provided_only` artifact and cannot be reached from a kept artifact without passing
    through a root.

    Lockfiles written by Coursier 2.1.24 and older (Pants 2.33's default) can have holes: an
    entry's `dependencies`, meant to be its whole transitive closure, may lack some. The cost of
    getting this wrong is not even: a JAR kept that could have been left out makes the jar
    bigger, and a JAR left out that was needed makes it fail when it runs. So both fields are
    used to keep, never to leave out more:

    - Only a root, or something in the closure of a root or `provided_only` artifact, can be
      left out. Whatever is outside all of those is kept without further question.
    - From each kept artifact the walk follows `directDependencies`, never entering a root.
    - Where a kept entry's listed closure holds no root, there is nothing under it to stop at,
      so the whole listed closure is kept as well, whatever the direct edges say.
    """
    by_coord = _by_coordinate(entries)
    root_coords = set(roots)

    # Everything that could be left out: the roots, the provided-only artifacts, and all that
    # is under any of them.
    candidates = _closure(by_coord, [*root_coords, *provided_only])

    # Everything a kept artifact reaches without passing through a root.
    reached: set[_Coord] = set()
    todo = [coord for coord in kept if coord not in root_coords]
    while todo:
        coord = todo.pop()
        if coord in reached:
            continue
        reached.add(coord)
        listed_closure = _dependencies_of(by_coord, coord, direct=False)
        if not listed_closure & root_coords:
            todo.extend(listed_closure)
        todo.extend(_dependencies_of(by_coord, coord, listed=False) - root_coords)

    return candidates - reached


def lockfile_entries_with_missing_links(entries: Iterable[CoursierLockfileEntry]) -> list[_Coord]:
    """The entries whose `dependencies` lists less than their `directDependencies` lead to.

    `dependencies` is meant to be the whole transitive closure. Coursier 2.1.24 and older can
    leave some of it out. So can a correct lockfile: where a library's POM excludes a dependency
    of one of its own dependencies, that dependency's entry lacks what was excluded, while the
    direct links still lead there. The two cannot be told apart from the lockfile.

    An entry that is part of a dependency cycle (it is under itself, as each of Clojure's three
    artifacts is) is not judged. Those versions of Coursier shorten the lists of the members of
    a cycle, Clojure's included, so nearly every lockfile would be flagged; and what is missing
    there is another member of the same cycle, which the direct links reach anyway.
    """
    by_coord = _by_coordinate(entries)
    short: list[_Coord] = []
    for coord in sorted(by_coord):
        reached: set[_Coord] = set()
        todo = list(_dependencies_of(by_coord, coord, listed=False))
        while todo:
            dependency = todo.pop()
            if dependency not in reached:
                reached.add(dependency)
                todo.extend(_dependencies_of(by_coord, dependency, listed=False))
        if coord not in reached and reached - _dependencies_of(by_coord, coord, direct=False):
            short.append(coord)
    return short


@dataclass(frozen=True)
class _ProvidedLockfileRequest:
    resolve_name: str
    lockfile_path: str


@dataclass(frozen=True)
class _ProvidedLockfile:
    entries: tuple[CoursierLockfileEntry, ...]


@rule
async def load_lockfile_for_provided(request: _ProvidedLockfileRequest) -> _ProvidedLockfile:
    """Load a resolve's lockfile for working out what `provided` leaves out.

    A rule of its own so that a lockfile whose links do not add up is warned about once, not
    once for every deploy jar in the resolve: only a deploy jar that sets `provided` asks.
    """
    digest = await path_globs_to_digest(
        PathGlobs(
            [request.lockfile_path],
            glob_match_error_behavior=GlobMatchErrorBehavior.error,
            description_of_origin=f"the resolve `{request.resolve_name}` from `[jvm].resolves`",
        )
    )
    lockfile = await get_coursier_lockfile_for_resolve(CoursierResolveKey(request.resolve_name, request.lockfile_path, digest))

    short = lockfile_entries_with_missing_links(lockfile.entries)
    if short:
        examples = ", ".join(f"{group}:{artifact}" for group, artifact in short[:3])
        logger.warning(
            f"In the lockfile `{request.lockfile_path}` of the resolve `{request.resolve_name}`, {len(short)} of the entries list "
            f"fewer dependencies than their direct dependencies lead to (for example {examples}). `provided` works out what to "
            "leave out of a jar from those lists, and keeps a JAR where they disagree. There are two known causes. A lockfile "
            "generated by Coursier v2.1.24 or older can drop links: regenerating it with v2.1.25 or newer fixes that, and the "
            'pants-backend-clojure README shows the `[coursier]` configuration under "Known Issues". Or a library excludes a '
            "dependency of one of its own dependencies in its POM: then the lockfile is right, regenerating it changes nothing, "
            "and this warning can be ignored (`[GLOBAL].ignore_warnings` silences it)."
        )
    return _ProvidedLockfile(lockfile.entries)


async def _targets_named_by(address: Address) -> tuple[Target, ...]:
    """The targets one entry of `provided` stands for.

    A target generator stands for the targets it generates, which are what other targets depend
    on. A generic `target` stands for itself and for the targets it groups: it is an alias, and
    the things it names are reached by other paths than through it.
    """
    found: dict[Address, Target] = {}
    todo = list(await resolve_targets(**implicitly({Addresses([address]): Addresses})))
    while todo:
        target = todo.pop()
        if target.address in found:
            continue
        found[target.address] = target
        if isinstance(target, GenericTarget):
            todo.extend(await resolve_targets(**implicitly(DependenciesRequest(target[Dependencies]))))
    return tuple(found.values())


def _warn_about_entries_without_effect(deploy_jar: Address, entries_without_effect: Iterable[Address]) -> None:
    for address in sorted(entries_without_effect):
        logger.warning(
            f"The `provided` field of {deploy_jar} names {address}, which the jar would not contain anyway: nothing "
            f"{deploy_jar} depends on leads to it. `provided` leaves out things the jar would otherwise hold, so this "
            "entry has no effect. If the code needs it to compile, add it to `dependencies` as well; otherwise remove it."
        )


@rule
async def resolve_provided_dependencies(
    request: ResolveProvidedDependenciesRequest,
    jvm: JvmSubsystem,
) -> ProvidedDependencies:
    """Work out what a deploy jar's `provided` field leaves out of the jar.

    See the module docstring for the rule. It is applied to targets with one extra walk of
    the deploy jar's dependencies that does not go through the provided targets, and to
    lockfile coordinates by `lockfile_coordinates_left_out`.
    """
    if not request.field.value:
        return _NOTHING_PROVIDED

    provided_addresses = await resolve_unparsed_address_inputs(request.field.to_unparsed_address_inputs(), **implicitly())
    named_by = dict(zip(provided_addresses, await concurrently(_targets_named_by(address) for address in provided_addresses), strict=True))
    root_targets = list({target.address: target for targets in named_by.values() for target in targets}.values())
    roots = frozenset(target.address for target in root_targets)

    everything, without_passing_roots = await concurrently(
        transitive_targets(TransitiveTargetsRequest([request.address]), **implicitly()),
        transitive_targets(
            TransitiveTargetsRequest([request.address], should_traverse_deps_predicate=_StopAtProvidedRoots(roots)),
            **implicitly(),
        ),
    )
    kept_targets = [target for target in without_passing_roots.dependencies if target.address not in roots]
    kept = {target.address for target in kept_targets}
    provided_only_targets = [target for target in everything.dependencies if target.address not in kept and target.address not in roots]

    def coords_of(targets: Iterable[Target]) -> set[_Coord]:
        return {coord for target in targets if (coord := _coord_of(target)) is not None}

    root_coords = coords_of(root_targets)
    kept_coords = coords_of(kept_targets)
    provided_only_coords = coords_of(provided_only_targets)
    # The artifacts the jar would hold if nothing were provided, before their own dependencies.
    all_coords = coords_of(everything.dependencies)

    coordinates: set[_Coord] = set()
    lockfile_entries: tuple[CoursierLockfileEntry, ...] = ()
    lockfile_path = jvm.resolves.get(request.resolve_name) if request.resolve_name else None
    if request.resolve_name and lockfile_path and (root_coords or provided_only_coords):
        entries = (await load_lockfile_for_provided(_ProvidedLockfileRequest(request.resolve_name, lockfile_path), **implicitly())).entries
        coordinates = lockfile_coordinates_left_out(entries, kept=kept_coords, roots=root_coords, provided_only=provided_only_coords)
        lockfile_entries = tuple(entry for entry in entries if _key(entry.coord) in coordinates)
        all_coords = _closure(_by_coordinate(entries), all_coords)
    else:
        coordinates = (root_coords | provided_only_coords) - (kept_coords - root_coords)

    # An entry of `provided` has an effect if the jar would otherwise hold something it stands
    # for: a target among the deploy jar's dependencies, or an artifact that another artifact
    # brings in through the lockfile. It is judged as written, so a generator of which only
    # some files are used is not complained about file by file.
    in_closure = {target.address for target in everything.dependencies}
    _warn_about_entries_without_effect(
        request.address,
        (
            address
            for address, targets in named_by.items()
            if not any(target.address in in_closure or _coord_of(target) in all_coords for target in targets)
        ),
    )

    return ProvidedDependencies(
        roots=FrozenOrderedSet(sorted(roots)),
        addresses=FrozenOrderedSet(sorted(roots | {target.address for target in provided_only_targets})),
        coordinates=FrozenOrderedSet(sorted(coordinates)),
        lockfile_entries=lockfile_entries,
    )


def rules():
    return collect_rules()
