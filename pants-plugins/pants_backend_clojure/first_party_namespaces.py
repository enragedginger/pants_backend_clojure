"""Which first-party targets provide which Clojure namespace.

Dependency inference looks each required namespace up here. The map is built from what the
files declare, as read by clj-kondo, not from their paths alone.

It is deliberately not registered with Pants' JVM `FirstPartyMappingRequest` union: that feeds
the symbol mapping every JVM language shares, and would make Java and Scala inference run
clj-kondo over every Clojure file.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePath

from pants.core.util_rules.source_files import SourceFilesRequest, determine_source_files
from pants.engine.addresses import Address
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import AllTargets, Targets
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmResolveField
from pants.source.source_root import SourceRootConfig, SourceRootsRequest, get_optional_source_roots
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel

from pants_backend_clojure.namespace_analysis import (
    ClojureNamespaceAnalysisRequest,
    analyze_clojure_namespaces,
)
from pants_backend_clojure.target_types import ClojureSourceField
from pants_backend_clojure.utils.namespace_parser import namespace_to_paths, provides_namespace

logger = logging.getLogger(__name__)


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


def _root_needed(file_path: str, namespace: str) -> str | None:
    """The source root that `file_path` has to be under for `require` to find `namespace` in it.

    None if the path does not end as the namespace's does: no source root would do then.
    """
    for candidate in namespace_to_paths(namespace):
        if file_path == candidate:
            return "."
        if file_path.endswith(f"/{candidate}"):
            return file_path[: -len(candidate) - 1]
    return None


def _source_roots_warning(resolve: str, misfits: list[tuple[str, str, str, str]], root_patterns: tuple[str, ...]) -> str:
    """What to say of files whose source root is not the one their namespace needs.

    `misfits` has, for each: the file, a namespace it declares, the source root Pants has for
    it, and the one from which that namespace would load. `root_patterns` are those of
    `[source]` as they are set.
    """
    examples = "\n".join(
        f"  {file} declares `{namespace}`: Pants has `{has}` for its source root, and it loads only from `{needs}`."
        for file, namespace, has, needs in misfits[:2]
    )
    needed = sorted({needs for _, _, _, needs in misfits})
    listed = ", ".join(needed[:6]) + (f" and {len(needed) - 6} more" if len(needed) > 6 else "")
    one = len(misfits) == 1
    message = (
        f"{len(misfits)} Clojure file{'' if one else 's'} of the resolve `{resolve}` declare{'s' if one else ''} a namespace "
        "that cannot be loaded from the source root Pants has for the file. Clojure finds the file of a namespace by its "
        "path from a source root, so `pants test`, `check`, `package` and `repl` will not find these, though "
        f"dependencies on them are inferred.\n\n{examples}\n\n"
        f"The source roots that are needed: {listed}.\n\n"
        "Pants takes for a file's source root the nearest directory above it that matches `[source].root_patterns` in "
        "pants.toml or holds a file named in `[source].marker_filenames`."
    )
    # Where the root Pants has is above the one needed, Pants has not been told of the one
    # needed, and naming it mends it. Where it is below, something makes a root of a directory
    # that is part of the namespace, and no pattern added would change that.
    #
    # What is suggested is to be put in place of what is set, so it has what is set in it: a
    # pattern taken away would leave files that load today with another root, or with none.
    if all(has == "." or needs.startswith(f"{has}/") for _, _, has, needs in misfits):
        names = sorted({PurePath(needs).name for needs in needed})
        if root_patterns == tuple(SourceRootConfig.DEFAULT_ROOT_PATTERNS):
            kept = ["/", "src"]
            message += (
                " Unless told otherwise it knows the root of the repository and a directory named `src` for source "
                "roots (and `src/java` and the like), and not, for example, one named `test`. What is set in "
                "`root_patterns` replaces those defaults, so keep the ones you use:"
            )
        else:
            kept = list(root_patterns)
            message += " To add these to the patterns that are set:"
        quoted = ", ".join(f'"{pattern}"' for pattern in [*kept, *(name for name in names if name not in kept)])
        message += f" `root_patterns = [{quoted}]`."
    return message + " `pants roots` lists the source roots Pants has found."


@rule(desc="Map first-party Clojure namespaces to targets", level=LogLevel.DEBUG)
async def map_first_party_clojure_namespaces(
    request: FirstPartyClojureNamespacesRequest,
    clojure_targets: AllClojureTargets,
    jvm: JvmSubsystem,
    source_root_config: SourceRootConfig,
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
    # For each file that provides a namespace: the source roots that would do, each with a
    # namespace of the file that it would do for.
    roots_needed: dict[str, dict[str, str]] = {}
    for tgt, source_files, analysis in zip(targets, all_source_files, analyses, strict=True):
        for file_path in source_files.files:
            for namespace in analysis.namespace_definitions.get(file_path, ()):
                if provides_namespace(file_path, namespace):
                    providers[namespace].add(tgt.address)
                    needed = _root_needed(file_path, namespace)
                    if needed is not None:
                        roots_needed.setdefault(file_path, {}).setdefault(needed, namespace)

    # A file is taken for the provider of a namespace when its path ends as the namespace's
    # does, whatever its source root. `require` is not so forgiving: the path has to be the
    # namespace's from a source root on. Where Pants has another root for the file, dependencies
    # on it are inferred and it loads nowhere. That is the mistake a repository makes that has
    # not told Pants of its source roots, and it is said here, once for the resolve, because this
    # is what every goal that loads code comes through.
    #
    # A file that Pants has no source root for at all is left to the goals that need one.
    if roots_needed:
        source_roots = await get_optional_source_roots(SourceRootsRequest.for_files(roots_needed))
        misfits = []
        for file_path in sorted(roots_needed):
            source_root = source_roots.path_to_optional_root[PurePath(file_path)].source_root
            needed_by = roots_needed[file_path]
            if source_root is not None and source_root.path not in needed_by:
                needed, namespace = next(iter(needed_by.items()))
                misfits.append((file_path, namespace, source_root.path, needed))
        if misfits:
            logger.warning(_source_roots_warning(request.resolve, misfits, tuple(source_root_config.root_patterns)))

    return FirstPartyClojureNamespaces(FrozenDict({namespace: tuple(sorted(providers[namespace])) for namespace in sorted(providers)}))


def rules():
    return collect_rules()
