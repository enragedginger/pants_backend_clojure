"""Check goal for Clojure sources."""

from __future__ import annotations

from dataclasses import dataclass

from pants.core.goals.check import CheckRequest, CheckResult, CheckResults
from pants.core.util_rules.source_files import SourceFilesRequest, determine_source_files
from pants.core.util_rules.stripped_source_files import strip_source_roots
from pants.engine.addresses import Addresses
from pants.engine.fs import CreateDigest, FileContent, MergeDigests
from pants.engine.intrinsics import create_digest, execute_process, merge_digests
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import FieldSet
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
from pants_backend_clojure.target_types import ClojureSourceField
from pants_backend_clojure.utils.namespace_parser import path_to_namespace


@dataclass(frozen=True)
class ClojureCheckFieldSet(FieldSet):
    """FieldSet for checking Clojure source files."""

    required_fields = (ClojureSourceField,)

    sources: ClojureSourceField
    resolve: JvmResolveField
    jdk_version: JvmJdkField


class ClojureCheckRequest(CheckRequest):
    field_set_type = ClojureCheckFieldSet
    tool_name = "Clojure check"


@dataclass(frozen=True)
class ClojureCheckFieldSetRequest:
    """Request to check a single Clojure field set."""

    field_set: ClojureCheckFieldSet


def _create_loader_script(namespaces: list[str], config: ClojureCheckSubsystem) -> str:
    """Generate a Clojure script that loads all namespaces and reports errors."""

    ns_symbols = " ".join(f"'{ns}" for ns in namespaces)
    ns_count = len(namespaces)

    # Note: Using actual checkmarks and X symbols for output
    return f"""(require 'clojure.main)

(def failed (atom false))
(def error-messages (atom []))

(defn check-namespace [ns-sym]
  (try
    (require ns-sym)
    (println (str "✓ Loaded: " ns-sym))
    (catch Exception e
      (reset! failed true)
      (let [msg (str "✗ Failed to load " ns-sym ": " (.getMessage e))]
        (swap! error-messages conj msg)
        (println msg)
        (when-let [cause (.getCause e)]
          (println "  Caused by:" (.getMessage cause)))))))

(println "Checking Clojure compilation...")
(println "Namespaces to check: {ns_count}")
(println)

(doseq [ns-sym [{ns_symbols}]]
  (check-namespace ns-sym))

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

    jdk, clspath = await concurrently(
        prepare_jdk_environment(**implicitly({jdk_request: JdkRequest})),
        classpath(**implicitly({Addresses([field_set.address]): Addresses})),
    )

    # Get source files and extract namespaces
    sources = await determine_source_files(SourceFilesRequest([field_set.sources]))

    # Strip source roots so files are at proper paths for Clojure's namespace resolution
    stripped_sources = await strip_source_roots(sources)

    # Use clj-kondo analysis to extract namespace declarations
    namespace_analysis = await analyze_clojure_namespaces(
        ClojureNamespaceAnalysisRequest(sources.snapshot),
        **implicitly(),
    )

    # Collect namespaces from analysis, falling back to path inference when there is none
    namespaces = []
    for file_path in sources.files:
        namespace = namespace_analysis.namespaces.get(file_path)

        # A file with no readable `ns` form has no entry in the analysis: infer the namespace
        # from its path, so that loading it reports whatever is wrong with it.
        if not namespace:
            namespace = path_to_namespace(file_path)

        if namespace:
            namespaces.append(namespace)

    if not namespaces:
        # No namespaces to check, return success
        return CheckResult(
            exit_code=0,
            stdout="No namespaces to check",
            stderr="",
            partition_description=str(field_set.address),
        )

    # Create loader script
    loader_script = _create_loader_script(namespaces, clojure_check)

    # Prepare digest with the loader script
    loader_digest = await create_digest(
        CreateDigest([FileContent("check_loader.clj", loader_script.encode())]),
    )

    # Merge loader script with sources and classpath digests
    input_digest = await merge_digests(
        MergeDigests(
            [
                loader_digest,
                stripped_sources.snapshot.digest,
                *clspath.digests(),
            ]
        )
    )

    # Build JVM command with additional args if provided
    extra_jvm_args = list(clojure_check.args) if clojure_check.args else []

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
        extra_jvm_options=extra_jvm_args,
        use_nailgun=False,
    )

    process = await jvm_process(**implicitly({jvm_proc: JvmProcess}))
    result = await execute_process(process, **implicitly())

    return CheckResult(
        exit_code=result.exit_code,
        stdout=result.stdout.decode(),
        stderr=result.stderr.decode(),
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
