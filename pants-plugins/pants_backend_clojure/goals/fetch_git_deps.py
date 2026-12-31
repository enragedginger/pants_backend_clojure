"""The `fetch-git-deps` goal: makes the JARs of `clojure_git_dep` targets."""

from __future__ import annotations

import io
import logging
import os
import posixpath
import zipfile
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePath
from textwrap import dedent
from typing import Any

from pants.base.build_root import BuildRoot
from pants.core.util_rules.env_vars import environment_vars_subset
from pants.core.util_rules.system_binaries import BashBinary, GitBinary
from pants.engine.console import Console
from pants.engine.env_vars import EnvironmentVarsRequest
from pants.engine.fs import (
    CreateDigest,
    DigestSubset,
    Directory,
    FileContent,
    FileEntry,
    MergeDigests,
    PathGlobs,
    RemovePrefix,
    SymlinkEntry,
    Workspace,
)
from pants.engine.goal import Goal, GoalSubsystem
from pants.engine.internals.graph import resolve_targets
from pants.engine.intrinsics import (
    create_digest,
    digest_subset_to_digest,
    execute_process,
    get_digest_contents,
    get_digest_entries,
    merge_digests,
    remove_prefix,
)
from pants.engine.process import Process, ProcessCacheScope
from pants.engine.rules import collect_rules, concurrently, goal_rule, implicitly, rule
from pants.engine.target import DependenciesRequest, Target, Targets
from pants.jvm.target_types import JvmArtifactArtifactField, JvmArtifactGroupField
from pants.option.option_types import BoolOption
from pants.util.logging import LogLevel
from pants.util.strutil import pluralize, softwrap

from pants_backend_clojure.clj_kondo_config import _Map, _NotEdn, _read_form, _Symbol
from pants_backend_clojure.git_dependencies import (
    GitDepsRootField,
    GitJarField,
    GitLibraryDependenciesField,
    GitLibraryError,
    GitPathsField,
    GitShaField,
    GitUrlField,
)

logger = logging.getLogger(__name__)


class FetchGitDepsSubsystem(GoalSubsystem):
    name = "fetch-git-deps"
    help = softwrap(
        """
        Make the JARs of libraries that are used at a git commit (`clojure_git_dep` targets).

        Run it after you add such a target or change its commit, and then run `generate-lockfiles`. The JARs are written
        to the directory `git` beside the BUILD file. Everybody who makes the JAR of a commit gets the same bytes, so
        you can commit the JARs, or leave them out and have everybody run this goal.
        """
    )

    force = BoolOption(default=False, help="Make the JARs that are already there again.")


class FetchGitDeps(Goal):
    subsystem_cls = FetchGitDepsSubsystem
    environment_behavior = Goal.EnvironmentBehavior.LOCAL_ONLY


# ---------------------------------------------------------------------------------------------
# The library's deps.edn
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LibraryDepsEdn:
    paths: tuple[str, ...] | None = None  # None if it does not say.
    # What it needs, and how it says which version: `("metosin", "malli")`, `:mvn/version "0.13.0"`.
    deps: tuple[tuple[tuple[str, str], str], ...] = ()
    needs_preparation: bool = False
    problem: str | None = None


def _items(form: Any) -> dict[str, Any]:
    """The entries of a map whose keys are keywords or symbols."""
    if not isinstance(form, _Map):
        return {}
    return {str(key): value for key, value in zip(form[::2], form[1::2], strict=False) if isinstance(key, _Symbol)}


def _coordinate_text(form: Any) -> str:
    return " ".join(f'{key} "{value}"' for key, value in _items(form).items() if isinstance(value, str) and not isinstance(value, _Symbol))


def read_library_deps_edn(text: str) -> LibraryDepsEdn:
    try:
        config, _ = _read_form(text, 0)
    except (_NotEdn, RecursionError) as error:
        return LibraryDepsEdn(problem=f"it cannot be read ({error})")
    keys = _items(config)
    aliases = _items(keys.get(":aliases"))
    paths: list[str] | None = None
    problem = None
    if ":paths" in keys:
        paths = []
        for path in keys[":paths"]:
            # A keyword stands for the paths of an alias.
            named = aliases.get(path) if isinstance(path, _Symbol) else [path]
            if isinstance(named, list) and all(isinstance(name, str) and not isinstance(name, _Symbol) for name in named):
                paths.extend(named)
            else:
                problem = f"its `:paths` have `{path}`, which Pants cannot make out"
    deps = []
    for library, coordinate in _items(keys.get(":deps")).items():
        group, _, artifact = library.partition("/")
        artifact = (artifact or group).partition("$")[0]
        if (group, artifact) != ("org.clojure", "clojure"):
            deps.append(((group, artifact), _coordinate_text(coordinate)))
    return LibraryDepsEdn(
        paths=None if paths is None else tuple(posixpath.normpath(path) for path in paths),
        deps=tuple(deps),
        needs_preparation=":deps/prep-lib" in keys,
        problem=problem,
    )


# ---------------------------------------------------------------------------------------------
# The JAR
# ---------------------------------------------------------------------------------------------


def make_jar(files: Mapping[str, bytes]) -> bytes:
    """A JAR that only depends on `files`: no times, and no compression, which differs between versions of zlib.

    It has entries for the directories too. Without them, `(io/resource "some/directory")` finds nothing.
    """
    directories = {f"{parent}/": b"" for name in files for parent in PurePath(name).parents if parent != PurePath(".")}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as jar:
        for name, content in sorted({**files, **directories}.items()):
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3  # Unix, wherever this runs.
            entry.external_attr = (0o40755 << 16) | 0x10 if name.endswith("/") else 0o644 << 16
            jar.writestr(entry, content)
    return buffer.getvalue()


class Checkout:
    """The files of a repository. Symbolic links are followed, as far as they stay in the repository.

    `committed` are the paths in the commit. The disk can lack some of them: that of a Mac has one file for `a.clj` and `A.clj`.
    """

    # Links to directories with links to directories can stand for any number of files.
    MOST_FILES = 100_000

    def __init__(self, entries: Iterable[FileEntry | SymlinkEntry | Directory], committed: Iterable[str] = ()) -> None:
        self._files: dict[str, FileEntry] = {}
        self._links: dict[str, str] = {}
        self._children: defaultdict[str, set[str]] = defaultdict(set)
        paths = []
        for entry in entries:
            if isinstance(entry, FileEntry):
                self._files[entry.path] = entry
            elif isinstance(entry, SymlinkEntry):
                self._links[entry.path] = entry.target
            paths.append(entry.path)
        self._lost = set(committed) - self._files.keys() - self._links.keys()
        for path in (*paths, *self._lost):
            while path and path not in self._children[posixpath.dirname(path)]:
                self._children[posixpath.dirname(path)].add(path)
                path = posixpath.dirname(path)

    def _real_path(self, path: str) -> str | None:
        """None if a link on the way leads out of the repository, or in a circle."""
        path = posixpath.normpath(path)
        for _ in range(40):
            parts = path.split("/")
            prefixes = ("/".join(parts[: end + 1]) for end in range(len(parts)))
            link = next((prefix for prefix in prefixes if prefix in self._links), None)
            if link is None:
                return None if path.startswith(("/", "../")) or path == ".." else path
            path = posixpath.normpath(posixpath.join(posixpath.dirname(link), self._links[link], path[len(link) + 1 :]))
        return None

    def _check_not_lost(self, path: str | None) -> None:
        if path in self._lost:
            raise GitLibraryError(
                f"The file `{path}` of the commit is not in the checkout. Perhaps this disk cannot have it "
                "together with another file, whose name only differs in upper and lower case."
            )

    def file(self, path: str) -> FileEntry | None:
        real = self._real_path(path)
        self._check_not_lost(real)
        return self._files.get(real or "")

    def files_in(self, directory: str) -> tuple[dict[str, FileEntry], list[str]]:
        """The files by their path in the directory, and the links in it that lead nowhere."""
        found: dict[str, FileEntry] = {}
        dead: list[str] = []
        steps = 0

        def walk(path: str, name: str, above: tuple[str, ...]) -> None:
            nonlocal steps
            steps += 1
            if steps > self.MOST_FILES:
                raise GitLibraryError(f"`{directory}` has more than {self.MOST_FILES} files and directories, counting those behind links.")
            real = self._real_path(path)
            self._check_not_lost(real)
            if real in self._files:
                found[name] = self._files[real]
            elif real is not None and (children := self._children.get("" if real == "." else real)):
                if real not in above:
                    for child in children:
                        base = posixpath.basename(child)
                        walk(posixpath.join(real, base), posixpath.join(name, base), (*above, real))
            elif posixpath.normpath(path) in self._links:
                dead.append(posixpath.normpath(path))

        walk(posixpath.normpath(directory), "", ())
        found.pop("", None)
        return found, dead


@dataclass(frozen=True)
class GitJarRequest:
    description: str
    url: str
    sha: str
    deps_root: str | None
    paths: tuple[str, ...] | None


@dataclass(frozen=True)
class GitJar:
    content: bytes
    files: int
    deps_edn: LibraryDepsEdn | None
    warnings: tuple[str, ...]


# The commit alone, and if the server does not allow that, all branches and tags. The check at the end
# is for an id that is not that of a commit, but of a tag.
_FETCH = dedent(
    """\
    set -eu
    git="$1" url="$2" sha="$3"
    export GIT_DIR="$PWD/repository" GIT_WORK_TREE="$PWD/checkout"
    if [ "${#sha}" = 64 ]; then export GIT_DEFAULT_HASH=sha256; else export GIT_DEFAULT_HASH=sha1; fi
    mkdir checkout
    "$git" init -q
    # Nobody is there to answer a question of ssh. A command that the user has set is left as it is.
    if [ -z "${GIT_SSH_COMMAND:-}${GIT_SSH:-}$("$git" config core.sshCommand || true)" ]; then
      export GIT_SSH_COMMAND="ssh -oBatchMode=yes"
    fi
    "$git" fetch -q --depth 1 -- "$url" "$sha" 2>first_error ||
      "$git" fetch -q -- "$url" '+refs/heads/*:refs/remotes/all/*' '+refs/tags/*:refs/tags/*' ||
      { cat first_error >&2; exit 1; }
    "$git" -c core.hooksPath=/dev/null -c core.autocrlf=false -c core.eol=lf -c core.symlinks=true checkout -q --detach "$sha"
    test "$("$git" rev-parse HEAD)" = "$sha" || { echo "$sha is not the id of a commit" >&2; exit 1; }
    # When a file cannot be written, `checkout` says so and still succeeds. This tries again, and then fails.
    "$git" -c core.hooksPath=/dev/null -c core.autocrlf=false -c core.eol=lf -c core.symlinks=true reset -q --hard "$sha"
    "$git" ls-tree -r -z "$sha" >committed
    """
)
_ENVIRONMENT = (
    *("HOME", "PATH", "USER", "XDG_CONFIG_HOME", "SSH_AUTH_SOCK", "GIT_SSH", "GIT_SSH_COMMAND", "GIT_ASKPASS"),
    *("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_*", "GIT_CONFIG_VALUE_*"),
    *("GIT_SSL_CAINFO", "GIT_SSL_CAPATH", "SSL_CERT_FILE", "SSL_CERT_DIR"),
    *("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy"),
)
_LFS_POINTER = b"version https://git-lfs.github.com/spec/"


def files_of_commit(listing: bytes) -> list[str]:
    """The paths in the output of `git ls-tree -r -z`, without those of submodules, which are not fetched."""
    entries = [entry.partition(b"\t") for entry in listing.split(b"\0") if entry]
    return [path.decode(errors="replace") for about, _, path in entries if about.split()[1] != b"commit"]


@rule(desc="Make the JAR of a git library", level=LogLevel.DEBUG)
async def make_git_jar(request: GitJarRequest, bash: BashBinary, git: GitBinary) -> GitJar:
    environment = await environment_vars_subset(EnvironmentVarsRequest(_ENVIRONMENT), **implicitly())
    result = await execute_process(
        Process(
            argv=(bash.path, "-c", _FETCH, "fetch", git.path, request.url, request.sha),
            env={**environment, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"},
            output_directories=("checkout",),
            output_files=("committed",),
            description=f"Fetch {request.description} from {request.url}",
            timeout_seconds=900,
            # The environment can have a token in it, which must not get into a remote cache.
            cache_scope=ProcessCacheScope.LOCAL_SUCCESSFUL,
        ),
        **implicitly(),
    )
    if result.exit_code != 0:
        raise GitLibraryError(
            f"git could not fetch commit {request.sha} of {request.url}, for {request.description}:\n"
            f"{result.stderr.decode(errors='replace')}"
        )

    committed = await get_digest_contents(await digest_subset_to_digest(DigestSubset(result.output_digest, PathGlobs(["committed"]))))
    only_checkout = await digest_subset_to_digest(DigestSubset(result.output_digest, PathGlobs(["checkout/**"])))
    checkout = Checkout(
        await get_digest_entries(await remove_prefix(RemovePrefix(only_checkout, "checkout"))),
        files_of_commit(committed[0].content),
    )
    root = request.deps_root or "."
    deps_edn = None
    if found := checkout.file(posixpath.join(root, "deps.edn")):
        contents = await get_digest_contents(await create_digest(CreateDigest([found])))
        deps_edn = read_library_deps_edn(contents[0].content.decode(errors="replace"))
    if request.paths is None and deps_edn and deps_edn.problem:
        raise GitLibraryError(f"The deps.edn of {request.description} does not say where its files are: {deps_edn.problem}. Set `paths`.")
    if request.paths is None and deps_edn is None:
        maven = [
            path for path in ("src/main/clojure", "src/main/java", "src/main/resources") if checkout.files_in(posixpath.join(root, path))[0]
        ]
        if maven:
            raise GitLibraryError(
                f"{request.description} has no deps.edn, and its files seem not to be in `src` itself. Set `paths`, for example to {maven}."
            )
    paths = request.paths or (deps_edn and deps_edn.paths) or ("src",)

    # As on a classpath, the first directory that has a file wins.
    files: dict[str, FileEntry] = {}
    without_files, links = [], []
    for path in paths:
        in_path, dead_links = checkout.files_in(posixpath.join(root, path))
        files = {**in_path, **files}
        links.extend(dead_links)
        if not in_path:
            without_files.append(path)
    if not files:
        raise GitLibraryError(
            f"{request.description} has no files in {', '.join(paths)} at commit {request.sha}. Set `paths` or `deps_root`."
        )
    warnings = []
    if without_files:
        warnings.append(f"No files found in these paths: {', '.join(without_files)}.")
    if links:
        warnings.append(f"These symbolic links lead out of the repository, or nowhere, and are left out: {', '.join(sorted(set(links)))}.")
    # Under numbers, because one path can have a file where another has a directory. A JAR can have both.
    names = {str(number): name for number, name in enumerate(files)}
    numbered = await get_digest_contents(
        await create_digest(CreateDigest(FileEntry(number, files[name].file_digest) for number, name in names.items()))
    )
    content_of = {names[file.path]: file.content for file in numbered}
    if pointers := sorted(name for name, content in content_of.items() if content.startswith(_LFS_POINTER)):
        warnings.append(
            f"These files are in Git LFS, which is not supported. The JAR only has the pointers to them: {', '.join(pointers)}."
        )
    return GitJar(make_jar(content_of), len(files), deps_edn, tuple(warnings))


# ---------------------------------------------------------------------------------------------
# The goal
# ---------------------------------------------------------------------------------------------


def missing_dependencies(deps_edn: LibraryDepsEdn, declared: Iterable[tuple[str, str]]) -> list[str]:
    have = set(declared)
    return [
        f"{':'.join(library)} ({version})" if version else ":".join(library) for library, version in deps_edn.deps if library not in have
    ]


def _name(target: Target) -> str:
    return f"{target[JvmArtifactGroupField].value}:{target[JvmArtifactArtifactField].value}"


@goal_rule
async def fetch_git_deps(console: Console, targets: Targets, subsystem: FetchGitDepsSubsystem, workspace: Workspace) -> FetchGitDeps:
    libraries = [target for target in targets if target.has_field(GitJarField)]
    if not libraries:
        console.print_stderr("No `clojure_git_dep` targets were given. For all of them, run `pants fetch-git-deps ::`.")
        return FetchGitDeps(exit_code=0)

    paths = {target.address: str(target[GitJarField].file_path) for target in libraries}
    # Asked of the disk, and not of Pants, which may be set to ignore JARs.
    to_fetch = [
        target for target in libraries if subsystem.force or not os.path.exists(os.path.join(BuildRoot().path, paths[target.address]))
    ]
    # With a parametrized `resolve`, several targets have the same JAR.
    to_fetch = list({paths[target.address]: target for target in to_fetch}.values())
    jars = await concurrently(
        make_git_jar(
            GitJarRequest(
                description=_name(target),
                url=target[GitUrlField].value,
                sha=target[GitShaField].value,
                deps_root=target[GitDepsRootField].value,
                paths=target[GitPathsField].value,
            ),
            **implicitly(),
        )
        for target in to_fetch
    )
    digests = await concurrently(
        create_digest(CreateDigest([FileContent(paths[target.address], jar.content)])) for target, jar in zip(to_fetch, jars, strict=True)
    )
    workspace.write_digest(await merge_digests(MergeDigests(digests)))
    # Pants now looks at the files again, but not at the directories that they are in. If it had listed those before, a
    # `generate-lockfiles` right after this would not see the JARs until Pants' file watcher noticed them.
    directories = {str(directory) for target in to_fetch for directory in PurePath(paths[target.address]).parents}
    workspace._scheduler.invalidate_files({"" if directory == "." else directory for directory in directories})

    dependencies = await concurrently(
        resolve_targets(**implicitly(DependenciesRequest(target[GitLibraryDependenciesField]))) for target in to_fetch
    )
    for target, jar, found in zip(to_fetch, jars, dependencies, strict=True):
        console.print_stdout(f"Wrote {paths[target.address]} ({pluralize(jar.files, 'file')})")
        notes = list(jar.warnings)
        if jar.deps_edn is None:
            notes.append("It has no deps.edn, so Pants cannot tell what it needs. Name that in `dependencies`.")
        else:
            declared = [
                (one[JvmArtifactGroupField].value, one[JvmArtifactArtifactField].value)
                for one in found
                if one.has_field(JvmArtifactGroupField)
            ]
            if missing := missing_dependencies(jar.deps_edn, declared):
                notes.append(f"Its deps.edn asks for libraries that its `dependencies` do not name: {', '.join(missing)}.")
            if jar.deps_edn.needs_preparation:
                notes.append(
                    "It has to be built before use (`:deps/prep-lib`), which Pants does not do. What that makes is not in the JAR."
                )
        for note in notes:
            logger.warning(f"{target.address}: {note}")
    if already_there := len(set(paths.values())) - len(to_fetch):
        console.print_stdout(f"{pluralize(already_there, 'JAR')} already there.")

    if to_fetch:
        console.print_stdout("If you added or changed a library, now run `pants generate-lockfiles`.")
    return FetchGitDeps(exit_code=0)


def rules():
    return collect_rules()
