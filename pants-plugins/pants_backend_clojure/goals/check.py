"""Check goal for Clojure sources."""

from __future__ import annotations

import json
import signal
from dataclasses import dataclass

from pants.core.goals.check import CheckRequest, CheckResult, CheckResults
from pants.core.target_types import FileSourceField
from pants.core.util_rules.source_files import SourceFilesRequest, determine_source_files
from pants.core.util_rules.stripped_source_files import StrippedFileNameRequest, strip_file_name, strip_source_roots
from pants.engine.addresses import Addresses
from pants.engine.fs import CreateDigest, FileContent, MergeDigests
from pants.engine.internals.graph import transitive_targets
from pants.engine.intrinsics import create_digest, execute_process, merge_digests
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import FieldSet, SourcesField, Target, TransitiveTargetsRequest
from pants.engine.unions import UnionRule
from pants.jvm.classpath import classpath
from pants.jvm.jdk_rules import JdkRequest, JvmProcess, jvm_process, prepare_jdk_environment
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmJdkField, JvmResolveField
from pants.util.logging import LogLevel

from pants_backend_clojure.namespace_analysis import (
    ClojureNamespaceAnalysisRequest,
    analyze_clojure_namespaces,
)
from pants_backend_clojure.subsystems.clojure_check import ClojureCheckSubsystem
from pants_backend_clojure.target_types import ClojureSourceField, SkipClojureCheckField


@dataclass(frozen=True)
class ClojureCheckFieldSet(FieldSet):
    """FieldSet for checking Clojure source files."""

    required_fields = (ClojureSourceField,)

    sources: ClojureSourceField
    resolve: JvmResolveField
    jdk_version: JvmJdkField

    @classmethod
    def opt_out(cls, tgt: Target) -> bool:
        return tgt.get(SkipClojureCheckField).value


class ClojureCheckRequest(CheckRequest):
    field_set_type = ClojureCheckFieldSet
    tool_name = "Clojure check"


@dataclass(frozen=True)
class ClojureCheckFieldSetRequest:
    """Request to check a single Clojure field set."""

    field_set: ClojureCheckFieldSet


# Files at a classpath root that Clojure reads itself and that hold no code to load.
_NOT_CODE = frozenset({"data_readers.clj", "data_readers.cljc"})


def _skip_reason(stripped_path: str) -> str | None:
    """Why a file with no namespace is not loaded at all, or None if it is to be loaded."""
    if stripped_path in _NOT_CODE:
        return "Clojure reads it itself; it is not code to load"
    if stripped_path.endswith(".cljc"):
        # Its `ns` form, if it has one, is for ClojureScript alone. Clojure can never `require`
        # it, and loading it would hold ClojureScript's code to Clojure's rules.
        return "it has no ns form that Clojure reads, so Clojure never loads it"
    return None


def _create_loader_script(namespaces: list[str], files: list[str], skipped: list[str], config: ClojureCheckSubsystem) -> str:
    """Generate a Clojure script that loads namespaces and files and reports errors.

    `namespaces` are required. `files` are source files that declare no namespace, as paths
    relative to their source root (so, to the classpath): they are loaded as they are, and
    nothing is asked of them but that they load. `skipped` are lines to print about files
    that are not loaded.
    """

    ns_symbols = " ".join(f"'{ns}" for ns in namespaces)
    ns_count = len(namespaces)
    file_strings = " ".join(json.dumps(file) for file in files)
    skipped_strings = " ".join(json.dumps(line) for line in skipped)
    files_line = f'(println "Files without an ns form to check: {len(files)}")' if files else ""

    # Note: Using actual checkmarks and X symbols for output.
    #
    # The script has a namespace of its own, and the files are loaded in `user`: a file with no
    # `ns` form defines its vars in whatever namespace is current, and must not be able to
    # redefine the script's.
    return f"""(ns pants-clojure-check.loader
  (:require [clojure.java.io :as io]
            [clojure.main]
            [clojure.string :as str]))

;; What is printed here is plain ASCII. Pants runs a process without a locale, and a JVM may
;; then encode its output as ASCII: a tick or a cross would come out as "?".
(def failed (atom false))
(def error-messages (atom []))

(defn report-failure [what e]
  (reset! failed true)
  (let [msg (str "Failed to load " what ": " (.getMessage e))]
    (swap! error-messages conj msg)
    (println msg)
    (when-let [cause (.getCause e)]
      (println "  Caused by:" (.getMessage cause)))))

(defn check-namespace [ns-sym]
  (try
    (require ns-sym)
    (println (str "Loaded: " ns-sym))
    (catch Exception e
      (report-failure ns-sym e))))

(defn first-form [file]
  (try
    (with-open [reader (java.io.PushbackReader. (io/reader (io/resource file)))]
      (read {{:read-cond :allow :eof nil}} reader))
    (catch Exception _ nil)))

(defn check-file [file]
  (let [form (first-form file)]
    (if (and (seq? form) (contains? #{{'in-ns 'clojure.core/in-ns}} (first form)))
      ;; Part of the namespace that loads it. Alone it has nothing to stand on, not even
      ;; clojure.core, so it can only be checked through that namespace.
      (println (str "Skipped: " file " (it starts with in-ns, so it is part of a namespace that loads it and cannot be loaded alone)"))
      (try
        (binding [*ns* (the-ns 'user)]
          (load (str "/" (str/replace file #"\\.cljc?$" ""))))
        (println (str "Loaded: " file))
        (catch Exception e
          (report-failure file e))))))

(println "Checking Clojure compilation...")
(println "Namespaces to check: {ns_count}")
{files_line}
(println)

(doseq [ns-sym [{ns_symbols}]]
  (check-namespace ns-sym))

(doseq [file [{file_strings}]]
  (check-file file))

(doseq [line [{skipped_strings}]]
  (println line))

(println)
(if @failed
  (do
    (println "Check FAILED")
    (println "Errors:")
    (doseq [msg @error-messages]
      (println "  " msg))
    (System/exit 1))
  (do
    (println "Check PASSED - All namespaces loaded successfully")
    (System/exit 0)))
"""


@rule(desc="Check single Clojure field set", level=LogLevel.DEBUG)
async def check_clojure_field_set(
    request: ClojureCheckFieldSetRequest,
    jvm: JvmSubsystem,
    clojure_check: ClojureCheckSubsystem,
) -> CheckResult:
    """Check a single Clojure field set by loading its namespaces."""

    field_set = request.field_set

    # Get JDK and classpath for this target
    # Note: We rely on the user's classpath containing Clojure. This avoids scheduler
    # conflicts when a clojure_source depends directly on jvm_artifact(clojure).
    jdk_request = JdkRequest.from_field(field_set.jdk_version)

    jdk, clspath, trans_targets = await concurrently(
        prepare_jdk_environment(**implicitly({jdk_request: JdkRequest})),
        classpath(**implicitly({Addresses([field_set.address]): Addresses})),
        transitive_targets(TransitiveTargetsRequest([field_set.address]), **implicitly()),
    )

    # Get source files and extract namespaces. What `file`, `files` and `relocated_files` targets
    # hold is not on the classpath that Pants gives, and code can read it as it is loaded: it is
    # put where `test` puts it.
    sources, file_sources = await concurrently(
        determine_source_files(SourceFilesRequest([field_set.sources])),
        determine_source_files(
            SourceFilesRequest(
                (tgt.get(SourcesField) for tgt in trans_targets.dependencies),
                for_sources_types=(FileSourceField,),
                enable_codegen=True,
            )
        ),
    )

    # Strip source roots so files are at proper paths for Clojure's namespace resolution
    stripped_sources = await strip_source_roots(sources)

    # Use clj-kondo analysis to extract namespace declarations
    namespace_analysis = await analyze_clojure_namespaces(
        ClojureNamespaceAnalysisRequest(sources.snapshot),
        **implicitly(),
    )

    # A file is checked by requiring its namespace. A file with no entry in the analysis
    # declares none (to Clojure, at least: its `ns` form may be for ClojureScript alone), so
    # there is nothing to require. It is loaded by its path instead, relative to its source
    # root, which is where it sits on the classpath.
    namespaces = []
    files_without_namespace = []
    for file_path in sources.files:
        namespace = namespace_analysis.namespaces.get(file_path)
        if namespace:
            namespaces.append(namespace)
        else:
            files_without_namespace.append(file_path)

    stripped = await concurrently(strip_file_name(StrippedFileNameRequest(file_path)) for file_path in files_without_namespace)
    files = []
    skipped = []
    for name in stripped:
        reason = _skip_reason(name.value)
        if reason is None:
            files.append(name.value)
        else:
            skipped.append(f"Skipped: {name.value} ({reason})")

    if not namespaces and not files:
        # Nothing to check, return success
        return CheckResult(
            exit_code=0,
            stdout="\n".join(["No namespaces to check", *skipped]),
            stderr="",
            partition_description=str(field_set.address),
        )

    # Create loader script
    loader_script = _create_loader_script(namespaces, files, skipped, clojure_check)

    # Prepare digest with the loader script
    loader_digest = await create_digest(
        CreateDigest([FileContent("check_loader.clj", loader_script.encode())]),
    )

    # Merge loader script with sources and classpath digests
    input_digest = await merge_digests(
        MergeDigests(
            [
                loader_digest,
                file_sources.snapshot.digest,
                stripped_sources.snapshot.digest,
                *clspath.digests(),
            ]
        )
    )

    # Build classpath: current directory (for sources) + dependencies
    # Note: Clojure must be present in the user's classpath for check to work
    classpath_entries = [
        ".",
        *clspath.args(),
    ]

    # Create JVM process to run the check.
    # It must be a fresh JVM every time, so no nailgun: a nailgun server is reused for any later
    # run with the same classpath, and `require` on a namespace that JVM has already loaded does
    # nothing, so an edited file would pass without being read.
    jvm_proc = JvmProcess(
        jdk=jdk,
        classpath_entries=classpath_entries,
        argv=["clojure.main", "check_loader.clj"],
        input_digest=input_digest,
        description=f"Check Clojure compilation: {field_set.address}",
        level=LogLevel.DEBUG,
        extra_jvm_options=clojure_check.jvm_options,
        use_nailgun=False,
        timeout_seconds=clojure_check.timeout,
    )

    process = await jvm_process(**implicitly({jvm_proc: JvmProcess}))
    result = await execute_process(process, **implicitly())
    stderr = result.stderr.decode()

    # A process that runs out of time is killed, and comes back as a failure with the exit code
    # of a SIGTERM and Pants' "Exceeded timeout" line, which names the process but not what to
    # do about it. (A JVM that exits by itself never has a negative exit code.)
    timeout = clojure_check.timeout
    if timeout is not None and timeout > 0 and result.exit_code == -signal.SIGTERM:
        stderr = (
            f"{stderr.rstrip()}\n\n"
            f"{field_set.address} did not finish loading within {timeout} seconds, so `check` stopped it. "
            "A form at the top level of the file, or of a namespace it requires, probably never returns: one that "
            "starts a server, waits for input or sleeps. If the code is only slow to load, raise "
            "`[clojure-check].timeout`. If the target is not meant to be loaded, set `skip_clojure_check=True` on it.\n"
        )

    return CheckResult(
        exit_code=result.exit_code,
        stdout=result.stdout.decode(),
        stderr=stderr,
        partition_description=str(field_set.address),
    )


@rule(desc="Check Clojure compilation", level=LogLevel.DEBUG)
async def check_clojure(
    request: ClojureCheckRequest,
    clojure_check: ClojureCheckSubsystem,
) -> CheckResults:
    """Validate Clojure sources by loading all namespaces in parallel."""

    if clojure_check.skip:
        return CheckResults([], checker_name="Clojure check")

    # Process all field sets in parallel using concurrently
    results = await concurrently(
        check_clojure_field_set(ClojureCheckFieldSetRequest(field_set), **implicitly()) for field_set in request.field_sets
    )

    return CheckResults(results, checker_name="Clojure check")


def rules():
    return [
        *collect_rules(),
        UnionRule(CheckRequest, ClojureCheckRequest),
    ]
