"""Linter for Clojure code using clj-kondo.

clj-kondo judges a file partly by what it knows of the namespaces the file uses: how many
arguments a function takes, whether a var is private or exists at all. It knows that from a
cache, one file per namespace, which it fills as it analyses code. So before any file is
linted, the cache it will be linted against is built, once for each resolve and in two stages:

1. The clj-kondo configuration that libraries ship for their own macros is copied out of the JARs
   of the resolve, and the JARs are analysed.
2. The first-party Clojure sources of the resolve are analysed, on top of that.

Every batch of files is then linted with that cache, and with nothing else: no cache directory
outlives a process. What a file is told about another namespace therefore depends on that
namespace's source and on nothing that happened before.

What a macro says in its own metadata about how it is to be read, clj-kondo writes down in
the run that analyses the macro and applies from its next run on. So the few first-party files
that may have such macros are analysed before all of them are. A stage that comes upon more such
configuration than it was given is run again, so that what it leaves is what clj-kondo
would settle on, and does not depend on how many times it happened to have been run.
"""

from __future__ import annotations

import glob
import logging
import posixpath
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from pants.base.glob_match_error_behavior import GlobMatchErrorBehavior
from pants.core.goals.lint import LintResult, LintTargetsRequest
from pants.core.util_rules.external_tool import (
    DownloadedExternalTool,
    download_external_tool,
)
from pants.core.util_rules.partitions import (
    Partition,
    PartitionerType,
    Partitions,
)
from pants.core.util_rules.source_files import SourceFilesRequest, determine_source_files
from pants.engine.fs import EMPTY_DIGEST, CreateDigest, Digest, DigestSubset, Directory, MergeDigests, PathGlobs
from pants.engine.internals.graph import find_all_targets
from pants.engine.intrinsics import (
    create_digest,
    digest_subset_to_digest,
    digest_to_snapshot,
    execute_process,
    get_digest_contents,
    merge_digests,
    path_globs_to_digest,
)
from pants.engine.platform import Platform
from pants.engine.process import FallibleProcessResult, Process
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import Target
from pants.jvm.resolve.coursier_fetch import (
    coursier_fetch_lockfile,
    get_coursier_lockfile_for_resolve,
)
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmResolveField
from pants.util.logging import LogLevel
from pants.util.strutil import pluralize

from pants_backend_clojure.clj_kondo_config import config_paths
from pants_backend_clojure.clj_kondo_macros import may_configure_macros, needs_two_passes
from pants_backend_clojure.subsystems.clj_kondo import CLJ_KONDO_ENV, CljKondo
from pants_backend_clojure.target_types import CljKondoFieldSet, ClojureSourceField

logger = logging.getLogger(__name__)

# Where clj-kondo keeps its cache and the configuration it copies out of libraries, relative to
# the directory it runs in. It writes more into the cache directory than is taken from it here:
# markers for the JARs it has seen, whose names differ from run to run, and a lock file.
_CONFIG_DIR = ".clj-kondo"
_CACHE_DIR = f"{_CONFIG_DIR}/.cache"
_CACHED_ANALYSIS = tuple(f"{_CACHE_DIR}/v1/{language}" for language in ("clj", "cljc", "cljs"))
# Configuration that libraries ship in their JARs, copied out by `--copy-configs`.
_IMPORTED_CONFIGS = f"{_CONFIG_DIR}/imports"
# Configuration that macros carry in their own metadata (`:clj-kondo/lint-as` and the like),
# which clj-kondo writes here when it analyses the macro, and applies from the next run on.
_INLINE_CONFIGS = f"{_CONFIG_DIR}/inline-configs"
# Copies of macros that are marked with `:clj-kondo/macroexpand-hook`, so that clj-kondo can expand
# them. It has done this since version 2026.05.25. For each copy, `_INLINE_CONFIGS` has a hook that
# refers to it, and without the copy every use of the macro is an error. So the two belong together.
_GENERATED_MACROS = f"{_CONFIG_DIR}/clj_kondo/gen_macros"
# Everything that clj-kondo learns from macros.
_MACRO_CONFIGS = (_INLINE_CONFIGS, _GENERATED_MACROS)
_MACRO_CONFIG_FILES = tuple(f"{directory}/**" for directory in _MACRO_CONFIGS)
# What one run of clj-kondo leaves for the next.
_ANALYSIS = (*_CACHED_ANALYSIS, *_MACRO_CONFIGS)

# How often one analysis is run at most, while it keeps finding new configuration in macros.
_MAX_ANALYSES = 5

# Above this many characters of file names, clj-kondo is given directories to analyse and not
# the files one by one: a command line has only so much room.
_MAX_FILE_ARGUMENTS = 200_000

# clj-kondo's exit codes for "no findings", "warnings" and "errors". Any other is clj-kondo
# itself failing.
_LINTED = (0, 2, 3)

# Options that `[clj-kondo].args` may not have: see `clj_kondo_lint`.
_ARGS_THAT_DEFEAT_THE_LINT = frozenset({"--dependencies", "--skip-lint", "--cache", "--cache-dir"})

# How clj-kondo's output begins when it has printed its version or its usage text and done
# nothing else. It does that, and exits 0, for `--help` and `--version`, and whenever `--lint`
# ends up with no file to lint. What it prints after linting never begins so: findings begin
# with a file name, and the other output formats with a brace.
_NOT_LINTING = "clj-kondo v"


class CljKondoRequest(LintTargetsRequest):
    field_set_type = CljKondoFieldSet
    tool_subsystem = CljKondo  # type: ignore[assignment]
    partitioner_type = PartitionerType.CUSTOM


@dataclass(frozen=True)
class CljKondoPartitionMetadata:
    """What every batch of a resolve is linted with."""

    resolve: str
    # clj-kondo's cache, filled with the analysis of the resolve's JARs and of its first-party
    # sources, and the configuration that the libraries ship: all under `.clj-kondo/`.
    analysis_digest: Digest

    @property
    def description(self) -> str:
        return f"clj-kondo (resolve: {self.resolve})"


def libraries_configured_in(config_tree_files: Iterable[str]) -> set[tuple[str, str]]:
    """The libraries, as (organisation, name), that a `.clj-kondo` tree has configuration for.

    clj-kondo copies a library's configuration to `.clj-kondo/imports/<org>/<lib>/`, and before
    that copied it to `.clj-kondo/<org>/<lib>/`. It reads both, and people commit either.
    """
    libraries = set()
    for path in config_tree_files:
        parts = path.split("/")
        if parts[0] != _CONFIG_DIR:
            continue
        if len(parts) >= 5 and parts[1] == "imports":
            libraries.add((parts[2], parts[3]))
        elif len(parts) >= 4 and parts[1] not in ("imports", ".cache"):
            libraries.add((parts[1], parts[2]))
    return libraries


# These helpers must stay above the rules that await them: Pants reads a rule's awaited calls
# when the rule is declared, and takes a helper defined further down for a rule of its own.
def clj_kondo_process(argv: Iterable[str], input_digest: Digest, description: str, output_directories: tuple[str, ...] = ()) -> Process:
    """A clj-kondo process as this goal runs it: every one is made here."""
    return Process(
        argv=tuple(argv),
        input_digest=input_digest,
        output_directories=output_directories,
        env=CLJ_KONDO_ENV,
        description=description,
        level=LogLevel.DEBUG,
    )


def _raise_unless_linted(result: FallibleProcessResult, description: str) -> None:
    if result.exit_code not in _LINTED:
        raise Exception(
            f"clj-kondo failed (exit code {result.exit_code}) when asked to: {description}\n\n"
            "This is clj-kondo itself failing, not something it found in the code. One known cause is a file in "
            "the repository's `.clj-kondo/` directory that it cannot read as configuration, such as a `config.edn` "
            "that is not valid EDN.\n\n"
            f"Stdout:\n{result.stdout.decode(errors='replace')}\n\nStderr:\n{result.stderr.decode(errors='replace')}"
        )


async def _analysis_of(description: str, argv: tuple[str, ...], input_digest: Digest, output_directories: tuple[str, ...]) -> Digest:
    """Run clj-kondo to fill its cache, and return what it wrote to `output_directories`."""
    result = await execute_process(clj_kondo_process(argv, input_digest, description, output_directories), **implicitly())
    _raise_unless_linted(result, description)
    return result.output_digest


async def _subset(digest: Digest, globs: Iterable[str]) -> Digest:
    return await digest_subset_to_digest(DigestSubset(digest, PathGlobs(globs)))


async def _file_names(digest: Digest) -> set[str]:
    return set((await digest_to_snapshot(digest)).files)


async def _has_files(digest: Digest) -> bool:
    return bool(await _file_names(digest))


async def _settled_analysis_of(
    description: str, argv: tuple[str, ...], input_digest: Digest, analysis: Digest, *, or_else: Digest | None = None
) -> Digest:
    """Analyse the same files until what clj-kondo knows about macros no longer changes.

    `analysis` is what is known before. clj-kondo applies what a macro says about itself only from
    the next run on. Usually a second run is enough. It takes more if a macro defines another
    macro that has such configuration: clj-kondo only sees the second one once it understands the first.

    `or_else` is what to begin with instead if `analysis` turns out to have configuration that does not count.
    """
    known = await _subset(analysis, _MACRO_CONFIG_FILES)
    # One more where the first may have to be dropped.
    for run in range(_MAX_ANALYSES if or_else is None else _MAX_ANALYSES + 1):
        analysis = await _analysis_of(
            f"{description}, with the configuration of their macros" if run else description,
            argv,
            await merge_digests(MergeDigests([input_digest, analysis])),
            _ANALYSIS,
        )
        found = await _subset(analysis, _MACRO_CONFIG_FILES)
        if or_else is not None and not run and await _file_names(known) - await _file_names(found):
            # Two files have the same namespace, and clj-kondo only keeps the configuration of the last one.
            # This analysis used that of the other one, so do it again as if that had not been found.
            # (Not by a call of this function: Pants would never finish loading a rule helper that calls itself.)
            analysis, known = or_else, await _subset(or_else, _MACRO_CONFIG_FILES)
            continue
        if found == known:
            break
        known = found
    return analysis


@dataclass(frozen=True)
class UserConfigRequest:
    """Asks for the repository's own clj-kondo configuration."""


@dataclass(frozen=True)
class UserConfig:
    """The repository's `.clj-kondo/` directory, and the directories that its `:config-paths` name."""

    digest: Digest


# A rule, and not a helper like those above, so that it is done once however many batches there
# are, and warns once.
@rule
async def find_user_config(_: UserConfigRequest, clj_kondo: CljKondo) -> UserConfig:
    """The repository's `.clj-kondo/` directory: its `config.edn`, hooks, and the library
    configuration committed there. And the directories elsewhere in the repository that
    `:config-paths` in its `config.edn` names, each of which can name more.

    Pants only sees `.clj-kondo/` if the repository un-ignores the directory, since Pants ignores
    every directory whose name starts with a dot: `[GLOBAL].pants_ignore.add = ["!/.clj-kondo/"]`.

    What a developer's own clj-kondo has written there is left out: its cache, and the
    configuration it has collected from macros. Both depend on what was linted before, on that
    machine, and both are made afresh here from the sources.
    """
    if not clj_kondo.config_discovery:
        return UserConfig(EMPTY_DIGEST)
    digest = await path_globs_to_digest(
        PathGlobs(
            [f"{_CONFIG_DIR}/**", f"!{_CACHE_DIR}/**", *(f"!{files}" for files in _MACRO_CONFIG_FILES)],
            glob_match_error_behavior=GlobMatchErrorBehavior.ignore,
        ),
    )

    seen = {_CONFIG_DIR}
    to_read = [_CONFIG_DIR]
    not_found = []
    while to_read:
        configs = await get_digest_contents(await _subset(digest, [f"{glob.escape(directory)}/config.edn" for directory in to_read]))
        to_read = []
        for config in configs:
            for path in config_paths(config.content.decode(errors="replace")):
                # As clj-kondo does, relative to the directory of the config that names it.
                directory = posixpath.normpath(posixpath.join(posixpath.dirname(config.path), path))
                if directory in seen:
                    continue
                seen.add(directory)
                # Outside the repository, or all of it.
                if directory in (".", "..") or directory.startswith(("/", "../")):
                    not_found.append((path, config.path))
                    continue
                if directory.startswith(f"{_CONFIG_DIR}/"):
                    found = await _subset(digest, [f"{glob.escape(directory)}/**"])
                else:
                    found = await path_globs_to_digest(
                        PathGlobs([f"{glob.escape(directory)}/**"], glob_match_error_behavior=GlobMatchErrorBehavior.ignore)
                    )
                if not await _has_files(found):
                    not_found.append((path, config.path))
                    continue
                digest = await merge_digests(MergeDigests([digest, found]))
                to_read.append(directory)

    for path, config_file in not_found:
        logger.warning(
            f"clj-kondo runs without the configuration in {path!r}, which `:config-paths` in {config_file} names: "
            "Pants sees no files there. The path is relative to the directory of that config file, and has to lead to a "
            "directory inside the repository, below its root. If the directory exists, a pattern in `.gitignore` or in "
            "`[GLOBAL].pants_ignore` probably matches it; an entry that starts with `!` in `[GLOBAL].pants_ignore.add` "
            "brings it back."
        )
    return UserConfig(digest)


def _to_analyse(files: tuple[str, ...]) -> tuple[str, ...]:
    """What to name to clj-kondo to have it analyse these files, which are all the Clojure files of its sandbox."""
    if sum(len(file) + 1 for file in files) <= _MAX_FILE_ARGUMENTS:
        return files  # In order of name.
    # The directories they are in, then. The sandbox holds no Clojure but these files, and the
    # hooks in directories that `:config-paths` names, which do no harm in the cache. clj-kondo's
    # own directory is not one of them, whatever lives there.
    return tuple(sorted({file.split("/")[0] for file in files} - {_CONFIG_DIR}))


async def _analysis_for_resolve(
    resolve: str,
    first_party: Iterable[Target],
    clj_kondo: CljKondo,
    jvm: JvmSubsystem,
    downloaded_clj_kondo: DownloadedExternalTool,
    user_config_tree: Digest,
    libraries_user_configures: set[tuple[str, str]],
) -> Digest:
    """clj-kondo's cache for one resolve, and the configuration to lint with.

    clj-kondo is not asked to work in parallel in either stage. Where two JARs, or two files,
    define one namespace, it keeps what it analysed last, and in parallel which that is
    changes from run to run. Here it is always the same one: the last in the order given.
    """
    # clj-kondo must find a `.clj-kondo` directory where it runs. Without one it copies no
    # configuration, and when told where its cache is it fails outright (a NullPointerException,
    # as of 2026.01.19) without analysing anything.
    scaffold = await create_digest(CreateDigest([Directory(_CACHE_DIR)]))
    tool_and_config = await merge_digests(MergeDigests([downloaded_clj_kondo.digest, scaffold, user_config_tree]))
    analyse = (downloaded_clj_kondo.exe, "--dependencies", "--cache-dir", _CACHE_DIR)  # Fill the cache; report nothing.

    # Stage 1: the JARs.
    analysis = EMPTY_DIGEST  # The cache, and the configuration found in macros.
    library_configs = EMPTY_DIGEST  # The configuration that libraries ship.
    if clj_kondo.use_classpath:
        # The resolve key is made from the resolve's name. Asking for it by way of targets
        # would have Pants compile first-party code.
        lockfile_path = jvm.resolves[resolve]
        lockfile_digest = await path_globs_to_digest(
            PathGlobs(
                [lockfile_path],
                glob_match_error_behavior=GlobMatchErrorBehavior.error,
                description_of_origin=f"The resolve `{resolve}` from `[jvm].resolves`",
            )
        )
        lockfile = await get_coursier_lockfile_for_resolve(CoursierResolveKey(resolve, lockfile_path, lockfile_digest))
        # Every JAR of the resolve, not only those of artifacts that are declared: code can call
        # into a library that came along as another's dependency.
        jars = await coursier_fetch_lockfile(lockfile)
        jar_names = sorted({name for jar in jars for name in jar.filenames})
        if jar_names:
            only_jars = await merge_digests(MergeDigests(jar.digest for jar in jars))
            # Copied without the repository's own configuration in sight, and not in the run that
            # analyses the JARs. clj-kondo copies to `.clj-kondo/<org>/<lib>/`, and not to
            # `.clj-kondo/imports/`, if it finds a `config.edn` two directories down in
            # `.clj-kondo/`, be it a library's or not. It reads `imports/` either way.
            copied = await _analysis_of(
                f"Copy the clj-kondo configuration out of the {pluralize(len(jar_names), 'JAR')} of the resolve `{resolve}`",
                (downloaded_clj_kondo.exe, "--copy-configs", "--skip-lint", "--lint", *jar_names),
                await merge_digests(MergeDigests([downloaded_clj_kondo.digest, scaffold, only_jars])),
                (_IMPORTED_CONFIGS,),
            )
            # What is committed for a library is what its owner wants, so the library's own is dropped.
            library_configs = await _subset(
                copied,
                [
                    f"{_IMPORTED_CONFIGS}/**",
                    *(
                        f"!{_IMPORTED_CONFIGS}/{glob.escape(organisation)}/{glob.escape(library)}/**"
                        for organisation, library in sorted(libraries_user_configures)
                    ),
                ],
            )
        if jar_names and not clj_kondo.library_configs_only:
            # The repository's own configuration is there while the libraries are analysed:
            # its `:lint-as` and hooks say how to read macros, the libraries' included.
            with_jars = await merge_digests(MergeDigests([tool_and_config, library_configs, only_jars]))
            description = f"Analyse the {pluralize(len(jar_names), 'JAR')} of the resolve `{resolve}` for clj-kondo"
            analyse_jars = (*analyse, "--lint", *jar_names)
            analysis = await _settled_analysis_of(description, analyse_jars, with_jars, EMPTY_DIGEST)

    # Stage 2: the first-party sources of the resolve. All of them, whichever files were asked
    # to be linted: what a file is told about the namespaces it uses must not depend on what
    # else was on the command line.
    sources = await determine_source_files(SourceFilesRequest(target[ClojureSourceField] for target in first_party))
    files = sources.snapshot.files
    analyse_files = (*analyse, "--lint", *_to_analyse(files))
    description = f"Analyse the {pluralize(len(files), 'first-party Clojure file')} of the resolve `{resolve}` for clj-kondo"
    with_config = await merge_digests(MergeDigests([tool_and_config, library_configs]))

    # Macros can carry clj-kondo configuration in their metadata. It has to be known before all files
    # are analysed, so the few files that may contain such macros are analysed first. Editing any
    # other file does not run this step again.
    of_libraries = analysis
    contents = await get_digest_contents(sources.snapshot.digest)
    with_macros = tuple(sorted(file.path for file in contents if may_configure_macros(file.content)))
    if with_macros:
        # The user's, what the libraries ship, and what the macros of the libraries say.
        config = await get_digest_contents(
            await merge_digests(MergeDigests([user_config_tree, library_configs, await _subset(analysis, _MACRO_CONFIG_FILES)]))
        )
        # Otherwise this step is left out. The pass over all files below then finds the
        # configuration, and is repeated with the results of the first one.
        if not needs_two_passes(
            ((file.path, file.content) for file in contents),
            ((file.path, file.content) for file in config),
            check_hooks=clj_kondo.two_passes_for_hooks,
        ):
            only_with_macros = await _subset(sources.snapshot.digest, [glob.escape(file) for file in with_macros])
            macro_configs = await _analysis_of(
                f"Look for clj-kondo configuration in the macros of {pluralize(len(with_macros), 'file')} of the resolve `{resolve}`",
                (*analyse, "--lint", *_to_analyse(with_macros)),
                await merge_digests(MergeDigests([with_config, only_with_macros, analysis])),
                _MACRO_CONFIGS,
            )
            # Keep the configuration, which includes that of the libraries' macros, but not the
            # analysis of these files: that was done without the configuration.
            libraries_analysis = await _subset(analysis, [f"{directory}/**" for directory in _CACHED_ANALYSIS])
            analysis = await merge_digests(MergeDigests([libraries_analysis, macro_configs]))

    with_sources = await merge_digests(MergeDigests([with_config, sources.snapshot.digest]))
    analysis = await _settled_analysis_of(description, analyse_files, with_sources, analysis, or_else=of_libraries)

    return await merge_digests(MergeDigests([scaffold, analysis, library_configs]))


@rule
async def partition_clj_kondo_by_resolve(
    request: CljKondoRequest.PartitionRequest,
    jvm: JvmSubsystem,
    clj_kondo: CljKondo,
    platform: Platform,
) -> Partitions:
    """Partition clj-kondo lint targets by JVM resolve, and build each resolve's cache.

    Each resolve has its own third-party dependencies, so files are linted resolve by resolve.
    The cache is built here, once for a resolve, and handed to every batch of it.
    """
    # A request that makes its own partitions also has to see to its own `skip` option.
    if clj_kondo.skip:
        return Partitions()

    resolves_to_field_sets: dict[str, list[CljKondoFieldSet]] = defaultdict(list)
    for field_set in request.field_sets:
        resolves_to_field_sets[field_set.resolve.normalized_value(jvm)].append(field_set)
    if not resolves_to_field_sets:
        return Partitions()

    # Every target of the repository is asked for only now. Pants makes this request on every
    # `pants lint`, with Clojure files to lint or without, and none of that is worth doing (or
    # worth failing over, if a BUILD file somewhere is broken) when nothing is to be linted.
    first_party_by_resolve: dict[str, list[Target]] = defaultdict(list)
    for target in await find_all_targets(**implicitly()):
        if target.has_field(ClojureSourceField) and target.has_field(JvmResolveField):
            first_party_by_resolve[target[JvmResolveField].normalized_value(jvm)].append(target)

    downloaded_clj_kondo, user_config = await concurrently(
        download_external_tool(clj_kondo.get_request(platform)),
        find_user_config(UserConfigRequest(), **implicitly()),
    )
    libraries_user_configures = libraries_configured_in((await digest_to_snapshot(user_config.digest)).files)

    resolves = sorted(resolves_to_field_sets)
    analyses = await concurrently(
        _analysis_for_resolve(
            resolve,
            first_party_by_resolve[resolve],
            clj_kondo,
            jvm,
            downloaded_clj_kondo,
            user_config.digest,
            libraries_user_configures,
        )
        for resolve in resolves
    )
    return Partitions(
        Partition(tuple(resolves_to_field_sets[resolve]), CljKondoPartitionMetadata(resolve=resolve, analysis_digest=analysis))
        for resolve, analysis in zip(resolves, analyses, strict=True)
    )


@rule(desc="Lint with clj-kondo", level=LogLevel.DEBUG)
async def clj_kondo_lint(
    request: CljKondoRequest.Batch,
    clj_kondo: CljKondo,
    platform: Platform,
) -> LintResult:
    """Lint a batch of Clojure source files with clj-kondo, against the cache of their resolve."""
    downloaded_clj_kondo = await download_external_tool(clj_kondo.get_request(platform))

    refused = [arg for arg in clj_kondo.args if arg.split("=")[0] in _ARGS_THAT_DEFEAT_THE_LINT]
    if refused:
        raise ValueError(
            f"`[clj-kondo].args` has {', '.join(refused)}, which `pants lint` cannot be run with. Options that have "
            "clj-kondo analyse without reporting (`--dependencies`, `--skip-lint`) would make every lint pass; options "
            "that move or switch off its cache (`--cache`, `--cache-dir`) would take away what it has been told about "
            "the dependencies and the other files. Remove the option."
        )

    # The repository's configuration: its config file, hooks and library configuration.
    # And a `.clj-kondo` directory in any case: without one where it runs, clj-kondo goes
    # looking in the directories above, which are the machine's and not the repository's.
    user_config = await find_user_config(UserConfigRequest(), **implicitly())
    own_config_directory = await create_digest(CreateDigest([Directory(_CONFIG_DIR)]))

    source_files = await determine_source_files(
        SourceFilesRequest(element.sources for element in request.elements),
    )

    # The cache and the libraries' configuration, from the partition. A file is told about the
    # namespaces it uses by this cache and by nothing else, so the cache is named to clj-kondo
    # only where there is one: without a `.clj-kondo` directory it cannot be given a cache.
    metadata = request.partition_metadata
    analysis_digest = metadata.analysis_digest if metadata else EMPTY_DIGEST
    cache_args = ("--cache-dir", _CACHE_DIR) if metadata else ()

    input_digest = await merge_digests(
        MergeDigests(
            [
                source_files.snapshot.digest,
                downloaded_clj_kondo.digest,
                own_config_directory,
                user_config.digest,
                analysis_digest,
            ]
        ),
    )

    # User args go before `--lint`: an option placed between `--lint` and the file paths leaves
    # `--lint` with no paths (the paths become that option's values), and clj-kondo then prints
    # its usage text and exits 0 without linting anything.
    argv = [
        downloaded_clj_kondo.exe,
        *cache_args,
        *clj_kondo.args,
        "--lint",
        *source_files.snapshot.files,
    ]

    result = await execute_process(
        clj_kondo_process(argv, input_digest, f"Run clj-kondo on {pluralize(len(source_files.snapshot.files), 'file')}."),
        **implicitly(),
    )
    if result.stdout.decode(errors="replace").startswith(_NOT_LINTING):
        # Reported as it stands this would be a lint that found nothing wrong.
        raise ValueError(
            f"clj-kondo linted nothing: it printed its version or usage text and stopped. `[clj-kondo].args` is "
            f"{list(clj_kondo.args)!r}; an option there that asks for exactly that, such as `--help` or `--version`, "
            "does it. Remove the option.\n\n"
            f"clj-kondo's output:\n{result.stdout.decode(errors='replace')}"
        )

    return LintResult(
        exit_code=result.exit_code,
        stdout=result.stdout.decode(),
        stderr=result.stderr.decode(),
        linter_name="clj-kondo",
        partition_description=metadata.description if metadata else None,
    )


def rules():
    return [
        *collect_rules(),
        *CljKondoRequest.rules(),
    ]
