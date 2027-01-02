from __future__ import annotations

from pants.core.util_rules.source_files import (
    SourceFilesRequest,
    determine_source_files,
)
from pants.core.util_rules.stripped_source_files import strip_source_roots
from pants.engine.fs import MergeDigests
from pants.engine.intrinsics import merge_digests
from pants.engine.rules import collect_rules, implicitly, rule
from pants.engine.unions import UnionRule
from pants.jvm.classpath import Classpath
from pants.jvm.compile import (
    ClasspathDependenciesRequest,
    ClasspathEntry,
    ClasspathEntryRequest,
    CompileResult,
    FallibleClasspathEntry,
    compile_classpath_entries,
)
from pants.util.logging import LogLevel

from pants_backend_clojure.config import CLOJURE_SOURCE_EXTENSIONS
from pants_backend_clojure.git_dependencies import ClojureGitDepFieldSet
from pants_backend_clojure.target_types import (
    ClojureFieldSet,
    ClojureGeneratorFieldSet,
    ClojureSourceField,
)


class CompileClojureSourceRequest(ClasspathEntryRequest):
    # The first two are for tests as well, whose source fields are kinds of theirs.
    field_sets = (
        ClojureFieldSet,
        ClojureGeneratorFieldSet,
        ClojureGitDepFieldSet,
    )


def without_sources(classpath: Classpath, *, prefix: str = "") -> list[str]:
    """The entries of `classpath` without the Clojure source files, which are no use to a JVM."""
    return [name for name in classpath.args(prefix=prefix) if not name.endswith(CLOJURE_SOURCE_EXTENSIONS)]


@rule(desc="Compile Clojure sources (runtime compilation)", level=LogLevel.DEBUG)
async def compile_clojure_source(
    request: CompileClojureSourceRequest,
) -> FallibleClasspathEntry:
    """The sources as they are, and what they depend on: Clojure compiles them when it loads them."""
    # Get compiled dependencies
    fallible_result = await compile_classpath_entries(**implicitly(ClasspathDependenciesRequest(request)))

    direct_dependency_classpath_entries = fallible_result.if_all_succeeded()

    if direct_dependency_classpath_entries is None:
        return FallibleClasspathEntry(
            description=str(request.component),
            result=CompileResult.DEPENDENCY_FAILED,
            output=None,
            exit_code=1,
        )

    # For generator targets with no sources, just pass through dependencies
    members_with_sources = [t for t in request.component.members if t.has_field(ClojureSourceField)]

    if not members_with_sources:
        # Generator target - merge all dependency digests
        merged_digest = await merge_digests(
            MergeDigests([cpe.digest for cpe in direct_dependency_classpath_entries]),
        )
        classpath_entry = ClasspathEntry.merge(merged_digest, direct_dependency_classpath_entries)
        return FallibleClasspathEntry(
            description=str(request.component),
            result=CompileResult.SUCCEEDED,
            output=classpath_entry,
            exit_code=0,
        )

    # Get source files for targets with sources
    source_files = await determine_source_files(
        SourceFilesRequest(
            (t.get(ClojureSourceField) for t in members_with_sources),
            for_sources_types=(ClojureSourceField,),
            enable_codegen=True,
        ),
    )

    # By their source roots, where Clojure looks for a namespace: example/core_test.clj, and not
    # projects/example/test/example/core_test.clj. Whoever takes this into a sandbox puts the directory of the sources
    # on the classpath, and not the files (see `without_sources`). They are named for Pants' own `deploy_jar`, which cannot
    # package Clojure code: it stops at a file that is no JAR, and would otherwise write a jar without the code.
    stripped_sources = await strip_source_roots(source_files)
    classpath_entry = ClasspathEntry(
        stripped_sources.snapshot.digest,
        filenames=stripped_sources.snapshot.files,
        dependencies=direct_dependency_classpath_entries,
    )

    return FallibleClasspathEntry(
        description=str(request.component),
        result=CompileResult.SUCCEEDED,
        output=classpath_entry,
        exit_code=0,
    )


def rules():
    from pants.jvm.compile import rules as jvm_compile_rules

    return [
        *collect_rules(),
        *jvm_compile_rules(),
        UnionRule(ClasspathEntryRequest, CompileClojureSourceRequest),
    ]
