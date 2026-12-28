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
from typing import Any

_BLANK = re.compile(r"(?:[\s,]+|;[^\n]*)*")
_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"', re.DOTALL)
_CHARACTER = re.compile(r"\\(?:[A-Za-z0-9]+|.)", re.DOTALL)
_TOKEN = re.compile(r'[^\s,;"()\[\]{}^\\]+')
_CLOSERS = {"(": ")", "[": "]", "{": "}", "#{": "}"}
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}


class _NotEdn(Exception):
    pass


class _Symbol(str):
    """A keyword, symbol, number or character: anything that is neither a string nor a collection."""


class _Map(list):
    """The forms of a map, keys and values in turn."""


# What a discarded form (`#_ form`) reads as.
_NOTHING = object()


def _read(text: str, at: int) -> tuple[Any, int]:
    """Read the form at `at`, and return it with the position after it."""
    at = _BLANK.match(text, at).end()  # type: ignore[union-attr]
    if at >= len(text):
        raise _NotEdn("unexpected end")
    if text.startswith("#_", at):
        _, at = _read_form(text, at + 2)
        return _NOTHING, at
    if text[at] == "^":  # Metadata, and then the form that has it.
        _, at = _read_form(text, at + 1)
        return _read_form(text, at)
    opener = "#{" if text.startswith("#{", at) else text[at]
    if opener in _CLOSERS:
        return _read_collection(text, at + len(opener), opener)
    if match := _STRING.match(text, at):
        return re.sub(r"\\(.)", lambda m: _ESCAPES.get(m[1], m[1]), match[1], flags=re.DOTALL), match.end()
    if match := _CHARACTER.match(text, at) or _TOKEN.match(text, at):
        if match[0].startswith("#"):  # A tag, and then the form that it tags.
            return _read_form(text, match.end())
        return _Symbol(match[0]), match.end()
    raise _NotEdn(f"unexpected {text[at]!r}")


def _read_form(text: str, at: int) -> tuple[Any, int]:
    """Like `_read`, but passes over discarded forms."""
    form = _NOTHING
    while form is _NOTHING:
        form, at = _read(text, at)
    return form, at


def _start_of_form(text: str) -> int:
    """Where the first form begins that is not discarded."""
    at = _BLANK.match(text, 0).end()  # type: ignore[union-attr]
    while text.startswith("#_", at):
        _, at = _read_form(text, at + 2)
        at = _BLANK.match(text, at).end()  # type: ignore[union-attr]
    return at


def _read_collection(text: str, at: int, opener: str) -> tuple[list[Any], int]:
    forms: list[Any] = _Map() if opener == "{" else []
    while True:
        at = _BLANK.match(text, at).end()  # type: ignore[union-attr]
        if text.startswith(_CLOSERS[opener], at):
            return forms, at + 1
        form, at = _read(text, at)
        if form is not _NOTHING:
            forms.append(form)


def _value(form: Any, key: str) -> Any:
    """The value of a keyword in a map, or nothing if there is none."""
    if isinstance(form, _Map):
        for name, value in zip(form[::2], form[1::2], strict=False):
            if isinstance(name, _Symbol) and name == key:
                return value
    return None


def _strings(form: Any) -> tuple[str, ...]:
    return tuple(item for item in form if _is_string(item)) if isinstance(form, list) else ()


def _is_string(form: Any) -> bool:
    return isinstance(form, str) and not isinstance(form, _Symbol)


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
        config, _ = _read_form(config_edn, 0)
    except (_NotEdn, RecursionError):
        return CljKondoConfig()
    exclude, output = _value(config, ":exclude-files"), _value(config, ":output")
    return CljKondoConfig(
        config_paths=_strings(_value(config, ":config-paths")),
        patterns=FilePatterns(
            exclude=exclude if _is_string(exclude) else None,
            output_exclude=_strings(_value(output, ":exclude-files")),
            output_include=_strings(_value(output, ":include-files")),
        ),
    )


def _edn_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


# Has clj-kondo use the patterns of a configuration no longer: Pants has applied them.
WITHOUT_FILE_PATTERNS = '{:exclude-files "(?!)" :output {:exclude-files ^:replace [] :include-files ^:replace []}}'

_TEXT_OR_METADATA = re.compile(r'"(?:[^"\\]|\\.)*"|\\.|;[^\n]*|(\^)', re.DOTALL)


def _without_metadata(config_edn: str) -> str:
    """The same configuration without `^:replace`, which is the only metadata that means something to clj-kondo."""
    parts, position = [], 0
    for match in _TEXT_OR_METADATA.finditer(config_edn):
        if match[1] and match.start() >= position:
            parts.append(config_edn[position : match.start()])
            _, position = _read_form(config_edn, match.end())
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
        if _start_of_form(text) == len(text):
            text = "{}"  # clj-kondo takes a file with nothing in it, or only comments, for this.
        config, _ = _read_form(text, 0)
        if not isinstance(config, _Map):
            return text
        if (auto_load := _value(config, ":auto-load-configs")) is not None and auto_load == "false":
            return text
        paths = _value(config, ":config-paths")
        added = " ".join(_edn_string(directory) for directory in found_directories if directory not in _strings(paths))
        if not added or not (paths is None or isinstance(paths, list) or paths == "nil"):
            return text
        # A map can only have a key once, so the `:config-paths` that are there have to be found.
        at = _start_of_form(text) + 1
        while paths is not None:
            key, end_of_key = _read_form(text, at)
            _, at = _read_form(text, end_of_key)
            if key == ":config-paths" and isinstance(key, _Symbol):
                all_paths = " ".join((*(_edn_string(path) for path in _strings(paths)), added))
                return f"{text[:end_of_key]} [{all_paths}]{text[at:]}"
        return f"{text[:at]}:config-paths [{added}] {text[at:]}"
    except (_NotEdn, RecursionError):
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
    paths = "\n  ".join(_edn_string(path) for path in config_paths)
    # Hooks are not code to analyse. clj-kondo finds them if it is given whole directories.
    hooks = r"(?:^|/)\.clj-kondo/"
    exclude_files = _edn_string(hooks if exclude is None else f"{hooks}|(?:{exclude})")
    return f"{{:config-paths\n [{paths}]\n :exclude-files {exclude_files}\n {_ANALYSE_ALL}}}\n"
