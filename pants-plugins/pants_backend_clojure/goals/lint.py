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

A module of the repository can have a `.clj-kondo/config.edn` of its own. Each file is linted with the
nearest one above it. The first-party sources are still analysed in one run, with all of these
configurations combined. Apart, clj-kondo would know less: it works out what type a function
returns from the functions that it calls, and can only do that for namespaces of the same run.
"""

from __future__ import annotations

import glob
import logging
import posixpath
from collections import defaultdict
from collections.abc import Iterable, Mapping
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
from pants.engine.fs import (
    EMPTY_DIGEST,
    AddPrefix,
    CreateDigest,
    Digest,
    DigestSubset,
    Directory,
    FileContent,
    FileEntry,
    MergeDigests,
    PathGlobs,
    RemovePrefix,
)
from pants.engine.internals.graph import find_all_targets
from pants.engine.intrinsics import (
    add_prefix,
    create_digest,
    digest_subset_to_digest,
    digest_to_snapshot,
    execute_process,
    get_digest_contents,
    get_digest_entries,
    merge_digests,
    path_globs_to_digest,
    path_globs_to_paths,
    remove_prefix,
)
from pants.engine.platform import Platform
from pants.engine.process import FallibleProcessResult, Process
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import Target
from pants.jvm.dependency_inference.artifact_mapper import find_all_jvm_artifact_targets
from pants.jvm.resolve.coursier_fetch import (
    coursier_fetch_lockfile,
    get_coursier_lockfile_for_resolve,
)
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmResolveField
from pants.util.logging import LogLevel
from pants.util.strutil import pluralize

from pants_backend_clojure import git_dependencies
from pants_backend_clojure.clj_kondo_config import (
    WITHOUT_FILE_PATTERNS,
    CljKondoConfig,
    FilePatterns,
    combined_config,
    config_for_analysis,
    parse_config,
)
from pants_backend_clojure.clj_kondo_macros import HOOK_EXTENSIONS, may_configure_macros, needs_two_passes
from pants_backend_clojure.git_dependencies import GitLibraryNeedsRequest, find_needs_of_git_libraries
from pants_backend_clojure.jvm_artifact_validation import validate_local_jar_paths
from pants_backend_clojure.resolve_source_roots import in_resolve
from pants_backend_clojure.subsystems.clj_kondo import CLJ_KONDO_ENV, CljKondo
from pants_backend_clojure.target_types import CljKondoFieldSet, ClojureSourceField

logger = logging.getLogger(__name__)

# Where clj-kondo keeps its cache and the configuration it copies out of libraries, relative to
# the directory it runs in. It writes more into the cache directory than is taken from it here:
# markers for the JARs it has seen, whose names differ from run to run, and a lock file.
_CONFIG_DIR = ".clj-kondo"
_CACHE_DIR = f"{_CONFIG_DIR}/.cache"
_CACHED_ANALYSIS = tuple(f"{_CACHE_DIR}/v1/{language}" for language in ("clj", "cljc", "cljs"))
# For the analysis with the configurations of several modules. The first directory has what libraries
# and macros say. The second has a configuration that combines those of the modules. clj-kondo gives
# precedence to the second, as it does to a user's `config.edn`.
_ANALYSIS_CONFIG_DIR = ".pants-clj-kondo/found"
_COMBINED_CONFIG_DIR = ".pants-clj-kondo/combined"

# In a configuration directory, whichever it is:
#
# Configuration that libraries ship in their JARs, copied out by `--copy-configs`.
_IMPORTS = "imports"
# Configuration that macros carry in their own metadata (`:clj-kondo/lint-as` and the like),
# which clj-kondo writes here when it analyses the macro, and applies from the next run on.
_INLINE_CONFIGS = "inline-configs"
# Copies of macros that are marked with `:clj-kondo/macroexpand-hook`, so that clj-kondo can expand
# them. It has done this since version 2026.05.25. For each copy, `_INLINE_CONFIGS` has a hook that
# refers to it, and without the copy every use of the macro is an error. So the two belong together.
_GENERATED_MACROS = "clj_kondo/gen_macros"
# Everything that clj-kondo learns from macros.
_MACRO_CONFIGS = (_INLINE_CONFIGS, _GENERATED_MACROS)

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
    # sources, and the configuration that the libraries and the macros have.
    analysis_digest: Digest
    # The `.clj-kondo` directory that has the configuration to lint with.
    config_dir: str = _CONFIG_DIR

    @property
    def description(self) -> str:
        config = "" if self.config_dir == _CONFIG_DIR else f", configuration: {self.config_dir}"
        return f"clj-kondo (resolve: {self.resolve}{config})"


def libraries_configured_in(config_tree_files: Iterable[str], config_dir: str = _CONFIG_DIR) -> set[tuple[str, str]]:
    """The libraries, as (organisation, name), that a `.clj-kondo` tree has configuration for.

    clj-kondo copies a library's configuration to `.clj-kondo/imports/<org>/<lib>/`, and before
    that copied it to `.clj-kondo/<org>/<lib>/`. It reads both, and people commit either.
    """
    libraries = set()
    for path in config_tree_files:
        if not path.startswith(f"{config_dir}/"):
            continue
        parts = path.removeprefix(f"{config_dir}/").split("/")
        if len(parts) >= 4 and parts[0] == _IMPORTS:
            libraries.add((parts[1], parts[2]))
        elif len(parts) >= 3 and parts[0] not in (_IMPORTS, ".cache"):
            libraries.add((parts[0], parts[1]))
    return libraries


def _macro_configs(config_dir: str) -> tuple[str, ...]:
    return tuple(f"{config_dir}/{directory}" for directory in _MACRO_CONFIGS)


def _files_in(directories: Iterable[str]) -> tuple[str, ...]:
    return tuple(f"{glob.escape(directory)}/**" for directory in directories)


def _module_of(config_dir: str) -> str:
    """The directory that a `.clj-kondo` directory is in, which is empty for the root of the repository."""
    return posixpath.dirname(config_dir)


def _extra_config_dir(config_dir: str) -> str | None:
    return _COMBINED_CONFIG_DIR if config_dir == _ANALYSIS_CONFIG_DIR else None


def _config_dir_args(config_dir: str) -> tuple[str, ...]:
    """clj-kondo finds the one in the directory that it runs in by itself."""
    return () if config_dir == _CONFIG_DIR else ("--config-dir", config_dir)


# These helpers must stay above the rules that await them: Pants reads a rule's awaited calls
# when the rule is declared, and takes a helper defined further down for a rule of its own.
def clj_kondo_process(
    argv: Iterable[str],
    input_digest: Digest,
    description: str,
    output_directories: tuple[str, ...] = (),
    extra_config_dir: str | None = None,
) -> Process:
    """A clj-kondo process as this goal runs it: every one is made here."""
    return Process(
        argv=tuple(argv),
        input_digest=input_digest,
        output_directories=output_directories,
        env={**CLJ_KONDO_ENV, **({"CLJ_KONDO_EXTRA_CONFIG_DIR": extra_config_dir} if extra_config_dir else {})},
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


async def _analysis_of(
    description: str,
    argv: tuple[str, ...],
    input_digest: Digest,
    output_directories: tuple[str, ...],
    extra_config_dir: str | None = None,
) -> Digest:
    """Run clj-kondo to fill its cache, and return what it wrote to `output_directories`."""
    process = clj_kondo_process(argv, input_digest, description, output_directories, extra_config_dir)
    result = await execute_process(process, **implicitly())
    _raise_unless_linted(result, description)
    return result.output_digest


async def _subset(digest: Digest, globs: Iterable[str]) -> Digest:
    return await digest_subset_to_digest(DigestSubset(digest, PathGlobs(globs)))


async def _file_names(digest: Digest) -> set[str]:
    return set((await digest_to_snapshot(digest)).files)


async def _has_files(digest: Digest) -> bool:
    return bool(await _file_names(digest))


async def _settled_analysis_of(
    description: str,
    argv: tuple[str, ...],
    input_digest: Digest,
    analysis: Digest,
    config_dir: str = _CONFIG_DIR,
    *,
    or_else: Digest | None = None,
) -> Digest:
    """Analyse the same files until what clj-kondo knows about macros no longer changes.

    `analysis` is what is known before. clj-kondo applies what a macro says about itself only from
    the next run on. Usually a second run is enough. It takes more if a macro defines another
    macro that has such configuration: clj-kondo only sees the second one once it understands the first.

    `or_else` is what to begin with instead if `analysis` turns out to have configuration that does not count.
    """
    macro_configs = _macro_configs(config_dir)
    known = await _subset(analysis, _files_in(macro_configs))
    # One more where the first may have to be dropped.
    for run in range(_MAX_ANALYSES if or_else is None else _MAX_ANALYSES + 1):
        analysis = await _analysis_of(
            f"{description}, with the configuration of their macros" if run else description,
            argv,
            await merge_digests(MergeDigests([input_digest, analysis])),
            (*_CACHED_ANALYSIS, *macro_configs),
            _extra_config_dir(config_dir),
        )
        found = await _subset(analysis, _files_in(macro_configs))
        if or_else is not None and not run and await _file_names(known) - await _file_names(found):
            # Two files have the same namespace, and clj-kondo only keeps the configuration of the last one.
            # This analysis used that of the other one, so do it again as if that had not been found.
            # (Not by a call of this function: Pants would never finish loading a rule helper that calls itself.)
            analysis, known = or_else, await _subset(or_else, _files_in(macro_configs))
            continue
        if found == known:
            break
        known = found
    return analysis


async def _moved(digest: Digest, source: str, destination: str) -> Digest:
    """The files of a digest that are all in the directory `source`, in the directory `destination`."""
    if source == destination or digest == EMPTY_DIGEST:
        return digest
    return await add_prefix(AddPrefix(await remove_prefix(RemovePrefix(digest, source)), destination))


@dataclass(frozen=True)
class UserConfigRequest:
    """Asks for the clj-kondo configuration that the repository has in one `.clj-kondo` directory."""

    config_dir: str = _CONFIG_DIR


@dataclass(frozen=True)
class UserConfig:
    """A `.clj-kondo/` directory of the repository, and the directories that its `:config-paths` name."""

    digest: Digest
    # The files in the directory itself.
    files: tuple[str, ...] = ()
    # The directory itself, and those that `:config-paths` name. Hooks are looked up in each.
    directories: tuple[str, ...] = ()
    # Its own, together with those of the directories that it names.
    patterns: FilePatterns = FilePatterns()

    def libraries(self, config_dir: str) -> set[tuple[str, str]]:
        return libraries_configured_in(self.files, config_dir)


def _merged_patterns(
    directory: str, parsed: Mapping[str, CljKondoConfig], named_by: Mapping[str, list[str]], within: tuple[str, ...] = ()
) -> FilePatterns:
    """The file patterns of a configuration directory: those of the directories it names, and then its own."""
    if directory not in parsed or directory in within:
        return FilePatterns()
    patterns = FilePatterns()
    for named in named_by[directory]:
        patterns = patterns.merged_with(_merged_patterns(named, parsed, named_by, (*within, directory)))
    return patterns.merged_with(parsed[directory].patterns)


# A rule, and not a helper like those above, so that it is done once however many batches there
# are, and warns once.
@rule
async def find_user_config(request: UserConfigRequest, clj_kondo: CljKondo) -> UserConfig:
    """A `.clj-kondo/` directory of the repository: its `config.edn`, hooks, and the library
    configuration committed there. And the directories elsewhere in the repository that
    `:config-paths` in its `config.edn` names, each of which can name more.

    Pants only sees `.clj-kondo/` if the repository un-ignores the directory, since Pants ignores
    every directory whose name starts with a dot: `[GLOBAL].pants_ignore.add = ["!.clj-kondo/"]`.

    What a developer's own clj-kondo has written there is left out: its cache, and the
    configuration it has collected from macros. Both depend on what was linted before, on that
    machine, and both are made afresh here from the sources.
    """
    if not clj_kondo.config_discovery:
        return UserConfig(EMPTY_DIGEST)

    def files_of(directory: str) -> PathGlobs:
        left_by_clj_kondo = _files_in((f"{directory}/.cache", *_macro_configs(directory)))
        return PathGlobs(
            [*_files_in([directory]), *(f"!{files}" for files in left_by_clj_kondo)],
            glob_match_error_behavior=GlobMatchErrorBehavior.ignore,
        )

    config_dir = request.config_dir
    digest = await path_globs_to_digest(files_of(config_dir))
    files = (await digest_to_snapshot(digest)).files

    seen = {config_dir}
    to_read = [config_dir]
    found_directories = [config_dir]
    not_found = []
    parsed: dict[str, CljKondoConfig] = {}
    named_by: dict[str, list[str]] = {}
    while to_read:
        configs = await get_digest_contents(await _subset(digest, [f"{glob.escape(directory)}/config.edn" for directory in to_read]))
        to_read = []
        for config in configs:
            named_in = posixpath.dirname(config.path)
            parsed[named_in] = parse_config(config.content.decode(errors="replace"))
            named_by[named_in] = []
            for path in parsed[named_in].config_paths:
                # As clj-kondo does, relative to the directory of the config that names it.
                directory = posixpath.normpath(posixpath.join(named_in, path))
                named_by[named_in].append(directory)
                if directory in seen:
                    continue
                seen.add(directory)
                # Outside the repository, or all of it.
                if directory in (".", "..") or directory.startswith(("/", "../")):
                    not_found.append((path, config.path))
                    continue
                if directory.startswith(f"{config_dir}/"):
                    found = await digest_subset_to_digest(DigestSubset(digest, files_of(directory)))
                else:
                    found = await path_globs_to_digest(files_of(directory))
                if not await _has_files(found):
                    not_found.append((path, config.path))
                    continue
                digest = await merge_digests(MergeDigests([digest, found]))
                to_read.append(directory)
                found_directories.append(directory)

    for path, config_file in not_found:
        logger.warning(
            f"clj-kondo runs without the configuration in {path!r}, which `:config-paths` in {config_file} names: "
            "Pants sees no files there. The path is relative to the directory of that config file, and has to lead to a "
            "directory inside the repository, below its root. If the directory exists, a pattern in `.gitignore` or in "
            "`[GLOBAL].pants_ignore` probably matches it; an entry that starts with `!` in `[GLOBAL].pants_ignore.add` "
            "brings it back."
        )
    patterns = _merged_patterns(config_dir, parsed, named_by)
    if config_dir != _CONFIG_DIR and patterns.error:
        logger.warning(
            f"Pants cannot use a file pattern in {config_dir}/config.edn, or in a configuration that it names: {patterns.error}. "
            "So clj-kondo is given all of its `:exclude-files` and `:output` patterns, and matches them with paths from the root "
            f"of the repository, not from {_module_of(config_dir)}."
        )
    return UserConfig(digest, files, tuple(found_directories), patterns)


def _to_analyse(files: tuple[str, ...]) -> tuple[str, ...]:
    """What to name to clj-kondo to have it analyse these files, which are all the Clojure files of its sandbox."""
    if sum(len(file) + 1 for file in files) <= _MAX_FILE_ARGUMENTS:
        return files  # In order of name.
    # The directories they are in, then. The sandbox holds no Clojure but these files and hooks. Those in a
    # `.clj-kondo` directory are left out. Those in other directories that `:config-paths` names do no
    # harm in the cache, unless a hook has the same namespace as code.
    return tuple(sorted({file.split("/")[0] for file in files} - {_CONFIG_DIR}))


async def _nearest_config_dirs(files: Iterable[str], clj_kondo: CljKondo) -> dict[str, str]:
    """For each file, the `.clj-kondo` directory with the configuration to lint it with.

    That is the nearest one above it, or else the one at the root of the repository, whether that
    exists or not. As for clj-kondo, only the nearest counts. But unlike clj-kondo, this passes over a
    `.clj-kondo` directory without a `config.edn`. Such a directory is often there by accident:
    tools leave their caches and lock files in it.
    """
    module_of_file = {file: posixpath.dirname(file) for file in files}
    if not clj_kondo.uses_nearest_config:
        return dict.fromkeys(module_of_file, _CONFIG_DIR)
    directories = {""}
    for directory in set(module_of_file.values()):
        while directory not in directories:
            directories.add(directory)
            directory = posixpath.dirname(directory)
    found = await path_globs_to_paths(
        PathGlobs(
            [f"{glob.escape(directory)}/{_CONFIG_DIR}/config.edn" for directory in sorted(directories - {""})],
            glob_match_error_behavior=GlobMatchErrorBehavior.ignore,
        )
    )
    with_config = {posixpath.dirname(posixpath.dirname(path)) for path in found.files}

    def nearest(directory: str) -> str:
        while directory and directory not in with_config:
            directory = posixpath.dirname(directory)
        return posixpath.join(directory, _CONFIG_DIR)

    return {file: nearest(directory) for file, directory in module_of_file.items()}


def _directories_that_clj_kondo_finds(files: Iterable[str], config_dir: str) -> list[str]:
    """The directories in a `.clj-kondo` that clj-kondo uses without being told: `<org>/<lib>` and `imports/<org>/<lib>`.

    Relative to the `.clj-kondo` directory, and in the order in which clj-kondo uses them.
    """
    directories = {
        posixpath.dirname(file.removeprefix(f"{config_dir}/"))
        for file in files
        if file.startswith(f"{config_dir}/") and posixpath.basename(file) == "config.edn"
    }
    return sorted(directory for directory in directories if directory.removeprefix(f"{_IMPORTS}/").count("/") == 1)


async def _warn_about_hooks_with_one_name(user_configs: Mapping[str, UserConfig]) -> None:
    """The combined configuration can only have one hook file of each name."""
    entries = await concurrently(get_digest_entries(config.digest) for config in user_configs.values())
    hooks: dict[str, dict[str, str]] = defaultdict(dict)  # By name: a file for each content.
    for config, files in zip(user_configs.values(), entries, strict=True):
        for file in files:
            if isinstance(file, FileEntry) and file.path.endswith(HOOK_EXTENSIONS):
                for directory in config.directories:
                    if file.path.startswith(f"{directory}/"):
                        hooks[file.path.removeprefix(f"{directory}/")].setdefault(file.file_digest.fingerprint, file.path)
    for files_with_name in hooks.values():
        if len(files_with_name) > 1:
            logger.warning(
                f"These clj-kondo hooks have the same name, but not the same content: {', '.join(sorted(files_with_name.values()))}. "
                "Each module is linted with its own, but only one of them is used to find out what the modules define. "
                "This can lead to wrong findings about vars that are defined with these hooks. To avoid that, have the "
                "modules share one hook by naming its directory in `:config-paths`, or give the hooks different namespaces."
            )


async def _combined_user_config(user_configs: Mapping[str, UserConfig]) -> Digest:
    """The configurations of all modules, and one that combines them, for the one analysis of all files.

    What a macro defines can depend on the configuration of the file that uses it. One configuration
    works for all files because it goes by the full names of macros, which are the same in every module.
    If two modules configure one macro differently, the analysis uses the configuration of the
    module that comes last in order of its directory.
    """
    trees = await merge_digests(MergeDigests(config.digest for config in user_configs.values()))
    files = await get_digest_contents(trees)
    changed = []
    for file in files:
        directory, name = posixpath.split(file.path)
        if name != "config.edn":
            continue
        config = user_configs.get(directory)
        found = _directories_that_clj_kondo_finds(config.files, directory) if config else []
        content = config_for_analysis(file.content.decode(errors="replace"), found)
        changed.append(FileContent(file.path, content.encode()))
    # The root's configuration directory need not have a `config.edn`.
    without_config = [
        posixpath.join(config_dir, directory)
        for config_dir, config in user_configs.items()
        if f"{config_dir}/config.edn" not in config.files
        for directory in _directories_that_clj_kondo_finds(config.files, config_dir)
    ]
    # Pants leaves out what the root excludes, as it does for the modules, but it may not be able to read
    # the pattern. clj-kondo then uses it for all files, which it does as well if there are no modules.
    of_root = user_configs[_CONFIG_DIR].patterns
    combined = combined_config(
        (posixpath.relpath(directory, _COMBINED_CONFIG_DIR) for directory in (*without_config, *sorted(user_configs))),
        exclude=of_root.exclude if of_root.error else None,
    )
    replaced = await _subset(trees, ["**", *(f"!{glob.escape(file.path)}" for file in changed)])
    return await merge_digests(
        MergeDigests(
            [replaced, await create_digest(CreateDigest([*changed, FileContent(f"{_COMBINED_CONFIG_DIR}/config.edn", combined.encode())]))]
        )
    )


@dataclass(frozen=True)
class ResolveAnalysis:
    """What clj-kondo has to know to lint the files of a resolve."""

    cache: Digest
    # Both as they are in the root's `.clj-kondo` directory.
    macro_configs: Digest
    library_configs: Digest  # Of all libraries that ship one.


async def _library_configs_for(library_configs: Digest, configured: set[tuple[str, str]], config_dir: str) -> Digest:
    """The configuration that libraries ship, for use with the configuration in `config_dir`, which has some of its own.

    What is committed for a library is what its owner wants, so the library's own is dropped.
    """
    imports = f"{_CONFIG_DIR}/{_IMPORTS}"
    used = await _subset(
        library_configs,
        [
            f"{imports}/**",
            *(f"!{imports}/{glob.escape(organisation)}/{glob.escape(library)}/**" for organisation, library in sorted(configured)),
        ],
    )
    return await _moved(used, _CONFIG_DIR, config_dir)


async def _analysis_for_resolve(
    resolve: str,
    first_party: Iterable[Target],
    clj_kondo: CljKondo,
    jvm: JvmSubsystem,
    downloaded_clj_kondo: DownloadedExternalTool,
    user_configs: Mapping[str, UserConfig],
) -> ResolveAnalysis:
    """clj-kondo's cache for one resolve, and the configuration that its libraries and macros have.

    `user_configs` are the configurations of the resolve's files, by directory. That of the root
    is always among them.

    clj-kondo is not asked to work in parallel in either stage. Where two JARs, or two files,
    define one namespace, it keeps what it analysed last, and in parallel which that is
    changes from run to run. Here it is always the same one: the last in the order given.
    """
    # clj-kondo must find a `.clj-kondo` directory where it runs. Without one it copies no
    # configuration, and when told where its cache is it fails outright (a NullPointerException,
    # as of 2026.01.19) without analysing anything.
    scaffold = await create_digest(CreateDigest([Directory(_CACHE_DIR)]))
    tool = await merge_digests(MergeDigests([downloaded_clj_kondo.digest, scaffold]))
    analyse = (downloaded_clj_kondo.exe, "--dependencies", "--cache-dir", _CACHE_DIR)  # Fill the cache; report nothing.

    # Stage 1: the JARs.
    analysis = EMPTY_DIGEST  # The cache, and the configuration found in macros.
    all_library_configs = EMPTY_DIGEST  # The configuration that libraries ship.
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
        # Where a JAR of the repository is missing, or a git library is not the one in the lockfile,
        # Coursier's own errors do not say what to do.
        artifacts = await find_all_jvm_artifact_targets(**implicitly())
        await validate_local_jar_paths(artifact for artifact in artifacts if in_resolve(artifact, jvm, resolve))
        await find_needs_of_git_libraries(GitLibraryNeedsRequest(resolve), **implicitly())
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
            all_library_configs = await _analysis_of(
                f"Copy the clj-kondo configuration out of the {pluralize(len(jar_names), 'JAR')} of the resolve `{resolve}`",
                (downloaded_clj_kondo.exe, "--copy-configs", "--skip-lint", "--lint", *jar_names),
                await merge_digests(MergeDigests([downloaded_clj_kondo.digest, scaffold, only_jars])),
                (f"{_CONFIG_DIR}/{_IMPORTS}",),
            )
        if jar_names and not clj_kondo.library_configs_only:
            # The repository's own configuration is there while the libraries are analysed:
            # its `:lint-as` and hooks say how to read macros, the libraries' included. It is that of
            # the root, as a library belongs to no module.
            root_config = user_configs[_CONFIG_DIR]
            library_configs = await _library_configs_for(all_library_configs, root_config.libraries(_CONFIG_DIR), _CONFIG_DIR)
            with_jars = await merge_digests(MergeDigests([tool, root_config.digest, library_configs, only_jars]))
            description = f"Analyse the {pluralize(len(jar_names), 'JAR')} of the resolve `{resolve}` for clj-kondo"
            analyse_jars = (*analyse, "--lint", *jar_names)
            analysis = await _settled_analysis_of(description, analyse_jars, with_jars, EMPTY_DIGEST)

    # Stage 2: the first-party sources of the resolve. All of them, whichever files were asked
    # to be linted: what a file is told about the namespaces it uses must not depend on what
    # else was on the command line.
    sources = await determine_source_files(SourceFilesRequest(target[ClojureSourceField] for target in first_party))
    files = sources.snapshot.files
    description = f"Analyse the {pluralize(len(files), 'first-party Clojure file')} of the resolve `{resolve}` for clj-kondo"
    config_dir = _CONFIG_DIR if len(user_configs) == 1 else _ANALYSIS_CONFIG_DIR
    configured = {library for directory, config in user_configs.items() for library in config.libraries(directory)}
    library_configs = await _library_configs_for(all_library_configs, configured, config_dir)
    if config_dir == _CONFIG_DIR:
        user_config_tree = user_configs[_CONFIG_DIR].digest
    else:
        await _warn_about_hooks_with_one_name(user_configs)
        user_config_tree = await _combined_user_config(user_configs)
    config_directory = await create_digest(CreateDigest([Directory(config_dir)]))
    with_config = await merge_digests(MergeDigests([tool, config_directory, user_config_tree, library_configs]))
    analyse_sources = (*analyse, *_config_dir_args(config_dir), "--lint")
    analyse_files = (*analyse_sources, *_to_analyse(files))
    # What the libraries' macros say goes where clj-kondo looks for it now.
    cache_files, macro_config_files = _files_in(_CACHED_ANALYSIS), _files_in(_macro_configs(config_dir))
    analysis = await merge_digests(
        MergeDigests(
            [
                await _subset(analysis, cache_files),
                await _moved(await _subset(analysis, _files_in(_macro_configs(_CONFIG_DIR))), _CONFIG_DIR, config_dir),
            ]
        )
    )

    # Macros can carry clj-kondo configuration in their metadata. It has to be known before all files
    # are analysed, so the few files that may contain such macros are analysed first. Editing any
    # other file does not run this step again.
    of_libraries = analysis
    contents = await get_digest_contents(sources.snapshot.digest)
    with_macros = tuple(sorted(file.path for file in contents if may_configure_macros(file.content)))
    if with_macros:
        # The user's, what the libraries ship, and what the macros of the libraries say.
        config = await get_digest_contents(
            await merge_digests(MergeDigests([user_config_tree, library_configs, await _subset(analysis, macro_config_files)]))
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
                (*analyse_sources, *_to_analyse(with_macros)),
                await merge_digests(MergeDigests([with_config, only_with_macros, analysis])),
                _macro_configs(config_dir),
                _extra_config_dir(config_dir),
            )
            # Keep the configuration, which includes that of the libraries' macros, but not the
            # analysis of these files: that was done without the configuration.
            libraries_analysis = await _subset(analysis, cache_files)
            analysis = await merge_digests(MergeDigests([libraries_analysis, macro_configs]))

    with_sources = await merge_digests(MergeDigests([with_config, sources.snapshot.digest]))
    analysis = await _settled_analysis_of(description, analyse_files, with_sources, analysis, config_dir, or_else=of_libraries)

    return ResolveAnalysis(
        cache=await merge_digests(MergeDigests([scaffold, await _subset(analysis, cache_files)])),
        macro_configs=await _moved(await _subset(analysis, macro_config_files), config_dir, _CONFIG_DIR),
        library_configs=all_library_configs,
    )


async def _analysis_to_lint_with(analysis: ResolveAnalysis, config_dir: str, user_config: UserConfig) -> Digest:
    """What a resolve's analysis has for the files that the configuration in `config_dir` is for."""
    macro_configs = await _moved(analysis.macro_configs, _CONFIG_DIR, config_dir)
    library_configs = await _library_configs_for(analysis.library_configs, user_config.libraries(config_dir), config_dir)
    return await merge_digests(MergeDigests([analysis.cache, macro_configs, library_configs]))


@rule
async def partition_clj_kondo_by_resolve(
    request: CljKondoRequest.PartitionRequest,
    jvm: JvmSubsystem,
    clj_kondo: CljKondo,
    platform: Platform,
) -> Partitions:
    """Partition clj-kondo lint targets by JVM resolve and configuration, and build each resolve's cache.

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

    resolves = sorted(resolves_to_field_sets)
    config_dirs = await _nearest_config_dirs(
        (target[ClojureSourceField].file_path for resolve in resolves for target in first_party_by_resolve[resolve]), clj_kondo
    )
    config_dirs_by_resolve = {
        resolve: sorted({_CONFIG_DIR, *(config_dirs[target[ClojureSourceField].file_path] for target in first_party_by_resolve[resolve])})
        for resolve in resolves
    }
    all_config_dirs = sorted({config_dir for used in config_dirs_by_resolve.values() for config_dir in used})
    downloaded_clj_kondo, found_configs = await concurrently(
        download_external_tool(clj_kondo.get_request(platform)),
        concurrently(find_user_config(UserConfigRequest(config_dir), **implicitly()) for config_dir in all_config_dirs),
    )
    user_configs = dict(zip(all_config_dirs, found_configs, strict=True))

    def patterns_and_path(file: str) -> tuple[FilePatterns, str]:
        config_dir = config_dirs[file]
        return user_configs[config_dir].patterns, posixpath.relpath(file, _module_of(config_dir) or ".")

    def is_analysed(file: str) -> bool:
        patterns, path = patterns_and_path(file)
        return bool(patterns.error) or not patterns.excludes(path)

    def is_linted(file: str) -> bool:
        patterns, path = patterns_and_path(file)
        # At the root, clj-kondo applies the patterns when it lints.
        clj_kondo_decides = config_dirs[file] == _CONFIG_DIR or patterns.error
        return bool(clj_kondo_decides) or not (patterns.excludes(path) or patterns.hides_findings_of(path))

    field_sets_to_lint = {
        resolve: [field_set for field_set in resolves_to_field_sets[resolve] if is_linted(field_set.sources.file_path)]
        for resolve in resolves
    }
    resolves = [resolve for resolve in resolves if field_sets_to_lint[resolve]]
    # With the configuration of the root alone, clj-kondo applies its patterns in the analysis, too.
    to_analyse = {
        resolve: [
            target
            for target in first_party_by_resolve[resolve]
            if len(config_dirs_by_resolve[resolve]) == 1 or is_analysed(target[ClojureSourceField].file_path)
        ]
        for resolve in resolves
    }
    analyses = await concurrently(
        _analysis_for_resolve(
            resolve,
            to_analyse[resolve],
            clj_kondo,
            jvm,
            downloaded_clj_kondo,
            {config_dir: user_configs[config_dir] for config_dir in config_dirs_by_resolve[resolve]},
        )
        for resolve in resolves
    )

    partitions = []
    for resolve, analysis in zip(resolves, analyses, strict=True):
        by_config_dir: dict[str, list[CljKondoFieldSet]] = defaultdict(list)
        for field_set in field_sets_to_lint[resolve]:
            by_config_dir[config_dirs[field_set.sources.file_path]].append(field_set)
        for config_dir, field_sets in sorted(by_config_dir.items()):
            digest = await _analysis_to_lint_with(analysis, config_dir, user_configs[config_dir])
            partitions.append(Partition(tuple(field_sets), CljKondoPartitionMetadata(resolve, digest, config_dir)))
    return Partitions(partitions)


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
    metadata = request.partition_metadata
    config_dir = metadata.config_dir if metadata else _CONFIG_DIR
    user_config = await find_user_config(UserConfigRequest(config_dir), **implicitly())
    own_config_directory = await create_digest(CreateDigest([Directory(_CONFIG_DIR)]))

    source_files = await determine_source_files(
        SourceFilesRequest(element.sources for element in request.elements),
    )

    # The cache and the libraries' configuration, from the partition. A file is told about the
    # namespaces it uses by this cache and by nothing else, so the cache is named to clj-kondo
    # only where there is one: without a `.clj-kondo` directory it cannot be given a cache.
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
    # A module's patterns are for paths from the module. Pants has applied them, if it can read them.
    patterns_are_applied = config_dir != _CONFIG_DIR and bool(user_config.patterns) and not user_config.patterns.error
    argv = [
        downloaded_clj_kondo.exe,
        *cache_args,
        *_config_dir_args(config_dir),
        *(("--config", WITHOUT_FILE_PATTERNS) if patterns_are_applied else ()),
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
        *git_dependencies.rules(),
        *CljKondoRequest.rules(),
    ]
