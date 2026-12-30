"""The source roots of a resolve, for tools outside Pants that are told where the code is."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePath

from pants.backend.java.target_types import JavaSourceField
from pants.core.target_types import ResourceSourceField
from pants.engine.internals.graph import transitive_targets
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import AllTargets, Target, TransitiveTargetsRequest
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmResolveField
from pants.source.source_root import SourceRootsRequest, get_source_roots
from pants.util.logging import LogLevel

from pants_backend_clojure.target_types import ClojureSourceField, ClojureTestSourceField


@dataclass(frozen=True)
class ResolveSourceRootsRequest:
    resolve: str
    # Whether to look for the roots of Java sources as well.
    java: bool = False


@dataclass(frozen=True)
class ResolveSourceRoots:
    """Pants' source roots, those of `[source]` in pants.toml, sorted: paths from the build root.

    They are the directories that `test`, `check`, `package` and the REPL look namespaces up from.
    """

    # Of the resolve's Clojure sources, and of the resources these depend on.
    sources: tuple[str, ...]
    # Of its Clojure tests and the resources those depend on, where not among `sources`.
    tests: tuple[str, ...]
    # Of its first-party Java sources, where they were asked for. They may be among the others too.
    java: tuple[str, ...]


def in_resolve(target: Target, jvm: JvmSubsystem, resolve: str) -> bool:
    return target.has_field(JvmResolveField) and target[JvmResolveField].normalized_value(jvm) == resolve


def _resource_files(targets: Iterable[Target]) -> set[str]:
    return {target[ResourceSourceField].file_path for target in targets if target.has_field(ResourceSourceField)}


@rule(desc="Find the source roots of a JVM resolve", level=LogLevel.DEBUG)
async def find_resolve_source_roots(request: ResolveSourceRootsRequest, all_targets: AllTargets, jvm: JvmSubsystem) -> ResolveSourceRoots:
    of_resolve = [target for target in all_targets if in_resolve(target, jvm, request.resolve)]
    clojure = [target for target in of_resolve if target.has_field(ClojureSourceField)]
    # The source field of a test is a kind of `ClojureSourceField`.
    tests = [target for target in clojure if target.has_field(ClojureTestSourceField)]
    sources = [target for target in clojure if not target.has_field(ClojureTestSourceField)]

    # The resources that the code depends on are on its classpath in Pants, and so their source
    # roots are paths here: `(io/resource "config.edn")` is to find the file in an editor's REPL
    # as it does in `pants repl`. Which resources those are is a matter of dependencies, declared
    # and inferred, since a `resources` target has no resolve of its own.
    of_sources, of_tests = await concurrently(
        transitive_targets(TransitiveTargetsRequest([target.address for target in sources]), **implicitly()),
        transitive_targets(TransitiveTargetsRequest([target.address for target in tests]), **implicitly()),
    )
    source_files = {target[ClojureSourceField].file_path for target in sources} | _resource_files(of_sources.closure)
    test_files = ({target[ClojureSourceField].file_path for target in tests} | _resource_files(of_tests.closure)) - source_files
    java_files = {target[JavaSourceField].file_path for target in of_resolve if request.java and target.has_field(JavaSourceField)}

    roots = await get_source_roots(SourceRootsRequest.for_files([*source_files, *test_files, *java_files]))

    def roots_of(files: Iterable[str]) -> set[str]:
        return {roots.path_to_root[PurePath(file)].path for file in files}

    paths = roots_of(source_files)
    return ResolveSourceRoots(
        sources=tuple(sorted(paths)),
        tests=tuple(sorted(roots_of(test_files) - paths)),
        java=tuple(sorted(roots_of(java_files))),
    )


def rules():
    return collect_rules()
