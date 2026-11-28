from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from pants.core.goals.test import (
    TestDebugRequest,
    TestExtraEnv,
    TestRequest,
    TestResult,
    TestSubsystem,
)
from pants.core.target_types import FileSourceField
from pants.core.util_rules.env_vars import environment_vars_subset
from pants.core.util_rules.source_files import SourceFilesRequest, determine_source_files
from pants.core.util_rules.system_binaries import BashBinary
from pants.engine.addresses import Addresses
from pants.engine.env_vars import EnvironmentVarsRequest
from pants.engine.fs import CreateDigest, FileContent, MergeDigests
from pants.engine.internals.graph import transitive_targets
from pants.engine.intrinsics import create_digest, execute_process, execute_process_with_retry, merge_digests
from pants.engine.process import (
    InteractiveProcess,
    Process,
    ProcessCacheScope,
    ProcessWithRetries,
)
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import SourcesField, TransitiveTargetsRequest
from pants.jvm.classpath import classpath as classpath_get
from pants.jvm.jdk_rules import JdkRequest, JvmProcess, jvm_process, prepare_jdk_environment
from pants.jvm.subsystems import JvmSubsystem
from pants.option.option_types import ArgsListOption, SkipOption, StrOption
from pants.option.subsystem import Subsystem
from pants.util.logging import LogLevel
from pants.util.strutil import softwrap

from pants_backend_clojure.namespace_analysis import ClojureNamespaceAnalysisRequest, analyze_clojure_namespaces
from pants_backend_clojure.target_types import (
    ClojureSourceField,
    ClojureTestFieldSet,
    ClojureTestSourceField,
)

# The script that runs the tests of one namespace and exits 0 if they all pass.
#
# The namespace is given to it as an argument, and made a symbol there. It is never written into
# the script: a namespace is named by whoever wrote the test file, and no name, however odd, is
# to be read as code.
_RUNNER = "__clojure_test_runner.clj"
_RUNNER_SOURCE = """\
(require 'clojure.test)

(let [test-ns (symbol (first *command-line-args*))]
  (require test-ns)
  (let [result (clojure.test/run-tests test-ns)]
    (System/exit (if (clojure.test/successful? result) 0 1))))
"""


class ClojureTestSubsystem(Subsystem):
    options_scope = "clojure-test-runner"
    name = "Clojure test"
    help = "Clojure test runner (clojure.test)"

    skip = SkipOption("test")
    args = ArgsListOption(example="-Djdk.attach.allowAttachSelf")

    execution_slot_var = StrOption(
        default=None,
        advanced=True,
        help=softwrap(
            """
            If set, each test process is given an integer "slot" id — unique
            among concurrently-running test processes — and that id is exposed
            to the test JVM as an environment variable with this name.

            Use this to partition shared resources across parallel test
            workers — e.g. give each worker a non-overlapping TCP port window
            (`start = base + slot * size`), a private temp directory, or a
            distinct database name — so parallel runs don't collide.

            Slot ids range from 0 to N-1, where N is Pants' local process
            parallelism (`[GLOBAL].process_execution_local_parallelism`).
            """
        ),
    )


# ClojureTestFieldSet is now defined in target_types.py to avoid circular dependencies
# and allow both the test runner and compiler to use the same field set definition


def _forward_slot_var(process: Process, slot_var: str | None) -> Process:
    # TODO: remove once JvmProcess forwards execution_slot_variable to the
    # underlying Process (upstream pantsbuild/pants).
    if not slot_var:
        return process
    return replace(process, execution_slot_variable=slot_var)


class ClojureTestRequest(TestRequest):
    tool_subsystem = ClojureTestSubsystem
    field_set_type = ClojureTestFieldSet
    supports_debug = True


@dataclass(frozen=True)
class TestSetupRequest:
    field_set: ClojureTestFieldSet
    # The namespace whose tests are to be run: see `_namespace_to_test`.
    namespace: str
    is_debug: bool


@dataclass(frozen=True)
class TestSetup:
    process: JvmProcess
    reports_dir: str


# Awaited by the rules below, and so defined above them.
async def _namespace_to_test(field_set: ClojureTestFieldSet) -> tuple[str, str | None]:
    """The test file of a target, and the namespace that Clojure reads from it, if it reads one.

    It comes from the analysis that every other goal has its namespaces from. For a file with
    several `ns` forms that is the namespace the file's path stands for, and failing that the
    first; for a `.cljc` file it is what Clojure reads, whatever ClojureScript would.
    """
    test_source_files = await determine_source_files(SourceFilesRequest([field_set.sources]))
    analysis = await analyze_clojure_namespaces(ClojureNamespaceAnalysisRequest(test_source_files.snapshot), **implicitly())
    path = test_source_files.files[0]
    return path, analysis.namespaces.get(path)


def _no_namespace_message(path: str) -> str:
    only_clojurescript = (
        " An `ns` form that only ClojureScript reads, one inside `#?(:cljs ...)`, is not one that Clojure has."
        if path.endswith(".cljc")
        else ""
    )
    return (
        f"{path} declares no Clojure namespace, so `pants test` cannot run it: a test file is run by loading its "
        f"namespace and running the tests defined there.{only_clojurescript}\n\n"
        "Give the file an `ns` form, such as `(ns my.app-test (:require [clojure.test :refer [deftest is]]))`. "
        "If the file holds no tests, it should not belong to a `clojure_tests` or `clojure_test` target.\n"
    )


def _report_of_no_namespace(bash: BashBinary, path: str) -> Process:
    """A process that says the file has no namespace, and fails.

    A file with no namespace is a test that failed, and not an error: an error would stop the
    run, and the other test files have nothing to do with it. And it is a process, small as it
    is, because Pants lists in its summary only the results that a process stands behind.
    """
    return Process(
        argv=[bash.path, "-c", 'printf "%s" "$1" >&2; exit 1', "report", _no_namespace_message(path)],
        description=f"Report that {path} declares no Clojure namespace",
        level=LogLevel.DEBUG,
    )


@rule(level=LogLevel.DEBUG)
async def setup_clojure_test_for_target(
    request: TestSetupRequest,
    jvm: JvmSubsystem,
    test_subsystem: TestSubsystem,
    test_extra_env: TestExtraEnv,
    clojure_test: ClojureTestSubsystem,
) -> TestSetup:
    # Prepare JDK and get transitive targets
    jdk_request = JdkRequest.from_field(request.field_set.jdk_version)
    transitive_targets_request = TransitiveTargetsRequest([request.field_set.address])
    addresses = Addresses([request.field_set.address])

    jdk, trans_targets, classpath = await concurrently(
        prepare_jdk_environment(**implicitly({jdk_request: JdkRequest})),
        transitive_targets(transitive_targets_request, **implicitly()),
        classpath_get(**implicitly({addresses: Addresses})),
    )

    # Get all source files (both production and test code) and file targets concurrently
    all_source_files, file_sources = await concurrently(
        determine_source_files(
            SourceFilesRequest(
                (tgt.get(SourcesField) for tgt in trans_targets.closure),
                for_sources_types=(ClojureSourceField, ClojureTestSourceField),
                enable_codegen=False,
            ),
        ),
        # File targets (files(), relocated_files()) for filesystem access in tests.
        # Uses .dependencies (not .closure) because the root target is a test target,
        # not a file target, so it would be filtered out anyway.
        determine_source_files(
            SourceFilesRequest(
                (tgt.get(SourcesField) for tgt in trans_targets.dependencies),
                for_sources_types=(FileSourceField,),
                enable_codegen=True,
            ),
        ),
    )

    runner = await create_digest(CreateDigest([FileContent(_RUNNER, _RUNNER_SOURCE.encode())]))

    # Merge classpath JARs with all source files and file targets
    input_digest = await merge_digests(
        MergeDigests([*classpath.digests(), all_source_files.snapshot.digest, file_sources.snapshot.digest, runner]),
    )

    # Get environment variables: merge [test].extra_env_vars with per-target extra_env_vars
    field_set_extra_env = await environment_vars_subset(
        EnvironmentVarsRequest(request.field_set.extra_env_vars.value or ()),
    )
    extra_env = {**test_extra_env.env, **field_set_extra_env}

    # Output directory for test results (for future XML reports)
    reports_dir = f"__reports/{request.field_set.address.path_safe_spec}"

    # Cache test runs only if successful, or not at all if --test-force
    cache_scope = ProcessCacheScope.PER_SESSION if test_subsystem.force else ProcessCacheScope.SUCCESSFUL

    # Extra JVM args for debug mode
    extra_jvm_args: list[str] = []
    if request.is_debug:
        extra_jvm_args.extend(jvm.debug_args)

    process = JvmProcess(
        jdk=jdk,
        classpath_entries=[".", *classpath.args()],
        argv=[
            *extra_jvm_args,
            "clojure.main",
            _RUNNER,
            request.namespace,
        ],
        input_digest=input_digest,
        extra_env=extra_env,
        extra_jvm_options=clojure_test.args,
        extra_nailgun_keys=(),
        output_directories=(reports_dir,),
        output_files=(),
        description=f"Run clojure.test for {request.field_set.address}",
        timeout_seconds=request.field_set.timeout.calculate_from_global_options(test_subsystem),
        level=LogLevel.DEBUG,
        cache_scope=cache_scope,
        use_nailgun=False,
    )

    return TestSetup(process=process, reports_dir=reports_dir)


@rule(desc="Run Clojure tests", level=LogLevel.DEBUG)
async def run_clojure_test(
    test_subsystem: TestSubsystem,
    clojure_test: ClojureTestSubsystem,
    batch: ClojureTestRequest.Batch[ClojureTestFieldSet, Any],
    bash: BashBinary,
) -> TestResult:
    field_set = batch.single_element

    path, namespace = await _namespace_to_test(field_set)
    if namespace is None:
        report = await execute_process(_report_of_no_namespace(bash, path), **implicitly())
        return TestResult.from_fallible_process_result(
            process_results=(report,),
            address=field_set.address,
            output_setting=test_subsystem.output,
        )

    # Setup test process
    test_setup = await setup_clojure_test_for_target(TestSetupRequest(field_set, namespace, is_debug=False), **implicitly())

    # Convert JvmProcess to Process
    jvm_proc = test_setup.process
    process = await jvm_process(**implicitly({jvm_proc: JvmProcess}))
    process = _forward_slot_var(process, clojure_test.execution_slot_var)

    # Execute with retry support
    process_results = await execute_process_with_retry(ProcessWithRetries(process, test_subsystem.attempts_default), **implicitly())

    return TestResult.from_fallible_process_result(
        process_results=process_results.results,
        address=field_set.address,
        output_setting=test_subsystem.output,
    )


@rule(level=LogLevel.DEBUG)
async def setup_clojure_test_debug_request(
    batch: ClojureTestRequest.Batch[ClojureTestFieldSet, Any],
    bash: BashBinary,
) -> TestDebugRequest:
    field_set = batch.single_element
    path, namespace = await _namespace_to_test(field_set)
    if namespace is None:
        return TestDebugRequest(InteractiveProcess.from_process(_report_of_no_namespace(bash, path)))
    setup = await setup_clojure_test_for_target(TestSetupRequest(field_set, namespace, is_debug=True), **implicitly())
    jvm_proc = setup.process
    process = await jvm_process(**implicitly({jvm_proc: JvmProcess}))
    # No execution-slot var for --debug: it runs a single test process in the foreground (Pants does
    # not parallelize debug runs), and InteractiveProcess.from_process would drop
    # Process.execution_slot_variable anyway.

    return TestDebugRequest(
        InteractiveProcess.from_process(
            process,
            forward_signals_to_process=False,
            restartable=True,
        )
    )


def rules():
    return [
        *collect_rules(),
        *ClojureTestRequest.rules(),
    ]
