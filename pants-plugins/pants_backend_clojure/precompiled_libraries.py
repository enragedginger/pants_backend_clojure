"""Third-party Clojure libraries, compiled for the JVMs that run tests.

Libraries ship as source, and a JVM that loads one compiles it. A test file runs in a JVM of its
own, so without this it compiles every library it uses, each time it runs.

The libraries of a resolve are compiled together. That takes three processes, with the code in `scripts/precompile/`:

1. `change_compiler.clj` makes the changes to Clojure's compiler that the next one needs.
2. `compile.clj` compiles the library namespaces that first-party code requires, and what those
   require, each into a directory of its own.
3. `check.clj` loads each of them again from its classes, in a fresh JVM. Some libraries compile and
   then do not load. What is left is written out as one JAR for each library JAR.

What stays as source:

- a namespace that does not compile, or does not load from its classes;
- one that the user excludes, and one that first-party code has a file for, among `resources` as well;
- one that needs a namespace or a class that no library of the resolve has;
- one that several JARs have, with files that differ;
- one that defines something a second time, or that another library changes, for a JAR can have only one class of a name;
- one that has classes in its JAR and makes more as it is loaded, for a test would not have those (its own classes are
  used, and nothing is compiled against them);
- one that turns assertions off (a test that has such a library on its classpath is given no classes at all, because
  assertions then stay off for whatever it loads next);
- one that asks whether a namespace is loaded that it does not itself require, or uses a record or type of it, for that
  depends on what a test loads, and in which order;
- one with a `case` on classes, whose hash codes are other ones in each JVM;
- every namespace that needs one of these. Classes are loaded by the JVM's class loader, and what
  Clojure compiles as it runs by a child of that one: compiled code cannot see a protocol, record
  or type that is still source (https://clojure.atlassian.net/browse/CLJ-1544).

A test is given the classes of a library only if its classpath has that library and every JAR
that the classes were compiled against (see `PrecompiledLibraries.for_classpath`): those of the
namespaces that it required, and of the Java classes that its code, or a macro that it uses, looked up as it was
compiled. A macro can ask in ways that are not noticed, and look at other things, such as a file on
the classpath: the README says so.

The classes come out the same, byte for byte, whatever else was compiled with them. So when a
library changes, or another is used for the first time, the JARs of the others stay as they were,
and with them the cached results of the tests that use only those.
"""

from __future__ import annotations

import json
import logging
import os.path
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePath

from pants.core.target_types import ResourceSourceField
from pants.engine.environment import ChosenLocalEnvironmentName, EnvironmentName
from pants.engine.fs import EMPTY_DIGEST, CreateDigest, Digest, DigestSubset, FileContent, PathGlobs, RemovePrefix
from pants.engine.intrinsics import (
    create_digest,
    digest_subset_to_digest,
    execute_process,
    get_digest_contents,
    remove_prefix,
)
from pants.engine.process import FallibleProcessResult
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import AllTargets
from pants.jvm.compile import ClasspathEntry
from pants.jvm.jdk_rules import JdkEnvironment, JdkRequest, JvmProcess, jvm_process, prepare_jdk_environment
from pants.jvm.resolve.coordinate import Coordinate
from pants.jvm.resolve.coursier_fetch import CoursierLockfileEntry, coursier_fetch_one_coord, get_coursier_lockfile_for_resolve
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.subsystems import JvmSubsystem
from pants.source.source_root import SourceRootsRequest, get_optional_source_roots
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel

from pants_backend_clojure.config import CLOJURE_SOURCE_EXTENSIONS
from pants_backend_clojure.first_party_namespaces import (
    FirstPartyClojureNamespacesRequest,
    analyze_first_party_clojure_files,
    map_first_party_clojure_namespaces,
)
from pants_backend_clojure.first_party_namespaces import rules as first_party_namespaces_rules
from pants_backend_clojure.jar_entries import JarEntries, JarEntriesRequest, list_jar_entries
from pants_backend_clojure.jar_entries import rules as jar_entries_rules
from pants_backend_clojure.resolves import in_resolve
from pants_backend_clojure.scripts import script_namespaces
from pants_backend_clojure.target_types import ClojureSourceField, path_of
from pants_backend_clojure.utils.jar_analyzer import namespaces_for_jar_entries

logger = logging.getLogger(__name__)

# Clojure itself, whose JARs hold its classes. A resolve with nothing else has nothing to compile.
_CLOJURE_ITSELF = {("org.clojure", "clojure"), ("org.clojure", "spec.alpha"), ("org.clojure", "core.specs.alpha")}

# The scripts use `StackWalker`, and parts of the compiler that Clojure 1.9 does not have.
_OLDEST_JAVA = 9
_OLDEST_CLOJURE = (1, 10)

# Compiling the libraries of a large application takes half a minute. A library that waits for
# something as it loads would wait for ever.
_TIMEOUT_SECONDS = 15 * 60

_AGENTS = ("-agentlib:", "-agentpath:", "-javaagent:", "-Xrun")

_SCRIPTS = "__scripts"


@dataclass(frozen=True)
class PrecompiledLibrariesRequest:
    """Request for the libraries of a resolve, compiled for tests that run on `jdk`.

    Attributes:
        jvm_options: Options of the JVMs that run the tests. The code of a macro can depend on
            them, on a system property say, so libraries are compiled with the same.
        exclude: Namespaces to leave as source, and patterns for them that end in `.**`.
    """

    resolve: CoursierResolveKey
    jdk: JdkRequest
    jvm_options: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class PrecompiledLibrary:
    """The classes of one library: a digest that holds one JAR, named as the library's own is."""

    digest: Digest
    # The names of the other JARs that the classes were compiled against.
    needs: tuple[str, ...]


@dataclass(frozen=True)
class PrecompiledLibraries:
    """The libraries of a resolve that are compiled, by the name of the library's JAR."""

    libraries: FrozenDict[str, PrecompiledLibrary]
    # The JARs with a namespace that turns assertions off. They stay off for what a test loads after it.
    turn_assertions_off: tuple[str, ...] = ()

    def for_classpath(self, jars: Iterable[str]) -> dict[str, Digest]:
        """Those that can be used on a classpath with these JARs, by the name of the library's JAR.

        A library is left as source where the classpath lacks something that its classes were
        compiled against, and so is every library that needs it.
        """
        on_classpath = {os.path.basename(jar) for jar in jars}
        if not on_classpath.isdisjoint(self.turn_assertions_off):
            return {}
        usable = {jar for jar in self.libraries if jar in on_classpath}
        while True:
            left_as_source = {
                jar
                for jar in usable
                if not all(needed in usable if needed in self.libraries else needed in on_classpath for needed in self.libraries[jar].needs)
            }
            if not left_as_source:
                return {jar: self.libraries[jar].digest for jar in sorted(usable)}
            usable -= left_as_source


_NOTHING_PRECOMPILED = PrecompiledLibraries(FrozenDict())


@dataclass(frozen=True)
class FirstPartyFileNames:
    """What `require` and `load` find a first-party file by: its path from its source root, written as a munged namespace."""

    names: tuple[str, ...]


@rule(desc="Find the names of first-party Clojure files", level=LogLevel.DEBUG)
async def find_first_party_file_names(
    request: FirstPartyClojureNamespacesRequest, all_targets: AllTargets, jvm: JvmSubsystem
) -> FirstPartyFileNames:
    """Those of the Clojure sources of a resolve, and of Clojure files among resources.

    What a file declares does not count: with `in-ns` it is a part of a namespace, and its `ns` form can be wrong. A
    `resources` target has no resolve, so these are for all of them.
    """
    paths = [
        path_of(target[field])
        for target in all_targets
        for field in (ClojureSourceField, ResourceSourceField)
        if target.has_field(field) and (field is ResourceSourceField or in_resolve(target, jvm, request.resolve))
    ]
    files = [PurePath(path) for path in paths if path.endswith(CLOJURE_SOURCE_EXTENSIONS)]
    # One without a source root is no error here: only what depends on it has to have one.
    roots = await get_optional_source_roots(SourceRootsRequest.for_files([str(file) for file in files]))
    return FirstPartyFileNames(
        tuple(
            sorted(
                {
                    ".".join(file.relative_to(root.source_root.path).with_suffix("").parts)
                    for file, root in roots.path_to_optional_root.items()
                    if root.source_root
                }
            )
        )
    )


def names_to_leave_as_source(exclude: Iterable[str], first_party: Iterable[str], jars: Iterable[JarEntries]) -> tuple[str, ...]:
    """The names in `exclude`, and those of the files that both first-party code and one of the JARs have.

    Only those, for libraries are compiled again when this changes, and that is not to happen with
    each first-party file that is added.
    """
    in_jars = {namespace for jar in jars for namespace in namespaces_for_jar_entries(jar.entries)}
    return tuple(sorted({*exclude, *in_jars.intersection(first_party)}))


def _has_older_clojure(entries: Iterable[CoursierLockfileEntry]) -> bool:
    """Whether the resolve's Clojure is older than `_OLDEST_CLOJURE`. A fork under another name is taken to be new enough."""
    versions = [entry.coord.version for entry in entries if (entry.coord.group, entry.coord.artifact) == ("org.clojure", "clojure")]
    numbers = [re.match(r"(\d+)\.(\d+)", version) for version in versions]
    return any((int(number[1]), int(number[2])) < _OLDEST_CLOJURE for number in numbers if number)


def _lines(names: Iterable[str]) -> bytes:
    return "".join(f"{name}\n" for name in sorted(set(names))).encode()


def _dependencies_of_jars(entries: Iterable[CoursierLockfileEntry], jars: Iterable[ClasspathEntry]) -> bytes:
    """For each JAR a line with its name, and the names of all those that come with it wherever it is used."""

    def library(coord: Coordinate) -> tuple[str, str, str | None]:
        return coord.group, coord.artifact, coord.classifier

    names = {library(entry.coord): os.path.basename(jar.filenames[0]) for entry, jar in zip(entries, jars, strict=True)}
    return _lines(
        " ".join([names[library(entry.coord)], *sorted(names[library(coord)] for coord in entry.dependencies if library(coord) in names)])
        for entry in entries
    )


def _process_failed_message(resolve: str, step: str, result: FallibleProcessResult) -> str:
    output = "\n".join(part.decode(errors="replace").strip() for part in (result.stdout, result.stderr)).strip()
    return (
        f"The Clojure libraries of the resolve `{resolve}` could not be precompiled (to {step} them ended with exit code "
        f"{result.exit_code}), so tests load them from source, which is slower. A library may do something as it is loaded that "
        "stops the JVM or never ends: name its namespaces in `[clojure-test-runner].precompile_exclude`. Or an option in "
        "`[clojure-test-runner].jvm_options` may work only where tests run, such as one that names a file. To do without "
        f"precompiled libraries, set `[clojure-test-runner].precompile_libraries = false`.\n\n{output[-2000:]}"
    )


def _fetch_failed_message(resolve: str, error: Exception) -> str:
    return (
        f"The Clojure libraries of the resolve `{resolve}` could not be precompiled, so tests load them from source, which is "
        "slower. To compile them takes every JAR of the lockfile, and one could not be fetched. To do without precompiled "
        f"libraries, set `[clojure-test-runner].precompile_libraries = false`.\n\n{str(error)[-2000:]}"
    )


def _failed_namespaces_message(resolve: str, failed: Mapping[str, str]) -> str:
    shown = "\n".join(f"  {namespace}: {why}" for namespace, why in list(failed.items())[:10])
    more = f"\n  and {len(failed) - 10} more" if len(failed) > 10 else ""
    one = len(failed) == 1
    return (
        f"{len(failed)} library namespace{'' if one else 's'} of the resolve `{resolve}` cannot be precompiled. Tests load "
        f"{'it' if one else 'them'} from source, with every library namespace that requires {'it' if one else 'one of them'}, "
        f"as they would without precompiling:\n\n{shown}{more}\n\n"
        "To say that this is expected, name them in `[clojure-test-runner].precompile_exclude`. A pattern such as "
        "`some.library.**` takes in all namespaces under a name."
    )


class _StepFailed(Exception):
    pass


async def _output_of(process: JvmProcess, resolve: str, what: str) -> Digest:
    result = await execute_process(await jvm_process(**implicitly({process: JvmProcess})), **implicitly())
    if result.exit_code != 0:
        raise _StepFailed(_process_failed_message(resolve, what, result))
    return result.output_digest


async def _compile_and_check(
    request: PrecompiledLibrariesRequest, jdk: JdkEnvironment, requested: CreateDigest, library_entries: tuple[ClasspathEntry, ...]
) -> Digest:
    """What the last of the three steps wrote, in `checked`."""
    scripts, requested_digest = await concurrently(
        create_digest(script_namespaces("precompile")),
        create_digest(requested),
    )
    libraries = dict(ClasspathEntry.immutable_inputs(library_entries, prefix="__libraries"))
    library_jars = tuple(ClasspathEntry.immutable_inputs_args(library_entries, prefix="__libraries"))

    def step(name: str, *args: str, first_on_classpath: tuple[str, ...] = (), inputs: Mapping[str, Digest], **outputs) -> JvmProcess:
        return JvmProcess(
            jdk=jdk,
            argv=["clojure.main", "-m", f"precompile.{name}", *args],
            # With every JAR, for the one that has Clojure's compiler can be a fork with a name of its own.
            classpath_entries=(_SCRIPTS, *first_on_classpath, *library_jars),
            input_digest=EMPTY_DIGEST,
            extra_immutable_input_digests={**libraries, _SCRIPTS: scripts, **inputs},
            extra_jvm_options=(
                # A library that draws would otherwise open a window, or fail where there is no display.
                "-Djava.awt.headless=true",
                # One that waits for a debugger would wait for ever. No other agent is loaded either: its
                # file may be one that only the tests are given.
                *(option for option in request.jvm_options if not option.startswith(_AGENTS)),
            ),
            description=f"Precompile the Clojure libraries of the resolve `{request.resolve.name}` ({name})",
            level=LogLevel.DEBUG if name == "change-compiler" else LogLevel.INFO,
            timeout_seconds=_TIMEOUT_SECONDS,
            use_nailgun=False,
            **outputs,
        )

    compiler = await _output_of(
        step("change-compiler", "changed", inputs={}, output_directories=("changed",)), request.resolve.name, "prepare to compile"
    )
    compiled = await _output_of(
        step(
            "compile",
            "__requested",
            "compiled",
            first_on_classpath=("__compiler/changed",),
            inputs={"__compiler": compiler, "__requested": requested_digest},
            output_files=("compiled/classes.jar", "compiled/compiled.edn"),
        ),
        request.resolve.name,
        "compile",
    )
    return await _output_of(
        step(
            "check",
            "__compiled/compiled",
            "checked",
            first_on_classpath=("__compiled/compiled/classes.jar",),
            inputs={"__compiled": compiled},
            output_directories=("checked/jars",),
            output_files=("checked/precompiled.json",),
        ),
        request.resolve.name,
        "load",
    )


@rule(desc="Precompile Clojure libraries", level=LogLevel.DEBUG)
async def precompile_libraries(request: PrecompiledLibrariesRequest, local: ChosenLocalEnvironmentName) -> PrecompiledLibraries:
    resolve = request.resolve.name
    first_party_request = FirstPartyClojureNamespacesRequest(resolve)
    # The first-party code in the local environment, as for dependency inference, which has asked for the same.
    lockfile, first_party_files, first_party, first_party_names = await concurrently(
        get_coursier_lockfile_for_resolve(request.resolve),
        analyze_first_party_clojure_files(first_party_request, **implicitly({local.val: EnvironmentName})),
        map_first_party_clojure_namespaces(first_party_request, **implicitly({local.val: EnvironmentName})),
        find_first_party_file_names(first_party_request, **implicitly()),
    )
    if all((entry.coord.group, entry.coord.artifact) in _CLOJURE_ITSELF for entry in lockfile.entries):
        return _NOTHING_PRECOMPILED
    wanted = {namespace for required in first_party_files.requires.values() for namespace in required}
    wanted -= first_party.mapping.keys()
    if not wanted:
        return _NOTHING_PRECOMPILED
    jdk = await prepare_jdk_environment(**implicitly({request.jdk: JdkRequest}))
    if jdk.jre_major_version < _OLDEST_JAVA or _has_older_clojure(lockfile.entries):
        logger.debug(
            f"The Clojure libraries of the resolve `{resolve}` are loaded from source: to precompile them takes Java {_OLDEST_JAVA} "
            f"and Clojure {'.'.join(map(str, _OLDEST_CLOJURE))}, or newer."
        )
        return _NOTHING_PRECOMPILED

    # Clojure first: a library can come with an old copy of a namespace of Clojure's own, and the
    # first on the classpath is the one that is loaded.
    entries = sorted(lockfile.entries, key=lambda entry: (entry.coord.group, entry.coord.artifact) not in _CLOJURE_ITSELF)
    try:
        library_entries = await concurrently(coursier_fetch_one_coord(entry, **implicitly()) for entry in entries)
    except Exception as e:
        # A test needs only the JARs it depends on, and may well have them.
        logger.warning(_fetch_failed_message(resolve, e))
        return _NOTHING_PRECOMPILED
    jar_entries = await concurrently(
        list_jar_entries(JarEntriesRequest(entry.digest, entry.filenames[0]), **implicitly()) for entry in library_entries
    )
    requested = CreateDigest(
        [
            FileContent("wanted", _lines(wanted)),
            FileContent("dependencies", _dependencies_of_jars(entries, library_entries)),
            FileContent("source", _lines(names_to_leave_as_source(request.exclude, first_party_names.names, jar_entries))),
        ]
    )
    try:
        checked = await _compile_and_check(request, jdk, requested, library_entries)
    except _StepFailed as e:
        logger.warning(str(e))
        return _NOTHING_PRECOMPILED

    [report_file] = await get_digest_contents(await digest_subset_to_digest(DigestSubset(checked, PathGlobs(["checked/precompiled.json"]))))
    report = json.loads(report_file.content)
    if report["failed"]:
        logger.warning(_failed_namespaces_message(resolve, report["failed"]))
    from_source = "".join(f"\n  {namespace}: {why}" for namespace, why in report["from_source"].items())
    logger.debug(
        f"{report['namespaces']} library namespaces of the resolve `{resolve}` are precompiled, and "
        f"{len(report['from_source'])} are loaded from source{':' if from_source else '.'}{from_source}"
    )

    jars = await remove_prefix(RemovePrefix(checked, "checked")) if report["jars"] else EMPTY_DIGEST
    digests = await concurrently(digest_subset_to_digest(DigestSubset(jars, PathGlobs([f"jars/{jar}"]))) for jar in report["jars"])
    digests = await concurrently(remove_prefix(RemovePrefix(digest, "jars")) for digest in digests)
    return PrecompiledLibraries(
        FrozenDict(
            {jar: PrecompiledLibrary(digest, tuple(needs)) for (jar, needs), digest in zip(report["jars"].items(), digests, strict=True)}
        ),
        tuple(report["assertions_off"]),
    )


def rules():
    return [*collect_rules(), *first_party_namespaces_rules(), *jar_entries_rules()]
