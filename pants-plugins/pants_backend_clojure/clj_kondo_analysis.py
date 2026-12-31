"""What clj-kondo has to know about a resolve before it lints a file.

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
the run that analyses the macro and applies from its next run on. So a stage that comes upon
more such configuration than it was given is run again, and what it leaves is what clj-kondo
would settle on. `[clj-kondo].single_analysis_pass` is a faster way for the second stage.

A module of the repository can have a `.clj-kondo/config.edn` of its own. Each file is linted with the
nearest one above it. The first-party sources are still analysed in one run, with all of these
configurations combined. Apart, clj-kondo would know less: it works out what type a function
returns from the functions that it calls, and can only do that for namespaces of the same run.
"""

from __future__ import annotations

import glob
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from pants.core.util_rules.external_tool import (
    DownloadedExternalTool,
)
from pants.core.util_rules.source_files import SourceFilesRequest, determine_source_files
from pants.engine.fs import (
    EMPTY_DIGEST,
    AddPrefix,
    CreateDigest,
    Digest,
    Directory,
    MergeDigests,
    RemovePrefix,
    Snapshot,
)
from pants.engine.intrinsics import (
    add_prefix,
    create_digest,
    execute_process,
    get_digest_contents,
    merge_digests,
    remove_prefix,
)
from pants.engine.process import FallibleProcessResult, Process
from pants.engine.rules import collect_rules, implicitly
from pants.engine.target import Target
from pants.jvm.dependency_inference.artifact_mapper import find_all_jvm_artifact_targets
from pants.jvm.resolve.coursier_fetch import coursier_fetch_lockfile
from pants.jvm.subsystems import JvmSubsystem
from pants.util.logging import LogLevel
from pants.util.strutil import pluralize

from pants_backend_clojure import clj_kondo_user_config, git_dependencies, resolves
from pants_backend_clojure.clj_kondo_user_config import (
    COMBINED_CONFIG_DIR,
    CONFIG_DIR,
    IMPORTS,
    UserConfig,
    combined_user_config,
    files_in,
    macro_configs_in,
    subset,
    warn_about_hooks_with_one_name,
)
from pants_backend_clojure.git_dependencies import GitLibraryNeedsRequest, find_needs_of_git_libraries
from pants_backend_clojure.jvm_artifact_validation import validate_local_jar_paths
from pants_backend_clojure.resolves import ResolveLockfileRequest, in_resolve, load_lockfile_of_resolve
from pants_backend_clojure.subsystems.clj_kondo import CLJ_KONDO_ENV, CljKondo
from pants_backend_clojure.target_types import ClojureSourceField

logger = logging.getLogger(__name__)

# Where clj-kondo keeps its cache. It writes more into this directory than is taken from it here:
# markers for the JARs it has seen, whose names differ from run to run, and a lock file.
CACHE_DIR = f"{CONFIG_DIR}/.cache"
_CACHED_ANALYSIS = tuple(f"{CACHE_DIR}/v1/{language}" for language in ("clj", "cljc", "cljs"))

# What libraries and macros say, in an analysis with the configurations of several modules.
_ANALYSIS_CONFIG_DIR = ".pants-clj-kondo/found"

# `#_:clj-kondo/ignore` and `#_{:clj-kondo/ignore [...]}` apply to the next form, and configuration
# in an `ns` form applies to that namespace. Neither configures a macro, and most files that
# mention clj-kondo do so for one of these.
_IGNORE_HINT = re.compile(rb"#_\s*(?::clj-kondo/ignore|\{\s*:clj-kondo/ignore[^{}]*\})")
_NS_FORM = re.compile(rb"^\(ns\s.*?(?=^[^\s;)]|\Z)", re.MULTILINE | re.DOTALL)

# How often one analysis is run at most, while it keeps finding new configuration in macros.
_MAX_ANALYSES = 5

# Above this many characters of file names, clj-kondo is given directories to analyse and not
# the files one by one: a command line has only so much room.
_MAX_FILE_ARGUMENTS = 200_000

# clj-kondo's exit codes for "no findings", "warnings" and "errors". Any other is clj-kondo
# itself failing.
_LINTED = (0, 2, 3)


def may_configure_macros(source: bytes) -> bool:
    """Whether a source file may have a macro, or a function, with configuration in its metadata.

    A wrong "no" only costs time: the analysis of all files then finds configuration that the first step did not.
    """
    return b"clj-kondo" in source and b"clj-kondo" in _NS_FORM.sub(b"", _IGNORE_HINT.sub(b"", source), count=1)


def _extra_config_dir(config_dir: str) -> str | None:
    return COMBINED_CONFIG_DIR if config_dir == _ANALYSIS_CONFIG_DIR else None


def config_dir_args(config_dir: str) -> tuple[str, ...]:
    """clj-kondo finds the one in the directory that it runs in by itself."""
    return () if config_dir == CONFIG_DIR else ("--config-dir", config_dir)


def clj_kondo_process(
    argv: Iterable[str],
    input_digest: Digest,
    description: str,
    output_directories: tuple[str, ...] = (),
    extra_config_dir: str | None = None,
) -> Process:
    """A clj-kondo process as `pants lint` runs it: every one is made here."""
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


async def _settled_analysis_of(
    description: str,
    argv: tuple[str, ...],
    input_digest: Digest,
    analysis: Digest,
    config_dir: str = CONFIG_DIR,
) -> Digest:
    """Analyse the same files until what clj-kondo knows about macros no longer changes.

    `analysis` is what is known before. clj-kondo applies what a macro says about itself only from
    the next run on. Usually a second run is enough. It takes more if a macro defines another
    macro that has such configuration: clj-kondo only sees the second one once it understands the first.
    """
    macro_configs = macro_configs_in(config_dir)
    known = await subset(analysis, files_in(macro_configs))
    for run in range(_MAX_ANALYSES):
        analysis = await _analysis_of(
            f"{description}, with the configuration of their macros" if run else description,
            argv,
            await merge_digests(MergeDigests([input_digest, analysis])),
            (*_CACHED_ANALYSIS, *macro_configs),
            _extra_config_dir(config_dir),
        )
        found = await subset(analysis, files_in(macro_configs))
        if found == known:
            break
        known = found
    return analysis


async def _moved(digest: Digest, source: str, destination: str) -> Digest:
    """The files of a digest that are all in the directory `source`, in the directory `destination`."""
    if source == destination or digest == EMPTY_DIGEST:
        return digest
    return await add_prefix(AddPrefix(await remove_prefix(RemovePrefix(digest, source)), destination))


def _to_analyse(files: tuple[str, ...]) -> tuple[str, ...]:
    """What to name to clj-kondo to have it analyse these files, which are all the Clojure files of its sandbox."""
    if sum(len(file) + 1 for file in files) <= _MAX_FILE_ARGUMENTS:
        return files  # In order of name.
    # The directories they are in, then. The sandbox holds no Clojure but these files and hooks. Those in a
    # `.clj-kondo` directory are left out. Those in other directories that `:config-paths` names do no
    # harm in the cache, unless a hook has the same namespace as code.
    return tuple(sorted({file.split("/")[0] for file in files} - {CONFIG_DIR}))


async def _analysis_in_one_pass(
    resolve: str,
    description: str,
    analyse_sources: tuple[str, ...],
    sources: Snapshot,
    with_config: Digest,
    analysis: Digest,
    config_dir: str,
) -> Digest | None:
    """Analyse the files that may have macros with configuration first, and then all files once.

    `analysis` is what is known before. An edit of a file without such macros only repeats the second step.

    Returns nothing if this is not the way: if no file has such macros, or if the second step finds
    other configuration than the first. That is so where such a macro defines another one, and where two
    files have the same namespace, as clj-kondo only keeps the configuration of the last one.
    """
    contents = await get_digest_contents(sources.digest)
    with_macros = tuple(sorted(file.path for file in contents if may_configure_macros(file.content)))
    if not with_macros:
        return None
    macro_configs = macro_configs_in(config_dir)
    only_with_macros = await subset(sources.digest, [glob.escape(file) for file in with_macros])
    before = await _analysis_of(
        f"Look for clj-kondo configuration in the macros of {pluralize(len(with_macros), 'file')} of the resolve `{resolve}`",
        (*analyse_sources, *_to_analyse(with_macros)),
        await merge_digests(MergeDigests([with_config, only_with_macros, analysis])),
        macro_configs,
        _extra_config_dir(config_dir),
    )
    # Not the analysis of these files: that was done without the configuration.
    of_libraries = await subset(analysis, files_in(_CACHED_ANALYSIS))
    after = await _analysis_of(
        description,
        (*analyse_sources, *_to_analyse(sources.files)),
        await merge_digests(MergeDigests([with_config, sources.digest, of_libraries, before])),
        (*_CACHED_ANALYSIS, *macro_configs),
        _extra_config_dir(config_dir),
    )
    if await subset(after, files_in(macro_configs)) == await subset(before, files_in(macro_configs)):
        return after
    logger.warning(
        f"`[clj-kondo].single_analysis_pass` does not work for the resolve `{resolve}`: a macro with clj-kondo configuration in its "
        "metadata defines another such macro, a file with such a macro has the same namespace as another file, or Pants did not "
        "recognise such a macro in the source. Pants now analyses all files again, as it does without the option. So the option "
        "costs time for this resolve. Turn it off, unless it saves more in another resolve."
    )
    return None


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
    imports = f"{CONFIG_DIR}/{IMPORTS}"
    used = await subset(
        library_configs,
        [
            f"{imports}/**",
            *(f"!{imports}/{glob.escape(organisation)}/{glob.escape(library)}/**" for organisation, library in sorted(configured)),
        ],
    )
    return await _moved(used, CONFIG_DIR, config_dir)


async def analyse_resolve(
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
    scaffold = await create_digest(CreateDigest([Directory(CACHE_DIR)]))
    tool = await merge_digests(MergeDigests([downloaded_clj_kondo.digest, scaffold]))
    analyse = (downloaded_clj_kondo.exe, "--dependencies", "--cache-dir", CACHE_DIR)  # Fill the cache; report nothing.

    # Stage 1: the JARs.
    analysis = EMPTY_DIGEST  # The cache, and the configuration found in macros.
    all_library_configs = EMPTY_DIGEST  # The configuration that libraries ship.
    if clj_kondo.use_classpath:
        lockfile = (await load_lockfile_of_resolve(ResolveLockfileRequest(resolve), **implicitly())).lockfile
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
                (f"{CONFIG_DIR}/{IMPORTS}",),
            )
        if jar_names and not clj_kondo.library_configs_only:
            # The repository's own configuration is there while the libraries are analysed:
            # its `:lint-as` and hooks say how to read macros, the libraries' included. It is that of
            # the root, as a library belongs to no module.
            root_config = user_configs[CONFIG_DIR]
            library_configs = await _library_configs_for(all_library_configs, root_config.libraries(CONFIG_DIR), CONFIG_DIR)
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
    config_dir = CONFIG_DIR if len(user_configs) == 1 else _ANALYSIS_CONFIG_DIR
    configured = {library for directory, config in user_configs.items() for library in config.libraries(directory)}
    library_configs = await _library_configs_for(all_library_configs, configured, config_dir)
    if config_dir == CONFIG_DIR:
        user_config_tree = user_configs[CONFIG_DIR].digest
    else:
        await warn_about_hooks_with_one_name(user_configs)
        user_config_tree = await combined_user_config(user_configs)
    config_directory = await create_digest(CreateDigest([Directory(config_dir)]))
    with_config = await merge_digests(MergeDigests([tool, config_directory, user_config_tree, library_configs]))
    analyse_sources = (*analyse, *config_dir_args(config_dir), "--lint")
    # What the libraries' macros say goes where clj-kondo looks for it now.
    cache_files, macro_config_files = files_in(_CACHED_ANALYSIS), files_in(macro_configs_in(config_dir))
    analysis = await merge_digests(
        MergeDigests(
            [
                await subset(analysis, cache_files),
                await _moved(await subset(analysis, files_in(macro_configs_in(CONFIG_DIR))), CONFIG_DIR, config_dir),
            ]
        )
    )

    in_one_pass = None
    if clj_kondo.single_analysis_pass:
        in_one_pass = await _analysis_in_one_pass(
            resolve, description, analyse_sources, sources.snapshot, with_config, analysis, config_dir
        )
    if in_one_pass is not None:
        analysis = in_one_pass
    else:
        with_sources = await merge_digests(MergeDigests([with_config, sources.snapshot.digest]))
        analysis = await _settled_analysis_of(description, (*analyse_sources, *_to_analyse(files)), with_sources, analysis, config_dir)

    return ResolveAnalysis(
        cache=await merge_digests(MergeDigests([scaffold, await subset(analysis, cache_files)])),
        macro_configs=await _moved(await subset(analysis, macro_config_files), config_dir, CONFIG_DIR),
        library_configs=all_library_configs,
    )


async def analysis_to_lint_with(analysis: ResolveAnalysis, config_dir: str, user_config: UserConfig) -> Digest:
    """What a resolve's analysis has for the files that the configuration in `config_dir` is for."""
    macro_configs = await _moved(analysis.macro_configs, CONFIG_DIR, config_dir)
    library_configs = await _library_configs_for(analysis.library_configs, user_config.libraries(config_dir), config_dir)
    return await merge_digests(MergeDigests([analysis.cache, macro_configs, library_configs]))


def rules():
    return [*collect_rules(), *git_dependencies.rules(), *resolves.rules(), *clj_kondo_user_config.rules()]
