"""Reading and writing the parts of clj-kondo's `config.edn` that Pants has to know about.

- `:config-paths` names further directories to take configuration and hooks from. They are often
  outside `.clj-kondo/`: a repository of several libraries points it at the configuration that the
  libraries export (`../log/resources/clj-kondo.exports/org/log`). clj-kondo runs in a sandbox,
  which holds only what Pants puts there, so Pants has to find these directories by itself.
- The patterns that say which files to leave out. A module's own configuration is usually written for
  running clj-kondo in the module's directory, but Pants runs it at the root of the repository. So
  Pants applies these patterns itself.
"""

from __future__ import annotations

import re
import warnings
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache, cached_property

from pants_backend_clojure.utils.edn import EdnMap, EdnSymbol, NotEdn, edn_string, is_string, read_form, start_of_form, strings_in, value_of


@dataclass(frozen=True)
class FilePatterns:
    """The regular expressions in a configuration that say which files to leave out."""

    exclude: str | None = None  # `:exclude-files`: files that are not read at all.
    output_exclude: tuple[str, ...] = ()  # `:output {:exclude-files [...]}`: files whose findings are not shown.
    output_include: tuple[str, ...] = ()  # `:output {:include-files [...]}`: if set, only their findings are.

    def merged_with(self, other: FilePatterns) -> FilePatterns:
        """As clj-kondo merges them: of single values the last one counts, and lists are joined."""
        return FilePatterns(
            other.exclude if other.exclude is not None else self.exclude,
            (*self.output_exclude, *other.output_exclude),
            (*self.output_include, *other.output_include),
        )

    def __bool__(self) -> bool:
        return self != FilePatterns()

    @cached_property
    def error(self) -> str | None:
        """What is wrong with a pattern that cannot be used here, if there is one.

        They are written for Java, whose regular expressions have a few things that those of Python lack.
        """
        for pattern in (*((self.exclude,) if self.exclude is not None else ()), *self.output_exclude, *self.output_include):
            try:
                _compiled(pattern)
            except (re.error, FutureWarning) as error:
                return f"{pattern!r}: {error}"
        return None

    def excludes(self, path: str) -> bool:
        """Whether clj-kondo would not read this file. The path is from the directory of the module."""
        return self.exclude is not None and _compiled(self.exclude).search(path) is not None

    def hides_findings_of(self, path: str) -> bool:
        def matches(patterns: tuple[str, ...]) -> bool:
            return any(_compiled(pattern).search(path) for pattern in patterns)

        return matches(self.output_exclude) or (bool(self.output_include) and not matches(self.output_include))


_NAMED_GROUP = re.compile(r"(?<!\\)\(\?<(?=[A-Za-z])")  # Python has a `P` there.


@cache
def _compiled(pattern: str) -> re.Pattern[str]:
    with warnings.catch_warnings():
        # Python's warning about `[a&&b]` and `[a[b]]`, which mean something else in Java.
        warnings.simplefilter("error", FutureWarning)
        return re.compile(_NAMED_GROUP.sub("(?P<", pattern))


@dataclass(frozen=True)
class CljKondoConfig:
    config_paths: tuple[str, ...] = ()  # As written in the file.
    patterns: FilePatterns = FilePatterns()


def parse_config(config_edn: str) -> CljKondoConfig:
    """What Pants has to know of a clj-kondo `config.edn`.

    Empty if the file is not EDN: clj-kondo reads the same file, and its complaint about it is
    the one to show.
    """
    try:
        config, _ = read_form(config_edn, 0)
    except (NotEdn, RecursionError):
        return CljKondoConfig()
    exclude, output = value_of(config, ":exclude-files"), value_of(config, ":output")
    return CljKondoConfig(
        config_paths=strings_in(value_of(config, ":config-paths")),
        patterns=FilePatterns(
            exclude=exclude if is_string(exclude) else None,
            output_exclude=strings_in(value_of(output, ":exclude-files")),
            output_include=strings_in(value_of(output, ":include-files")),
        ),
    )


# Has clj-kondo use the patterns of a configuration no longer: Pants has applied them.
WITHOUT_FILE_PATTERNS = '{:exclude-files "(?!)" :output {:exclude-files ^:replace [] :include-files ^:replace []}}'

_TEXT_OR_METADATA = re.compile(r'"(?:[^"\\]|\\.)*"|\\.|;[^\n]*|(\^)', re.DOTALL)


def _without_metadata(config_edn: str) -> str:
    """The same configuration without `^:replace`, which is the only metadata that means something to clj-kondo."""
    parts, position = [], 0
    for match in _TEXT_OR_METADATA.finditer(config_edn):
        if match[1] and match.start() >= position:
            parts.append(config_edn[position : match.start()])
            _, position = read_form(config_edn, match.end())
    return " ".join((*parts, config_edn[position:]))


def config_for_analysis(config_edn: str, found_directories: Iterable[str] = ()) -> str:
    """A module's configuration, changed so that it can be combined with those of other modules.

    - `^:replace` would drop what the other modules have.
    - clj-kondo uses some directories in a `.clj-kondo` without being told. It only does so for the
      directory that it is started with. For the others, these `found_directories` have to be named.
      clj-kondo gives them precedence over `:config-paths`, so they come after those.
    """
    try:
        text = _without_metadata(config_edn)
        if start_of_form(text) == len(text):
            text = "{}"  # clj-kondo takes a file with nothing in it, or only comments, for this.
        config, _ = read_form(text, 0)
        if not isinstance(config, EdnMap):
            return text
        if (auto_load := value_of(config, ":auto-load-configs")) is not None and auto_load == "false":
            return text
        paths = value_of(config, ":config-paths")
        added = " ".join(edn_string(directory) for directory in found_directories if directory not in strings_in(paths))
        if not added or not (paths is None or isinstance(paths, list) or paths == "nil"):
            return text
        # A map can only have a key once, so the `:config-paths` that are there have to be found.
        at = start_of_form(text) + 1
        while paths is not None:
            key, end_of_key = read_form(text, at)
            _, at = read_form(text, end_of_key)
            if key == ":config-paths" and isinstance(key, EdnSymbol):
                all_paths = " ".join((*(edn_string(path) for path in strings_in(paths)), added))
                return f"{text[:end_of_key]} [{all_paths}]{text[at:]}"
        return f"{text[:at]}:config-paths [{added}] {text[at:]}"
    except (NotEdn, RecursionError):
        return config_edn  # clj-kondo cannot read it either, and says so when it lints with it.


# Without `:type-mismatch`, or with `:ignore`, clj-kondo does not find out what functions return. Without
# `:auto-load-configs`, it does not see the configuration in the metadata of macros.
_ANALYSE_ALL = """\
:cljc {:features ^:replace [:clj :cljs]}
 :auto-load-configs true
 :skip-comments false
 :ignore false
 :linters {:type-mismatch {:level :error}}"""


def combined_config(config_paths: Iterable[str], exclude: str | None = None) -> str:
    """A `config.edn` that combines the configurations in several directories, for one analysis of all files.

    What one module says would apply to the files of all, so the settings that keep clj-kondo from
    finding out something have no effect here: the file patterns, the languages, and those in
    `_ANALYSE_ALL`. Pants does not pass on files that are excluded by their own configuration.
    `exclude` is one more pattern, for the files of all modules.
    """
    paths = "\n  ".join(edn_string(path) for path in config_paths)
    # Hooks are not code to analyse. clj-kondo finds them if it is given whole directories.
    hooks = r"(?:^|/)\.clj-kondo/"
    exclude_files = edn_string(hooks if exclude is None else f"{hooks}|(?:{exclude})")
    return f"{{:config-paths\n [{paths}]\n :exclude-files {exclude_files}\n {_ANALYSE_ALL}}}\n"
