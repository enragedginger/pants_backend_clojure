"""Check goal for Clojure sources."""

from __future__ import annotations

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

from pants_backend_clojure import first_party_namespaces
from pants_backend_clojure.first_party_namespaces import NamespacesOfFilesRequest, find_namespaces_of_files
from pants_backend_clojure.scripts import read_script, settings_edn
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


# What the script that loads the files is told. It reads this file.
CHECK_REQUEST_FILE = "__check_request.edn"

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

    found = await find_namespaces_of_files(
        NamespacesOfFilesRequest(field_set.resolve.normalized_value(jvm), sources.snapshot.files), **implicitly()
    )

    # A file is checked by requiring its namespace. A file with no entry in what was found
    # declares none (to Clojure, at least: its `ns` form may be for ClojureScript alone), so
    # there is nothing to require. It is loaded by its path instead, relative to its source
    # root, which is where it sits on the classpath.
    namespaces = []
    files_without_namespace = []
    for file_path in sources.files:
        namespace = found.by_file.get(file_path)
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

    # `files` are relative to their source root, and so to the classpath.
    request_edn = settings_edn(namespaces=namespaces, files=files, skipped=skipped)
    loader_digest = await create_digest(
        CreateDigest(
            [
                FileContent("check_loader.clj", read_script("pants_clojure_check.clj")),
                FileContent(CHECK_REQUEST_FILE, request_edn.encode()),
            ]
        ),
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
        *first_party_namespaces.rules(),
        UnionRule(CheckRequest, ClojureCheckRequest),
    ]
