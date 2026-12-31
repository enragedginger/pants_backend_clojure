"""`pants export` of a JVM resolve: its JARs, and a classpath for editors and other tools.

`pants export --resolve=<resolve>` writes `dist/export/jvm/<resolve>/`: every JAR of the resolve's
lockfile, and a file named `classpath` that has the resolve's source roots and those JARs as one
line, as `java -cp` takes it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from pants.base.build_root import BuildRoot
from pants.core.goals.export import ExportError, ExportRequest, ExportResult, ExportResults, ExportSubsystem
from pants.core.util_rules.distdir import DistDir
from pants.engine.fs import EMPTY_DIGEST, CreateDigest, FileContent, MergeDigests, PathGlobs
from pants.engine.intrinsics import create_digest, merge_digests, path_globs_to_digest
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.unions import UnionRule
from pants.jvm.dependency_inference.artifact_mapper import AllJvmArtifactTargets
from pants.jvm.resolve.common import ArtifactRequirement
from pants.jvm.resolve.coursier_fetch import ResolvedClasspathEntries, coursier_fetch_lockfile, get_coursier_lockfile_for_resolve
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.resolve.lockfile_metadata import LockfileContext
from pants.jvm.subsystems import JvmSubsystem
from pants.util.logging import LogLevel
from pants.util.strutil import pluralize

from pants_backend_clojure import resolve_source_roots
from pants_backend_clojure.git_dependencies import GitLibraryError
from pants_backend_clojure.jvm_artifact_validation import validate_local_jar_paths
from pants_backend_clojure.resolve_source_roots import ResolveSourceRootsRequest, find_resolve_source_roots, in_resolve

CLASSPATH_FILE = "classpath"


@dataclass(frozen=True)
class ExportJvmClasspathsRequest(ExportRequest):
    pass


@dataclass(frozen=True)
class _ExportJvmClasspathRequest:
    resolve: str


@dataclass(frozen=True)
class _ResolveJarsRequest:
    resolve: str


@dataclass(frozen=True)
class _ResolveJars:
    entries: ResolvedClasspathEntries
    lockfile_is_outdated: bool


@rule(desc="Fetch the JARs of a JVM resolve", level=LogLevel.DEBUG)
async def fetch_resolve_jars(request: _ResolveJarsRequest, jvm: JvmSubsystem, all_artifacts: AllJvmArtifactTargets) -> _ResolveJars:
    """Every artifact of a resolve's lockfile. What goes wrong is said to be about that resolve."""
    resolve = request.resolve
    lockfile_path = jvm.resolves[resolve]
    lockfile_of_resolve = f"The lockfile `{lockfile_path}` of the resolve `{resolve}`"
    generate = f"Run `pants generate-lockfiles --resolve={resolve}`"

    lockfile_digest = await path_globs_to_digest(PathGlobs([lockfile_path]))
    if lockfile_digest == EMPTY_DIGEST:
        raise ExportError(f"{lockfile_of_resolve} does not exist. {generate} to generate it.")
    try:
        lockfile = await get_coursier_lockfile_for_resolve(CoursierResolveKey(resolve, lockfile_path, lockfile_digest))
    except Exception as e:
        raise ExportError(f"{lockfile_of_resolve} cannot be read ({type(e).__name__}: {e}). {generate} to generate it again.") from e

    # Other goals compare the lockfile with each artifact as they come to use it, and stop. Here
    # nothing is built, and an editor is better off with the JARs of an old lockfile than with
    # none, where they can still be had.
    declared = [target for target in all_artifacts if in_resolve(target, jvm, resolve)]
    requirements = [ArtifactRequirement.from_jvm_artifact_target(target) for target in declared]
    lockfile_is_outdated = bool(lockfile.metadata and not lockfile.metadata.is_valid_for(requirements, LockfileContext.USER))
    try:
        await validate_local_jar_paths(declared)
        entries = await coursier_fetch_lockfile(lockfile)
    except GitLibraryError:
        raise  # It says what to do, and that is not to generate the lockfile again.
    except Exception as e:
        # For an artifact with `jar=`, Pants goes by the target that the lockfile names, and says
        # of one that is gone or has another JAR now only which address or checksum was wrong.
        raise ExportError(
            f"The JARs of the resolve `{resolve}` could not be fetched ({type(e).__name__}: {e}).\n\n"
            f"If a `jvm_artifact` with `jar=` was moved or removed, or its JAR replaced, `{lockfile_path}` is out of date. {generate}, "
            "and export again."
        ) from e
    return _ResolveJars(entries, lockfile_is_outdated)


@rule(desc="Export the classpath of a JVM resolve", level=LogLevel.DEBUG)
async def export_jvm_classpath(
    request: _ExportJvmClasspathRequest, jvm: JvmSubsystem, build_root: BuildRoot, dist_dir: DistDir
) -> ExportResult:
    resolve = request.resolve
    fetched, roots = await concurrently(
        fetch_resolve_jars(_ResolveJarsRequest(resolve), **implicitly()),
        find_resolve_source_roots(ResolveSourceRootsRequest(resolve, java=True), **implicitly()),
    )

    jars = [name for entry in fetched.entries for name in entry.filenames]
    reldir = os.path.join("jvm", resolve)
    # Absolute paths, so that the file can be used from any directory. `normpath`: a source root
    # that is the build root is `.`, and tools compare these paths as they are written.
    source_roots = dict.fromkeys(
        os.path.normpath(os.path.join(build_root.path, root)) for root in (*roots.sources, *roots.tests, *roots.java)
    )
    jar_directory = os.path.join(build_root.path, dist_dir.relpath, "export", reldir)
    classpath = os.pathsep.join([*source_roots, *(os.path.join(jar_directory, jar) for jar in jars)])

    classpath_digest = await create_digest(CreateDigest([FileContent(CLASSPATH_FILE, f"{classpath}\n".encode())]))
    contents = f"{pluralize(len(source_roots), 'source root')}, {pluralize(len(jars), 'JAR')}"
    description = f"the classpath of the resolve `{resolve}` ({contents})"
    if fetched.lockfile_is_outdated:
        # The goal prints the description on every export. A warning logged here would be seen only
        # once: Pants remembers the result of a rule, and does not run the rule again.
        description += (
            f", which is OUT OF DATE because the `jvm_artifact` targets have changed since `{jvm.resolves[resolve]}` was generated "
            f"(run `pants generate-lockfiles --resolve={resolve}` and export again),"
        )
    return ExportResult(
        description=description,
        reldir=reldir,
        digest=await merge_digests(MergeDigests([classpath_digest, *(entry.digest for entry in fetched.entries)])),
        resolve=resolve,
    )


@rule
async def export_jvm_classpaths(_: ExportJvmClasspathsRequest, export: ExportSubsystem, jvm: JvmSubsystem) -> ExportResults:
    """The JVM's share of the resolves to export.

    This runs for every `pants export`, one of a Python resolve too, so what needs the targets of
    the repository is left to the rule for each resolve. A name that no backend exports is
    reported by the goal.
    """
    resolves = dict.fromkeys(resolve for resolve in export.resolve if resolve in jvm.resolves)
    return ExportResults(
        await concurrently(export_jvm_classpath(_ExportJvmClasspathRequest(resolve), **implicitly()) for resolve in resolves)
    )


def rules():
    return [
        *collect_rules(),
        *resolve_source_roots.rules(),
        UnionRule(ExportRequest, ExportJvmClasspathsRequest),
    ]
