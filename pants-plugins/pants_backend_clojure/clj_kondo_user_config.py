"""The clj-kondo configuration that the repository has: at its root, and in modules.

Each file is linted with the nearest `.clj-kondo/config.edn` above it. For the one analysis of all files,
the configurations of the modules are combined. `clj_kondo_config` reads and writes the files.

This also says where things are in a `.clj-kondo` directory, for `clj_kondo_analysis` and the goal.
"""

from __future__ import annotations

import glob
import logging
import posixpath
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from pants.base.glob_match_error_behavior import GlobMatchErrorBehavior
from pants.engine.fs import (
    EMPTY_DIGEST,
    CreateDigest,
    Digest,
    DigestSubset,
    FileContent,
    FileEntry,
    MergeDigests,
    PathGlobs,
)
from pants.engine.intrinsics import (
    create_digest,
    digest_subset_to_digest,
    digest_to_snapshot,
    get_digest_contents,
    get_digest_entries,
    merge_digests,
    path_globs_to_digest,
    path_globs_to_paths,
)
from pants.engine.rules import collect_rules, concurrently, rule

from pants_backend_clojure.clj_kondo_config import (
    CljKondoConfig,
    FilePatterns,
    combined_config,
    parse_config,
    without_replace,
)
from pants_backend_clojure.subsystems.clj_kondo import CljKondo

logger = logging.getLogger(__name__)

# Where clj-kondo looks for its configuration, relative to the directory it runs in.
CONFIG_DIR = ".clj-kondo"

# Has a configuration that combines those of several modules, for the analysis. clj-kondo gives it
# precedence over what libraries and macros say, as it does to a user's `config.edn`.
COMBINED_CONFIG_DIR = ".pants-clj-kondo/combined"

# In a configuration directory, whichever it is:
#
# Configuration that libraries ship in their JARs, copied out by `--copy-configs`.
IMPORTS = "imports"

# Configuration that macros carry in their own metadata (`:clj-kondo/lint-as` and the like),
# which clj-kondo writes here when it analyses the macro, and applies from the next run on.
_INLINE_CONFIGS = "inline-configs"

# Copies of macros that are marked with `:clj-kondo/macroexpand-hook`, so that clj-kondo can expand
# them. It has done this since version 2026.05.25. For each copy, `_INLINE_CONFIGS` has a hook that
# refers to it, and without the copy every use of the macro is an error. So the two belong together.
_GENERATED_MACROS = "clj_kondo/gen_macros"

# Everything that clj-kondo learns from macros.
_MACRO_CONFIGS = (_INLINE_CONFIGS, _GENERATED_MACROS)
_HOOK_EXTENSIONS = (".clj_kondo", ".clj", ".cljc")


def libraries_configured_in(config_tree_files: Iterable[str], config_dir: str = CONFIG_DIR) -> set[tuple[str, str]]:
    """The libraries, as (organisation, name), that a `.clj-kondo` tree has configuration for.

    clj-kondo copies a library's configuration to `.clj-kondo/imports/<org>/<lib>/`, and before
    that copied it to `.clj-kondo/<org>/<lib>/`. It reads both, and people commit either.
    """
    libraries = set()
    for path in config_tree_files:
        if not path.startswith(f"{config_dir}/"):
            continue
        parts = path.removeprefix(f"{config_dir}/").split("/")
        if len(parts) >= 4 and parts[0] == IMPORTS:
            libraries.add((parts[1], parts[2]))
        elif len(parts) >= 3 and parts[0] not in (IMPORTS, ".cache"):
            libraries.add((parts[0], parts[1]))
    return libraries


def macro_configs_in(config_dir: str) -> tuple[str, ...]:
    return tuple(f"{config_dir}/{directory}" for directory in _MACRO_CONFIGS)


def files_in(directories: Iterable[str]) -> tuple[str, ...]:
    return tuple(f"{glob.escape(directory)}/**" for directory in directories)


def module_of(config_dir: str) -> str:
    """The directory that a `.clj-kondo` directory is in, which is empty for the root of the repository."""
    return posixpath.dirname(config_dir)


# These helpers must stay above the rule that awaits them: Pants reads a rule's awaited calls when the
# rule is declared, and takes a helper defined further down for a rule of its own.
async def subset(digest: Digest, globs: Iterable[str]) -> Digest:
    return await digest_subset_to_digest(DigestSubset(digest, PathGlobs(globs)))


async def _has_files(digest: Digest) -> bool:
    return bool((await digest_to_snapshot(digest)).files)


@dataclass(frozen=True)
class UserConfigRequest:
    """Asks for the clj-kondo configuration that the repository has in one `.clj-kondo` directory."""

    config_dir: str = CONFIG_DIR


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
    auto_load: bool = True  # See `CljKondoConfig`.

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


# A rule, and not a helper, so that it is done once however many batches there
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
        left_by_clj_kondo = files_in((f"{directory}/.cache", *macro_configs_in(directory)))
        return PathGlobs(
            [*files_in([directory]), *(f"!{files}" for files in left_by_clj_kondo)],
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
        configs = await get_digest_contents(await subset(digest, [f"{glob.escape(directory)}/config.edn" for directory in to_read]))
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
    if config_dir != CONFIG_DIR and patterns.error:
        logger.warning(
            f"Pants cannot use a file pattern in {config_dir}/config.edn, or in a configuration that it names: {patterns.error}. "
            "So clj-kondo is given all of its `:exclude-files` and `:output` patterns, and matches them with paths from the root "
            f"of the repository, not from {module_of(config_dir)}."
        )
    auto_load = config_dir not in parsed or parsed[config_dir].auto_load
    return UserConfig(digest, files, tuple(found_directories), patterns, auto_load)


async def nearest_config_dirs(files: Iterable[str], clj_kondo: CljKondo) -> dict[str, str]:
    """For each file, the `.clj-kondo` directory with the configuration to lint it with.

    That is the nearest one above it, or else the one at the root of the repository, whether that
    exists or not. As for clj-kondo, only the nearest counts. But unlike clj-kondo, this passes over a
    `.clj-kondo` directory without a `config.edn`. Such a directory is often there by accident:
    tools leave their caches and lock files in it.
    """
    module_of_file = {file: posixpath.dirname(file) for file in files}
    if not clj_kondo.uses_nearest_config:
        return dict.fromkeys(module_of_file, CONFIG_DIR)
    directories = {""}
    for directory in set(module_of_file.values()):
        while directory not in directories:
            directories.add(directory)
            directory = posixpath.dirname(directory)
    found = await path_globs_to_paths(
        PathGlobs(
            [f"{glob.escape(directory)}/{CONFIG_DIR}/config.edn" for directory in sorted(directories - {""})],
            glob_match_error_behavior=GlobMatchErrorBehavior.ignore,
        )
    )
    with_config = {posixpath.dirname(posixpath.dirname(path)) for path in found.files}

    def nearest(directory: str) -> str:
        while directory and directory not in with_config:
            directory = posixpath.dirname(directory)
        return posixpath.join(directory, CONFIG_DIR)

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
    return sorted(directory for directory in directories if directory.removeprefix(f"{IMPORTS}/").count("/") == 1)


async def warn_about_hooks_with_one_name(user_configs: Mapping[str, UserConfig]) -> None:
    """The combined configuration can only have one hook file of each name."""
    entries = await concurrently(get_digest_entries(config.digest) for config in user_configs.values())
    hooks: dict[str, dict[str, str]] = defaultdict(dict)  # By name: a file for each content.
    for config, files in zip(user_configs.values(), entries, strict=True):
        for file in files:
            if isinstance(file, FileEntry) and file.path.endswith(_HOOK_EXTENSIONS):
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


async def combined_user_config(user_configs: Mapping[str, UserConfig]) -> Digest:
    """The configurations of all modules, and one that combines them, for the one analysis of all files.

    What a macro defines can depend on the configuration of the file that uses it. One configuration
    works for all files because it goes by the full names of macros, which are the same in every module.
    If two modules configure one macro differently, the analysis uses the configuration of the
    module that comes last in order of its directory. If one module does, in `imports/` and in a directory of
    `:config-paths`, it uses the latter, while clj-kondo by itself uses the former.
    """
    trees = await merge_digests(MergeDigests(config.digest for config in user_configs.values()))
    changed = [
        FileContent(file.path, content)
        for file in await get_digest_contents(trees)
        if file.path.endswith(".edn") and (content := without_replace(file.content)) != file.content
    ]
    directories: list[str] = []
    for config_dir, config in sorted(user_configs.items()):
        if config.auto_load:
            # clj-kondo only finds these by itself in the directory that it is started with.
            found = _directories_that_clj_kondo_finds(config.files, config_dir)
            directories.extend(posixpath.join(config_dir, directory) for directory in found)
        directories.append(config_dir)
    # Pants leaves out what the root excludes, as it does for the modules, but it may not be able to read
    # the pattern. clj-kondo then uses it for all files, which it does as well if there are no modules.
    of_root = user_configs[CONFIG_DIR].patterns
    combined = combined_config(
        (posixpath.relpath(directory, COMBINED_CONFIG_DIR) for directory in directories),
        exclude=of_root.exclude if of_root.error else None,
    )
    replaced = await subset(trees, ["**", *(f"!{glob.escape(file.path)}" for file in changed)])
    return await merge_digests(
        MergeDigests(
            [replaced, await create_digest(CreateDigest([*changed, FileContent(f"{COMBINED_CONFIG_DIR}/config.edn", combined.encode())]))]
        )
    )


def rules():
    return collect_rules()
