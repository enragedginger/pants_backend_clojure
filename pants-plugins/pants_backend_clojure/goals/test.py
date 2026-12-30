from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any
from xml.sax.saxutils import escape, quoteattr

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
from pants.engine.fs import CreateDigest, DigestSubset, FileContent, MergeDigests, PathGlobs, RemovePrefix, Snapshot
from pants.engine.internals.graph import transitive_targets
from pants.engine.intrinsics import (
    create_digest,
    digest_subset_to_digest,
    digest_to_snapshot,
    execute_process,
    execute_process_with_retry,
    merge_digests,
)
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
from pants.option.option_types import BoolOption, SkipOption, StrListOption, StrOption
from pants.option.subsystem import Subsystem
from pants.util.logging import LogLevel
from pants.util.strutil import softwrap

from pants_backend_clojure.namespace_analysis import ClojureNamespaceAnalysisRequest, analyze_clojure_namespaces
from pants_backend_clojure.precompiled_libraries import PrecompiledLibrariesRequest, precompile_libraries
from pants_backend_clojure.precompiled_libraries import rules as precompiled_libraries_rules
from pants_backend_clojure.scripts import read_script
from pants_backend_clojure.target_types import (
    ClojureSourceField,
    ClojureTestFieldSet,
)

# The script that runs the tests of one namespace, writes a JUnit XML report of them, and exits 0
# if they all pass.
#
# Its arguments are the namespace, the path of the report and, unless the file is allowed to run
# no tests, what to say if it runs none. The namespace is made a symbol
# there. It is never written into the script: a namespace is named by whoever wrote the test
# file, and no name, however odd, is to be read as code.
#
# What the run prints is what clojure.test prints, by its own `report` methods, untouched. The
# script puts a method of its own in front of four of them (a test beginning, a test ending, a
# failure, an error), which notes the event and then calls the one that was there. `report`
# stays the multimethod it is, so an event of any other type, and a method that a library adds
# for one, are dispatched as ever.
#
# The report is written by the script and not by `clojure.test.junit`, which leaves a file that
# is not XML when a fixture throws, when the namespace does not load, and when a value holds a
# character XML has no place for, and which counts and times nothing. Here the first two are a
# test case of their own that failed, so that a report never says that nothing failed when
# something did; and the exception is then thrown on, to be printed and exited on as before.
_RUNNER = "__clojure_test_runner.clj"

# Where the precompiled libraries are.
_PRECOMPILED = "__precompiled"

# Where the reports of a run are written, each test target in a directory of its own.
_REPORTS = "__reports"


def _report_file_name(suite: str) -> str:
    """The name of the report of a test suite: `TEST-<suite>.xml`, as JUnit's own are named.

    A namespace may be named with characters that a file had better not be.
    """
    return f"TEST-{re.sub(r'[^A-Za-z0-9._-]', '_', suite)}.xml"


class ClojureTestSubsystem(Subsystem):
    options_scope = "clojure-test-runner"
    name = "Clojure test"
    help = "Clojure test runner (clojure.test)"

    skip = SkipOption("test")
    jvm_options = StrListOption(
        help=softwrap(
            """
            List of JVM options to pass to the JVM that runs the tests of a file, such as
            `-Djdk.attach.allowAttachSelf` or `-Xss4m`.

            Options set here will be added to those set in `[jvm].global_options`. Please
            check the documentation for the `jvm` subsystem to see what values are accepted here.
            """
        ),
        advanced=True,
    )

    precompile_libraries = BoolOption(
        default=True,
        help=softwrap(
            """
            If true, tests run with the Clojure libraries they use already compiled. If false, the
            JVM of each test file compiles them from source.

            The libraries of a resolve are compiled once, and again when the lockfile changes or
            first-party code requires another library namespace. Each test file is still cached by
            itself, and runs again only when the classes of a library that it uses change.

            First-party code is not compiled ahead. Neither is a library that does not compile, or
            that does not load once it is compiled, nor what requires it: those are loaded from
            source, and a warning names them.

            Libraries are compiled with the JVM options that tests run with, but not with the
            environment variables of a test. If a macro of a library looks at one, or looks for
            another library, what it finds is settled when the library is compiled. Name such a
            library in `precompile_exclude`.
            """
        ),
    )
    precompile_exclude = StrListOption(
        help=softwrap(
            """
            Library namespaces to load from source in tests, with whatever requires them, though
            `precompile_libraries` is on. `some.library.core` is that namespace alone;
            `some.library.**` is `some.library` and every namespace under it.
            """
        ),
    )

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
    tool_subsystem = ClojureTestSubsystem  # type: ignore[assignment]
    field_set_type = ClojureTestFieldSet
    supports_debug = True


@dataclass(frozen=True)
class TestSetupRequest:
    field_set: ClojureTestFieldSet
    # The test file, and the namespace whose tests are to be run: see `_namespace_to_test`.
    path: str
    namespace: str
    is_debug: bool


@dataclass(frozen=True)
class TestSetup:
    process: JvmProcess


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


def _no_tests_message(path: str, namespace: str, in_overrides: str) -> str:
    """What to say of a test file that ran no tests. `in_overrides` is what `overrides` knows the
    file by: its path from the BUILD file of its target."""
    return (
        f"{namespace} ran no tests: no `deftest` of it was run, and nothing was asserted. A test file that tests "
        "nothing would pass for the wrong reason, so this is a failure.\n\n"
        f"If {path} holds helpers and no tests, it should not belong to a `clojure_tests` or `clojure_test` target "
        "(by default a `clojure_tests` target takes the files named `*_test.clj` and `*_test.cljc`). If it "
        "is right that it runs no tests, as with tests that a fixture leaves out here, set `allow_no_tests=True` on "
        f'its target; for one file of a `clojure_tests` target, that is `overrides={{"{in_overrides}": {{"allow_no_tests": True}}}}`.\n'
    )


def _xml_report_of_no_namespace(path: str) -> str:
    """The report of a test file with no namespace: one test case, which failed for that reason.

    A report with no test in it would have a failed target shown as nothing having failed.
    """
    message = _no_namespace_message(path)
    # Report readers take what follows the last dot of a class name for the class.
    classname = path.rpartition(".")[0].replace("/", ".") or path
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<testsuite name={quoteattr(path)} tests="1" failures="0" errors="1" time="0.000">\n'
        f'  <testcase name="(finding the namespace)" classname={quoteattr(classname)} time="0.000">\n'
        f"    <error message={quoteattr(message.splitlines()[0])}>{escape(message)}</error>\n"
        "  </testcase>\n"
        "</testsuite>\n"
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
                for_sources_types=(ClojureSourceField,),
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

    runner = await create_digest(CreateDigest([FileContent(_RUNNER, read_script("clojure_test_runner.clj"))]))

    # The classes of libraries, each JAR in a directory of its own, so that Pants keeps one copy of
    # it for all tests. `require` finds them wherever they are on the classpath, since it takes
    # classes that are newer than the source.
    precompiled = {}
    if clojure_test.precompile_libraries:
        libraries = await precompile_libraries(
            PrecompiledLibrariesRequest(
                resolve=classpath.resolve,
                jdk=jdk_request,
                jvm_options=tuple(clojure_test.jvm_options),
                exclude=tuple(clojure_test.precompile_exclude),
            ),
            **implicitly(),
        )
        precompiled = libraries.for_classpath(classpath.args())

    # Merge classpath JARs with all source files and file targets
    input_digest = await merge_digests(
        MergeDigests([*classpath.digests(), all_source_files.snapshot.digest, file_sources.snapshot.digest, runner]),
    )

    # Get environment variables: merge [test].extra_env_vars with per-target extra_env_vars
    field_set_extra_env = await environment_vars_subset(
        EnvironmentVarsRequest(request.field_set.extra_env_vars.value or ()),
        **implicitly(),
    )
    extra_env = {**test_extra_env.env, **field_set_extra_env}

    # The report is written whether or not `[test].report` asks for it, as Pants' own JUnit rule
    # has it: the process is then the same either way, and so is what Pants keeps of it.
    reports_dir = f"{_REPORTS}/{request.field_set.address.path_safe_spec}"

    # Cache test runs only if successful, or not at all if --test-force
    cache_scope = ProcessCacheScope.PER_SESSION if test_subsystem.force else ProcessCacheScope.SUCCESSFUL

    # Extra JVM args for debug mode
    extra_jvm_args: list[str] = []
    if request.is_debug:
        extra_jvm_args.extend(jvm.debug_args)

    address = request.field_set.address
    no_tests_message = _no_tests_message(request.path, request.namespace, address.relative_file_path or request.path.rpartition("/")[2])

    process = JvmProcess(
        jdk=jdk,
        classpath_entries=[".", *(f"{_PRECOMPILED}/{jar}/{jar}" for jar in precompiled), *classpath.args()],
        extra_immutable_input_digests={f"{_PRECOMPILED}/{jar}": digest for jar, digest in precompiled.items()},
        argv=[
            *extra_jvm_args,
            "clojure.main",
            _RUNNER,
            request.namespace,
            f"{reports_dir}/{_report_file_name(request.namespace)}",
            *(() if request.field_set.allow_no_tests.value else (no_tests_message,)),
        ],
        input_digest=input_digest,
        extra_env=extra_env,
        # `clojure.main` writes what it has to say of an exception it ends on (a namespace that
        # does not load, a fixture that throws) to a file in the temporary directory of the
        # machine, and prints one line with the name of that file: a file nobody sees in the
        # output of a test, and that is gone with the container it was written in. Told so, it
        # prints it. It comes before `[clojure-test-runner].jvm_options`, which can say otherwise
        # (and after `[jvm].global_options`, which cannot).
        extra_jvm_options=("-Dclojure.main.report=stderr", *clojure_test.jvm_options),
        extra_nailgun_keys=(),
        output_directories=(reports_dir,),
        output_files=(),
        description=f"Run clojure.test for {request.field_set.address}",
        timeout_seconds=request.field_set.timeout.calculate_from_global_options(test_subsystem),
        level=LogLevel.DEBUG,
        cache_scope=cache_scope,
        use_nailgun=False,
    )

    return TestSetup(process=process)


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
        report_path = f"{field_set.address.path_safe_spec}/{_report_file_name(path.replace('/', '.'))}"
        xml_report: Snapshot = await digest_to_snapshot(
            **implicitly(CreateDigest([FileContent(report_path, _xml_report_of_no_namespace(path).encode())]))
        )
        return TestResult.from_fallible_process_result(
            process_results=(report,),
            address=field_set.address,
            output_setting=test_subsystem.output,
            xml_results=xml_report,
        )

    # Setup test process
    test_setup = await setup_clojure_test_for_target(TestSetupRequest(field_set, path, namespace, is_debug=False), **implicitly())

    # Convert JvmProcess to Process
    jvm_proc = test_setup.process
    process = await jvm_process(**implicitly({jvm_proc: JvmProcess}))
    process = _forward_slot_var(process, clojure_test.execution_slot_var)

    # Execute with retry support
    process_results = await execute_process_with_retry(ProcessWithRetries(process, test_subsystem.attempts_default), **implicitly())

    # The report of the last attempt, with the directory that only the process knew it by taken
    # off: what is left is `<the target>/TEST-<namespace>.xml`, which no other target has, so
    # that Pants can put the reports of a whole run into one directory. A process that died
    # before it could write one leaves none, and that is no error here.
    in_reports = await digest_subset_to_digest(DigestSubset(process_results.last.output_digest, PathGlobs([f"{_REPORTS}/**"])))
    reports = await digest_to_snapshot(in_reports)
    xml_results = await digest_to_snapshot(**implicitly(RemovePrefix(in_reports, _REPORTS))) if reports.files else None

    return TestResult.from_fallible_process_result(
        process_results=process_results.results,
        address=field_set.address,
        output_setting=test_subsystem.output,
        xml_results=xml_results,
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
    setup = await setup_clojure_test_for_target(TestSetupRequest(field_set, path, namespace, is_debug=True), **implicitly())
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
        *precompiled_libraries_rules(),
    ]
