"""Clojure namespace analysis using clj-kondo.

This module provides a Pants rule that uses clj-kondo to analyze Clojure source files
and extract namespace metadata (namespace name, requires, and Java classes). It properly
uses the Pants-managed clj-kondo ExternalTool rather than relying on a system-installed
binary.
"""

from __future__ import annotations

import glob
import json
from dataclasses import dataclass

from pants.core.util_rules.config_files import ConfigFilesRequest, find_config_file
from pants.core.util_rules.external_tool import (
    download_external_tool,
)
from pants.engine.fs import CreateDigest, Digest, DigestSubset, Directory, FileContent, MergeDigests, PathGlobs, Snapshot
from pants.engine.intrinsics import (
    create_digest,
    digest_subset_to_digest,
    digest_to_snapshot,
    execute_process,
    get_digest_contents,
    merge_digests,
)
from pants.engine.platform import Platform
from pants.engine.process import FallibleProcessResult, Process
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel
from pants.util.strutil import pluralize

from pants_backend_clojure.subsystems.clj_kondo import CLJ_KONDO_ENV, CljKondo
from pants_backend_clojure.utils.namespace_parser import provides_namespace


class ClojureNamespaceAnalysisError(Exception):
    """clj-kondo did not produce an analysis that can be used."""


# 0: no lint findings. 2 and 3: findings (warnings, errors); the analysis is printed all the same.
_CLJ_KONDO_ANALYSED_EXIT_CODES = (0, 2, 3)


def _summarise(files: tuple[str, ...], limit: int = 10) -> str:
    shown = ", ".join(files[:limit])
    return shown if len(files) <= limit else f"{shown} and {len(files) - limit} more"


def _excerpt(output: bytes, limit: int = 2000) -> str:
    text = output.decode(errors="replace").strip()
    if not text:
        return "(empty)"
    if len(text) <= limit:
        return text
    # Both ends: warnings come first and can be many, and what stopped clj-kondo comes last.
    half = limit // 2
    return f"{text[:half]}\n... ({len(text) - 2 * half} more characters) ...\n{text[-half:]}"


# Keywords that make clj-kondo do what an analysis must not, each with one of the same length that
# means nothing to it.
_IGNORE_HINT = {b":clj-kondo/ignore": b":clj-kondo/ignorE"}
_CONFIG_ABOUT_LINTING = {
    b":linters": b":linterS",
    b":hooks": b":hookS",
    b":skip-comments": b":skip-commentS",
}


def _silenced(path: str, content: bytes) -> bytes:
    """A source or config file with the parts that are about linting made meaningless to clj-kondo.

    - `#_{:clj-kondo/ignore [...]}`: clj-kondo copies such a hint into its account of a Java class
      used right after it, and then cannot write the list of linters as JSON: it stops with
      "Cannot JSON encode object of class: class clojure.core$vec" and prints no analysis (seen
      with 2026.01.19 and 2026.10.20).
    - Linters, hooks and `:skip-comments` in configuration. Set for one namespace, call or tag
      (`:config-in-ns`, `:config-in-call`, `:config-in-tag`, or `:clj-kondo/config` on an `ns`
      form), they are merged over the config that the process gives clj-kondo. So they could turn
      a linter on, name a hook that is not in the sandbox, or have comment blocks read. The first
      two make clj-kondo exit 2 or 3, which Pants does not cache.

    The rest of the configuration stays, wherever it is set: `:lint-as` says which macros import
    classes or require namespaces, and so has a say in what a file depends on.
    """
    keywords = dict(_IGNORE_HINT)
    # A source file can hold configuration only by naming clj-kondo. In others these are keywords
    # of the program, and no concern of this.
    if path.endswith(".edn") or b"clj-kondo" in content:
        keywords.update(_CONFIG_ABOUT_LINTING)
    for keyword, nothing in keywords.items():
        content = content.replace(keyword, nothing)
    return content


# Awaited by the rule below, and so defined above it.
async def _without_what_is_about_linting(digest: Digest) -> Digest:
    contents = await get_digest_contents(digest)
    silenced = [FileContent(file.path, _silenced(file.path, file.content), is_executable=file.is_executable) for file in contents]
    if all(new.content == file.content for new, file in zip(silenced, contents, strict=True)):
        return digest
    return await create_digest(CreateDigest(silenced))


@dataclass(frozen=True)
class ClojureNamespaceAnalysisRequest:
    """Request to analyze Clojure source files for namespace metadata.

    Uses Snapshot instead of just Digest to preserve file paths in the analysis result.
    clj-kondo is run once on all the files of the snapshot, and has to be run on all of them
    again when one changes. For the files of a whole resolve there is
    `analyze_first_party_clojure_files`, which makes a request for every few of them.
    """

    snapshot: Snapshot  # Source files to analyze (includes paths and digest)


def _read_by_clojure(entry: dict) -> bool:
    """Whether an entry of clj-kondo's analysis describes the file as Clojure on the JVM reads it.

    clj-kondo can read a `.cljc` file as Clojure and as ClojureScript, and reports each reading
    with `"lang": "clj"` or `"lang": "cljs"`: what is inside `#?(:cljs ...)`, a `:require-macros`
    clause included, appears only with `cljs`, and anything outside a reader conditional appears
    with both. For a `.clj` file, namespace definitions and usages carry no `lang`, while Java
    class usages carry `clj`.

    The rule asks clj-kondo for the Clojure reading alone (see the process's `--config`), so
    this is a second guard: nothing marked for another language is taken for JVM code.
    """
    return entry.get("lang", "clj") == "clj"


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
    # Download clj-kondo binary
    downloaded = await download_external_tool(clj_kondo.get_request(platform))

    # Find config files if discovery is enabled
    config_files = await find_config_file(
        ConfigFilesRequest(
            discovery=clj_kondo.config_discovery,
            check_existence=[".clj-kondo/config.edn"],
        ),
    )

    sources, config = await concurrently(
        _without_what_is_about_linting(request.snapshot.digest),
        _without_what_is_about_linting(config_files.snapshot.digest),
    )

    # clj-kondo looks for a `.clj-kondo` directory where it runs, and failing that in every
    # directory above. One that it finds above, it takes its configuration from and keeps its
    # cache in, and above the directory this process runs in there is only the machine. So the
    # process always has a `.clj-kondo` directory of its own, empty if the repository has none.
    own_config_directory = await create_digest(CreateDigest([Directory(".clj-kondo")]))

    # Merge source files, clj-kondo binary, and config files
    input_digest = await merge_digests(
        MergeDigests(
            [
                sources,
                downloaded.digest,
                own_config_directory,
                config,
            ]
        ),
    )

    # Run clj-kondo analysis in batch mode on all files.
    #
    # downloaded.exe is "./clj-kondo" (see CljKondo.generate_exe), a sandbox-relative
    # path. This matters because Pants runs the process with PATH="", so a bare name
    # would be subject to platform-dependent PATH resolution and could fail to start
    # the binary under local execution.
    #
    # The inline config turns every linter off (`^:replace`, so that the user's config file cannot
    # turn one back on). clj-kondo exits 2 or 3 when it has lint findings, which most real code
    # does, and Pants only caches a process that exits 0: with the linters on, the analysis of
    # most files would be recomputed after every pantsd restart and on every CI run. The analysis
    # does not depend on the linters. Config that is scoped to a namespace, call or tag is merged
    # after this one and would outrank it: see `_silenced` for what is done about that.
    #
    # `:hooks ^:replace {}` drops the hooks that the user's config names. Their code is not in the
    # sandbox, and clj-kondo would complain of that for every form that has a hook, which for
    # hooks on `ns` or `defn` is every file. Newer versions (2026.10.20) also exit 3 for it,
    # linters or no linters.
    #
    # The analysis of vars is left out because nothing here reads it, and it is most of the output.
    #
    # `:cljc {:features [:clj]}` has clj-kondo read `.cljc` files as Clojure only. By default it
    # reads them as ClojureScript too, and the user's config can make it read them as
    # ClojureScript alone, which would leave nothing for `_read_by_clojure` to keep. `^:replace`
    # again, so that the user's list is not merged in.
    #
    # `:skip-comments true` leaves `(comment ...)` blocks out: the requires, imports and scratch
    # `ns` forms in them are REPL material, loaded by nobody, and must not become dependencies
    # (a profiler required from a comment block would otherwise go into deploy jars). The user
    # may well set `:skip-comments false` to have comment blocks linted, which says nothing
    # about dependencies, so this does not follow their config.
    #
    # It is set under `:config-in-comment`, not at the top level. clj-kondo decides whether to
    # skip a comment block from the config in force inside it, which is the config so far with
    # `:config-in-comment` merged over it. So set there, it beats both `:skip-comments false` at
    # the top of the user's file and the same under their own `:config-in-comment`.
    return ClojureNamespaceAnalysisProcess(
        Process(
            argv=[
                downloaded.exe,
                "--lint",
                *request.snapshot.files,
                "--config",
                "{:linters ^:replace {} :hooks ^:replace {} :cljc {:features ^:replace [:clj]}"
                " :config-in-comment {:skip-comments true}"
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
    # Exit code 0 is the normal case. 2 and 3 mean lint findings, with the analysis printed all the
    # same. The linters are off and nothing is known to cause a finding, but if something does, the
    # analysis is as good, though Pants will not cache it. Any other exit code means clj-kondo
    # itself failed.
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


# Awaited by the rule below, and so defined above it.
async def _run_on_each_file(snapshot: Snapshot) -> list[tuple[str, FallibleProcessResult]]:
    digests = await concurrently(
        digest_subset_to_digest(DigestSubset(snapshot.digest, PathGlobs([glob.escape(f)]))) for f in snapshot.files
    )
    snapshots = await concurrently(digest_to_snapshot(digest) for digest in digests)
    processes = await concurrently(
        clojure_namespace_analysis_process(ClojureNamespaceAnalysisRequest(one), **implicitly()) for one in snapshots
    )
    results = await concurrently(execute_process(process.process, **implicitly()) for process in processes)
    return list(zip(snapshot.files, results, strict=True))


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
    if not request.snapshot.files:
        return ClojureNamespaceAnalysis(
            namespaces=FrozenDict({}),
            namespace_definitions=FrozenDict({}),
            requires=FrozenDict({}),
            java_classes=FrozenDict({}),
        )

    analysis_process = await clojure_namespace_analysis_process(request, **implicitly())
    result = await execute_process(analysis_process.process, **implicitly())

    # An empty analysis would surface far from here, as missing dependencies or a main namespace
    # that cannot be found, so anything short of a usable analysis is an error.
    analysis, problem = _analysis_in(result)
    files = request.snapshot.files
    if problem and len(files) > 1:
        # One file is enough to stop clj-kondo, and it does not say which. Ask about each.
        for file, result_for_file in await _run_on_each_file(request.snapshot):
            _, problem_with_file = _analysis_in(result_for_file)
            if problem_with_file:
                files, result, problem = (file,), result_for_file, problem_with_file
                break
    if problem:
        raise ClojureNamespaceAnalysisError(
            f"clj-kondo {problem} (exit code {result.exit_code}) while analysing namespaces in "
            f"{_summarise(files)}. If Pants can see `.clj-kondo/config.edn` (it is "
            "ignored by default), the run reads it, so check that file if the output below does not "
            "explain the failure.\n\n"
            f"stderr:\n{_excerpt(result.stderr)}\n\n"
            f"stdout:\n{_excerpt(result.stdout)}"
        )

    # Build result mappings using relative file paths
    namespaces: dict[str, str] = {}
    definitions: dict[str, dict[str, None]] = {}  # per file, an insertion-ordered set of names
    requires_dict: dict[str, list[str]] = {}
    java_classes_dict: dict[str, list[str]] = {}

    for ns_def in filter(_read_by_clojure, analysis.get("namespace-definitions", [])):
        # clj-kondo returns paths relative to working directory
        definitions.setdefault(ns_def["filename"], {})[ns_def["name"]] = None
    for path, names in definitions.items():
        namespaces[path] = next((name for name in names if provides_namespace(path, name)), next(iter(names)))

    for ns_usage in filter(_read_by_clojure, analysis.get("namespace-usages", [])):
        path = ns_usage["filename"]
        requires_dict.setdefault(path, []).append(ns_usage["to"])

    # Every usage counts, not only those clj-kondo marks as an `:import`: a class used by its
    # full name needs its provider on the classpath just the same.
    for java_usage in filter(_read_by_clojure, analysis.get("java-class-usages", [])):
        path = java_usage["filename"]
        java_classes_dict.setdefault(path, []).append(java_usage["class"])

    return ClojureNamespaceAnalysis(
        namespaces=FrozenDict(namespaces),
        namespace_definitions=FrozenDict({path: tuple(names) for path, names in definitions.items()}),
        requires=FrozenDict({k: tuple(sorted(set(v))) for k, v in requires_dict.items()}),
        java_classes=FrozenDict({k: tuple(sorted(set(v))) for k, v in java_classes_dict.items()}),
    )


def rules():
    return [
        *collect_rules(),
    ]
