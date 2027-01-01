"""Linter for Clojure code using clj-kondo.

Before any file is linted, all code of its resolve is analysed: `clj_kondo_analysis` says why and how.
"""

from __future__ import annotations

import posixpath
from collections import defaultdict
from dataclasses import dataclass

from pants.core.goals.lint import LintResult, LintTargetsRequest
from pants.core.util_rules.external_tool import (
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
    CreateDigest,
    Digest,
    Directory,
    MergeDigests,
)
from pants.engine.internals.graph import find_all_targets
from pants.engine.intrinsics import (
    create_digest,
    execute_process,
    merge_digests,
)
from pants.engine.platform import Platform
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import Target
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmResolveField
from pants.util.logging import LogLevel
from pants.util.strutil import pluralize

from pants_backend_clojure import clj_kondo_analysis
from pants_backend_clojure.clj_kondo_analysis import CACHE_DIR, analyse_resolve, analysis_to_lint_with, clj_kondo_process, config_dir_args
from pants_backend_clojure.clj_kondo_config import (
    WITHOUT_FILE_PATTERNS,
    FilePatterns,
)
from pants_backend_clojure.clj_kondo_user_config import CONFIG_DIR, UserConfigRequest, find_user_config, module_of, nearest_config_dirs
from pants_backend_clojure.subsystems.clj_kondo import CljKondo
from pants_backend_clojure.target_types import CljKondoFieldSet, ClojureSourceField, path_of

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
    config_dir: str = CONFIG_DIR

    @property
    def description(self) -> str:
        config = "" if self.config_dir == CONFIG_DIR else f", configuration: {self.config_dir}"
        return f"clj-kondo (resolve: {self.resolve}{config})"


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
    config_dirs = await nearest_config_dirs(
        (path_of(target[ClojureSourceField]) for resolve in resolves for target in first_party_by_resolve[resolve]), clj_kondo
    )
    config_dirs_by_resolve = {
        resolve: sorted({CONFIG_DIR, *(config_dirs[path_of(target[ClojureSourceField])] for target in first_party_by_resolve[resolve])})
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
        return user_configs[config_dir].patterns, posixpath.relpath(file, module_of(config_dir) or ".")

    def is_analysed(file: str) -> bool:
        patterns, path = patterns_and_path(file)
        return bool(patterns.error) or not patterns.excludes(path)

    def is_linted(file: str) -> bool:
        patterns, path = patterns_and_path(file)
        # At the root, clj-kondo applies the patterns when it lints.
        clj_kondo_decides = config_dirs[file] == CONFIG_DIR or patterns.error
        return bool(clj_kondo_decides) or not (patterns.excludes(path) or patterns.hides_findings_of(path))

    field_sets_to_lint = {
        resolve: [field_set for field_set in resolves_to_field_sets[resolve] if is_linted(path_of(field_set.sources))]
        for resolve in resolves
    }
    resolves = [resolve for resolve in resolves if field_sets_to_lint[resolve]]
    # With the configuration of the root alone, clj-kondo applies its patterns in the analysis, too.
    to_analyse = {
        resolve: [
            target
            for target in first_party_by_resolve[resolve]
            if len(config_dirs_by_resolve[resolve]) == 1 or is_analysed(path_of(target[ClojureSourceField]))
        ]
        for resolve in resolves
    }
    analyses = await concurrently(
        analyse_resolve(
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
            by_config_dir[config_dirs[path_of(field_set.sources)]].append(field_set)
        for config_dir, field_sets in sorted(by_config_dir.items()):
            digest = await analysis_to_lint_with(analysis, config_dir, user_configs[config_dir])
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
    config_dir = metadata.config_dir if metadata else CONFIG_DIR
    user_config = await find_user_config(UserConfigRequest(config_dir), **implicitly())
    own_config_directory = await create_digest(CreateDigest([Directory(CONFIG_DIR)]))

    source_files = await determine_source_files(
        SourceFilesRequest(element.sources for element in request.elements),
    )

    # The cache and the libraries' configuration, from the partition. A file is told about the
    # namespaces it uses by this cache and by nothing else, so the cache is named to clj-kondo
    # only where there is one: without a `.clj-kondo` directory it cannot be given a cache.
    analysis_digest = metadata.analysis_digest if metadata else EMPTY_DIGEST
    cache_args = ("--cache-dir", CACHE_DIR) if metadata else ()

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
    patterns_are_applied = config_dir != CONFIG_DIR and bool(user_config.patterns) and not user_config.patterns.error
    argv = [
        downloaded_clj_kondo.exe,
        *cache_args,
        *config_dir_args(config_dir),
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
        *clj_kondo_analysis.rules(),
        *CljKondoRequest.rules(),
    ]
