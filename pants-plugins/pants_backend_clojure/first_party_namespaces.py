"""Which first-party targets provide which Clojure namespace.

Dependency inference looks each required namespace up here. The map is built from what the
files declare, as read by clj-kondo, not from their paths alone.

It is deliberately not registered with Pants' JVM `FirstPartyMappingRequest` union: that feeds
the symbol mapping every JVM language shares, and would make Java and Scala inference run
clj-kondo over every Clojure file.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from pants.core.util_rules.source_files import SourceFilesRequest, determine_source_files
from pants.engine.addresses import Address
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import AllTargets, Targets
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmResolveField
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel

from pants_backend_clojure.namespace_analysis import (
    ClojureNamespaceAnalysisRequest,
    analyze_clojure_namespaces,
)
from pants_backend_clojure.target_types import ClojureSourceField
from pants_backend_clojure.utils.namespace_parser import namespace_to_paths


class AllClojureTargets(Targets):
    """Every target in the project that holds a Clojure source file in a JVM resolve.

    That is every `clojure_source` and `clojure_test` target.
    """


@rule(desc="Find all Clojure targets in project", level=LogLevel.DEBUG)
async def find_all_clojure_targets(all_targets: AllTargets) -> AllClojureTargets:
    # ClojureTestSourceField subclasses ClojureSourceField, so this takes in test targets too.
    return AllClojureTargets(tgt for tgt in all_targets if tgt.has_field(ClojureSourceField) and tgt.has_field(JvmResolveField))


@dataclass(frozen=True)
class FirstPartyClojureNamespacesRequest:
    """Request the first-party namespaces of one resolve.

    Per resolve, so that a repo with several resolves only analyses the files of the one in use.
    """

    resolve: str


@dataclass(frozen=True)
class FirstPartyClojureNamespaces:
    """The namespaces the Clojure targets of one resolve provide.

    More than one address for a namespace means it is ambiguous: two files provide it, or two
    targets own the file that does.
    """

    # Maps namespace -> addresses of the targets that provide it, sorted.
    mapping: FrozenDict[str, tuple[Address, ...]]

    def addresses_for_namespace(self, namespace: str) -> tuple[Address, ...]:
        return self.mapping.get(namespace, ())


def provides_namespace(file_path: str, namespace: str) -> bool:
    """Whether a file that declares `namespace` is the file `require` would load for it.

    `require` finds a namespace by path, relative to a classpath root: `my-app.core` is
    `my_app/core.clj` or `.cljc`. A file that declares a namespace but sits elsewhere is never
    loaded by a `require` of it, so it does not provide it. The file's source root is not
    consulted; the path only has to end with the namespace's path.
    """
    return any(file_path == candidate or file_path.endswith(f"/{candidate}") for candidate in namespace_to_paths(namespace))


@rule(desc="Map first-party Clojure namespaces to targets", level=LogLevel.DEBUG)
async def map_first_party_clojure_namespaces(
    request: FirstPartyClojureNamespacesRequest,
    clojure_targets: AllClojureTargets,
    jvm: JvmSubsystem,
) -> FirstPartyClojureNamespaces:
    targets = [tgt for tgt in clojure_targets if tgt[JvmResolveField].normalized_value(jvm) == request.resolve]

    # One analysis per file, keyed by that file's snapshot. Dependency inference requests the
    # same thing for the file it is inferring for, so the two share the result. A single
    # clj-kondo run over all the files would have to be redone whenever any of them changed.
    all_source_files = await concurrently(determine_source_files(SourceFilesRequest([tgt[ClojureSourceField]])) for tgt in targets)
    analyses = await concurrently(
        analyze_clojure_namespaces(ClojureNamespaceAnalysisRequest(source_files.snapshot), **implicitly())
        for source_files in all_source_files
    )

    providers: defaultdict[str, set[Address]] = defaultdict(set)
    for tgt, source_files, analysis in zip(targets, all_source_files, analyses):
        for file_path in source_files.files:
            for namespace in analysis.namespace_definitions.get(file_path, ()):
                if provides_namespace(file_path, namespace):
                    providers[namespace].add(tgt.address)

    return FirstPartyClojureNamespaces(FrozenDict({namespace: tuple(sorted(providers[namespace])) for namespace in sorted(providers)}))


def rules():
    return collect_rules()
