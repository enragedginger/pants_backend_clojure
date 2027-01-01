"""Clojure namespace analysis using clj-kondo.

This module provides a Pants rule that uses clj-kondo to analyze Clojure source files
and extract namespace metadata (namespace name, requires, and Java classes). It properly
uses the Pants-managed clj-kondo ExternalTool rather than relying on a system-installed
binary.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass

from pants.core.util_rules.external_tool import download_external_tool
from pants.engine.fs import CreateDigest, Digest, Directory, MergeDigests, Snapshot
from pants.engine.intrinsics import (
    create_digest,
    execute_process,
    get_digest_contents,
    merge_digests,
)
from pants.engine.platform import Platform
from pants.engine.process import FallibleProcessResult, Process
from pants.engine.rules import collect_rules, implicitly, rule
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel
from pants.util.strutil import pluralize

from pants_backend_clojure.subsystems.clj_kondo import CLJ_KONDO_ENV, CljKondo
from pants_backend_clojure.utils.namespace_parser import provides_namespace


class ClojureNamespaceAnalysisError(Exception):
    """clj-kondo did not produce an analysis that can be used."""


# 0: no lint findings. 2 and 3: findings (warnings, errors); the analysis is printed all the same.
_CLJ_KONDO_ANALYSED_EXIT_CODES = (0, 2, 3)


def _excerpt(output: bytes, limit: int = 2000) -> str:
    text = output.decode(errors="replace").strip()
    if not text:
        return "(empty)"
    if len(text) <= limit:
        return text
    # Both ends: warnings come first and can be many, and what stopped clj-kondo comes last.
    half = limit // 2
    return f"{text[:half]}\n... ({len(text) - 2 * half} more characters) ...\n{text[-half:]}"


# Awaited by the rule below, and so defined above it.
async def _without_clj_kondo_keywords(sources: Digest) -> Digest:
    """Sources in which clj-kondo finds nothing that is meant for it.

    `:clj-kondo/config` on an `ns` form outranks what the process is told, so it could turn a linter
    on, name a hook or have comment blocks read. And clj-kondo copies an ignore hint,
    `#_{:clj-kondo/ignore [...]}`, into its account of a Java class used right after it, which it then
    cannot write as JSON: it stops with "Cannot JSON encode object of class: class
    clojure.core$vec" (seen with 2026.01.19 and 2026.10.20).
    """
    contents = await get_digest_contents(sources)
    if not any(b":clj-kondo" in file.content for file in contents):
        return sources
    return await create_digest(
        CreateDigest(dataclasses.replace(file, content=file.content.replace(b":clj-kondo", b":clj-kondO")) for file in contents)
    )


@dataclass(frozen=True)
class ClojureNamespaceAnalysisRequest:
    """Request to analyze Clojure source files for namespace metadata.

    Uses Snapshot instead of just Digest to preserve file paths in the analysis result.
    clj-kondo is run once on all the files of the snapshot, and has to be run on all of them
    again when one changes. For the files of a whole resolve there is
    `analyze_first_party_clojure_files`, which makes a request for every few of them.
    """

    snapshot: Snapshot  # Source files to analyze (includes paths and digest)


@dataclass(frozen=True)
class ClojureNamespaceAnalysis:
    """Result of clj-kondo analysis on Clojure source files, as Clojure on the JVM reads them.

    What a `.cljc` file declares, requires or imports for ClojureScript alone is left out.

    All file paths are relative paths matching those in the input Snapshot.
    """

    # Maps file path -> namespace name. One name per file: the one `require` loads the file
    # for, which is the one declared at a path that matches the file's (see
    # `provides_namespace`). A file that declares none at its own path gets the first it
    # declares. A file with no `ns` form has no entry.
    namespaces: FrozenDict[str, str]
    # Maps file path -> every namespace the file declares with an `ns` form, in file order. A
    # file with no `ns` form has no entry (`in-ns` is not reported by clj-kondo).
    namespace_definitions: FrozenDict[str, tuple[str, ...]]
    # Maps file path -> tuple of required namespaces
    requires: FrozenDict[str, tuple[str, ...]]
    # Maps file path -> every Java class the file names, whether in an `:import` or by its full
    # name where it is used (`(org.acme.Thing.)`, `org.acme.Thing/CONSTANT`, a type hint, ...).
    # Names are as clj-kondo resolves them: `String` is `java.lang.String`, and a nested class
    # keeps its `$` (`java.util.Map$Entry`). Most are JDK or Clojure classes.
    java_classes: FrozenDict[str, tuple[str, ...]]


@dataclass(frozen=True)
class ClojureNamespaceAnalysisProcess:
    """The clj-kondo process that analyses the files of a ClojureNamespaceAnalysisRequest.

    A product of its own so that tests can run the real process and look at its exit code, which
    decides whether Pants caches the analysis.
    """

    process: Process


@rule
async def clojure_namespace_analysis_process(
    request: ClojureNamespaceAnalysisRequest,
    clj_kondo: CljKondo,
    platform: Platform,
) -> ClojureNamespaceAnalysisProcess:
    downloaded = await download_external_tool(clj_kondo.get_request(platform))
    sources = await _without_clj_kondo_keywords(request.snapshot.digest)
    # The repository's own configuration is not used: it is about linting, and a change to it would
    # have all files analysed again. The directory is empty, and is there because clj-kondo would
    # otherwise look for one in the directories above, where there is only the machine.
    config_directory = await create_digest(CreateDigest([Directory(".clj-kondo")]))
    input_digest = await merge_digests(MergeDigests([sources, downloaded.digest, config_directory]))

    # - No linters: clj-kondo exits with 2 or 3 if it has findings, and Pants only caches a process that
    #   exits with 0.
    # - `.cljc` files are read as Clojure only, and not as ClojureScript too.
    # - Comment blocks are left out. What they require is for the REPL, and would otherwise go into
    #   deploy jars.
    # - Nothing here reads the analysis of vars, and it is most of the output.
    return ClojureNamespaceAnalysisProcess(
        Process(
            argv=[
                downloaded.exe,
                "--lint",
                *request.snapshot.files,
                "--config",
                "{:linters ^:replace {} :cljc {:features ^:replace [:clj]} :skip-comments true"
                " :output {:analysis {:java-class-usages true :var-usages false :var-definitions false} :format :json}}",
            ],
            input_digest=input_digest,
            # Without this a config in the user's home directory could change what is inferred.
            env=CLJ_KONDO_ENV,
            description=f"Analyze {pluralize(len(request.snapshot.files), 'Clojure file')} with clj-kondo",
            level=LogLevel.DEBUG,
        )
    )


def _analysis_in(result: FallibleProcessResult) -> tuple[dict, str | None]:
    """The analysis that clj-kondo printed, or else what went wrong."""
    # 2 and 3 mean lint findings. The linters are off and nothing is known to cause one, but if
    # something does, the analysis is as good, though Pants will not cache it.
    #
    # clj-kondo prints a JSON object with an "analysis" key even for an empty file. Its usage
    # text, printed with exit code 0 when the arguments are wrong, is one example of output that
    # is not that.
    if result.exit_code not in _CLJ_KONDO_ANALYSED_EXIT_CODES:
        return {}, "failed"
    try:
        parsed = json.loads(result.stdout.decode())
    except (json.JSONDecodeError, UnicodeDecodeError):
        parsed = None
    # clj-kondo nests the analysis data under an "analysis" key
    if isinstance(parsed, dict) and isinstance(parsed.get("analysis"), dict):
        return parsed["analysis"], None
    return {}, "printed no analysis"


@rule(desc="Analyze Clojure namespaces with clj-kondo", level=LogLevel.DEBUG)
async def analyze_clojure_namespaces(request: ClojureNamespaceAnalysisRequest) -> ClojureNamespaceAnalysis:
    """Analyze Clojure source files to extract namespace metadata.

    Uses clj-kondo in batch mode to analyze all files in a single invocation.
    File paths in the result match those in the input Snapshot.

    Error Handling:
    - A file clj-kondo cannot read to the end still gets an entry for whatever it could read,
      which normally includes the `ns` form
    - If clj-kondo fails, or does not print a JSON analysis, the rule raises
      ClojureNamespaceAnalysisError with clj-kondo's output
    """
    analysis_process = await clojure_namespace_analysis_process(request, **implicitly())
    result = await execute_process(analysis_process.process, **implicitly())

    # An empty analysis would surface far from here, as missing dependencies or a main namespace
    # that cannot be found, so anything short of a usable analysis is an error.
    analysis, problem = _analysis_in(result)
    if problem:
        raise ClojureNamespaceAnalysisError(
            f"clj-kondo {problem} (exit code {result.exit_code}) while analysing namespaces. One of these files may be the "
            f"cause: {', '.join(request.snapshot.files)}\n\n"
            f"stderr:\n{_excerpt(result.stderr)}\n\n"
            f"stdout:\n{_excerpt(result.stdout)}"
        )

    # Build result mappings using relative file paths
    namespaces: dict[str, str] = {}
    definitions: dict[str, dict[str, None]] = {}  # per file, an insertion-ordered set of names
    requires_dict: dict[str, list[str]] = {}
    java_classes_dict: dict[str, list[str]] = {}

    for ns_def in analysis.get("namespace-definitions", []):
        # clj-kondo returns paths relative to working directory
        definitions.setdefault(ns_def["filename"], {})[ns_def["name"]] = None
    for path, names in definitions.items():
        namespaces[path] = next((name for name in names if provides_namespace(path, name)), next(iter(names)))

    for ns_usage in analysis.get("namespace-usages", []):
        path = ns_usage["filename"]
        requires_dict.setdefault(path, []).append(ns_usage["to"])

    # Every usage counts, not only those clj-kondo marks as an `:import`: a class used by its
    # full name needs its provider on the classpath just the same.
    for java_usage in analysis.get("java-class-usages", []):
        path = java_usage["filename"]
        java_classes_dict.setdefault(path, []).append(java_usage["class"])

    return ClojureNamespaceAnalysis(
        namespaces=FrozenDict(namespaces),
        namespace_definitions=FrozenDict({path: tuple(names) for path, names in definitions.items()}),
        requires=FrozenDict({k: tuple(sorted(set(v))) for k, v in requires_dict.items()}),
        java_classes=FrozenDict({k: tuple(sorted(set(v))) for k, v in java_classes_dict.items()}),
    )


def rules():
    return collect_rules()
