"""Decides whether first-party code can be analysed by clj-kondo once, or needs two passes.

Background: a macro can carry clj-kondo configuration in its metadata, such as
`:clj-kondo/lint-as`. clj-kondo finds that configuration while it analyses the macro's file, but
only applies it from its next run on. The simple solution is to analyse all files twice.

The faster solution is to analyse only the files that may contain such macros first, and then
analyse all files once, with the configuration that the first step found. This module answers the
two questions that this raises, by searching the text of the files:

- `may_configure_macros`: does this file have to be part of the first step? A wrong "no" only
  costs time. The configuration then turns up in the pass over all files, and that is repeated.
- `needs_two_passes`: could a second pass over all files change the result for another reason? A
  wrong "no" leads to wrong lint findings, and nothing would show it. So the answer is "no" only
  for code that is clearly safe, and "yes" for everything else.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

# `#_:clj-kondo/ignore` and `#_{:clj-kondo/ignore [...]}` apply to the next form, and configuration
# in an `ns` form applies to that namespace. Neither configures a macro, and most files that
# mention clj-kondo do so for one of these.
_IGNORE_HINT = re.compile(rb"#_\s*(?::clj-kondo/ignore|\{\s*:clj-kondo/ignore[^{}]*\})")
_NS_FORM = re.compile(rb"^\(ns\s.*?(?=^\(|\Z)", re.MULTILINE | re.DOTALL)

_NOT_IN_SYMBOL = rb"\s\[\](){}\"'`~@^,;"
_SYMBOL = re.compile(rb"[^" + _NOT_IN_SYMBOL + rb"]+")
_SYMBOL_STARTS = rb"(?<![^" + _NOT_IN_SYMBOL + rb"])"
_SYMBOL_ENDS = rb"(?![^" + _NOT_IN_SYMBOL + rb"])"
_BRACKET = re.compile(rb"[()\[\]{}]")
_OPENING = (b"(", b"[", b"{")

# Strings, characters (such as `\\"` and `\\newline`) and comments, and what is left of each: `""`, `\\` or a blank.
_NOT_CODE = re.compile(rb"(\")[^\"\\]*+(?:\\.[^\"\\]*+)*+\"|(\\)(?:[A-Za-z0-9]++|.)|(?:;|#!)[^\n]*+", re.DOTALL)
_IN_ITS_PLACE = rb"\1\1\2 "
_METADATA = re.compile(rb"#?\^|#_")
_BLANKS = re.compile(rb"[\s,]*")

# The symbol `use`, with or without a namespace alias. To search for the end of it first is much faster.
_USE = _SYMBOL_STARTS + rb"(?:[^" + _NOT_IN_SYMBOL + rb"/:]+/)?use" + _SYMBOL_ENDS
_END_OF_USE = re.compile(rb"use" + _SYMBOL_ENDS)
_BRACKET_OR_END_OF_USE = re.compile(rb"[()\[\]{}]|use" + _SYMBOL_ENDS)
_BEFORE_USE = re.compile(rb"(?:\A|[" + _NOT_IN_SYMBOL + rb"])((?:[^" + _NOT_IN_SYMBOL + rb"/:]+/)?)\Z")
# What refers to all names of a namespace, other than `use` as a function.
_REFERS_TO_ALL = re.compile(
    rb":(?:refer|refer-macros|only)[\s,]+(?::all" + _SYMBOL_ENDS + rb"|#\?)"  # `:refer :all`, `:refer #?(:clj :all)`
    rb"|[(\[][\s,]*:use" + _SYMBOL_ENDS
)
_MAX_ALIAS = 200  # characters before `use` to look for an alias in
# clj-kondo expands these before it looks for calls: `(-> 'some.namespace use)`.
_THREADS = (b"->", b"->>", b"doto")
# The few ways to refer to all names that are known to be safe, unless the namespace is a first-party
# one: `[clojure.test :refer :all]`, `[clojure.test :as t :refer :all]`, `(:use clojure.test)`.
_CLOJURE_NAMESPACE = rb"(clojure\.[^" + _NOT_IN_SYMBOL + rb"/]+)"
_REFERS_TO_ALL_OF_CLOJURE = re.compile(
    rb"\[\s*" + _CLOJURE_NAMESPACE + rb"(?:\s+:as\s+[^" + _NOT_IN_SYMBOL + rb"]+)?\s+:refer\s+:all\s*\]"
    rb"|\(\s*:use\s+(?:" + _CLOJURE_NAMESPACE + rb"|\[\s*" + _CLOJURE_NAMESPACE + rb"\s*\])\s*\)"
)
_DECLARES_CLOJURE_NAMESPACE = re.compile(rb"\(ns\s+" + _CLOJURE_NAMESPACE)
_MORE_BEFORE_NAMESPACE = re.compile(rb"\(ns\s+[\^#;]")
_PATH_OF_CLOJURE_NAMESPACE = re.compile(r"(?:^|/)(?=(clojure/.*)\.[^./]+$)")
# To skip most files quickly: a file without one of these cannot refer to all names of a namespace.
# They begin with plain text, and not with a lookbehind, which Python searches for much faster.
_MAY_REFER_TO_ALL = (re.compile(rb":all" + _SYMBOL_ENDS), _END_OF_USE, re.compile(rb"#\?"))

# The code of a hook can build such a form out of parts, and can have them in strings.
_PART_OF_REFERRING_TO_ALL = re.compile(_SYMBOL_STARTS + rb":(?:all|use)" + _SYMBOL_ENDS + rb"|" + _USE)
_PART_IN_STRING = re.compile(rb":(?:all|use)" + _SYMBOL_ENDS + rb"|(?:\A\"|\()[\s,]*(?:[^" + _NOT_IN_SYMBOL + rb"/:]+/)?use" + _SYMBOL_ENDS)
_HOOK_EXTENSIONS = (".clj_kondo", ".clj", ".cljc")


def may_configure_macros(source: bytes) -> bool:
    """Whether a source file may have a macro, or a function, with configuration in its metadata."""
    return b"clj-kondo" in source and b"clj-kondo" in _NS_FORM.sub(b"", _IGNORE_HINT.sub(b"", source), count=1)


def _end_of_form(code: bytes, start: int) -> int:
    depth = 0
    for bracket in _BRACKET.finditer(code, start):
        depth += 1 if bracket[0] in _OPENING else -1
        if not depth:
            return bracket.end()
    return len(code)


def _without_text(source: bytes) -> bytes:
    """The source without comments, and without the content of strings and characters."""
    return _NOT_CODE.sub(_IN_ITS_PLACE, source)


def _end_of_next_form(code: bytes, position: int) -> int:
    """Where the next form ends, in code that `_without_text` returned. It can have a prefix, as in `'x` or `#{x}`."""
    forms = 1
    while forms and position < len(code):
        if blanks := _BLANKS.match(code, position):
            position = blanks.end()
        if prefix := _METADATA.match(code, position):
            position = prefix.end()
            forms += 1  # What the prefix applies to, and then the form itself.
        elif code[position : position + 1] in _OPENING:
            position = _end_of_form(code, position)
            forms -= 1
        elif code[position : position + 2] == b'""':
            position += 2
            forms -= 1
        elif symbol := _SYMBOL.match(code, position):
            position = symbol.end()
            if not symbol[0].startswith(b"#") or symbol[0].startswith(b"##"):
                forms -= 1  # Otherwise it is a part of what follows: `#{x}`, `#inst "2020"`.
        elif code[position : position + 1] in (b"'", b"`", b"~", b"@"):
            position += 1
        else:
            break  # A closing bracket: there is no form.
    return position


def _without_metadata(code: bytes) -> bytes:
    """Code that `_without_text` returned, without metadata and `#_` forms."""
    parts, position = [], 0
    for match in _METADATA.finditer(code):
        if match.start() >= position:
            parts += [code[position : match.start()], b" "]
            position = _end_of_next_form(code, match.end())
    return b"".join((*parts, code[position:]))


def _without_safe_references(source: bytes, first_party: frozenset[bytes]) -> bytes:
    """The source without the forms that refer to all of a namespace of Clojure, or of a Clojure library."""

    def replacement(match: re.Match[bytes]) -> bytes:
        namespace = next(group for group in match.groups() if group)
        # An empty form, so that a `#_` before it does not apply to the next one.
        return match[0] if namespace in first_party else b"[]"

    return _REFERS_TO_ALL_OF_CLOJURE.sub(replacement, source)


def _declared_clojure_namespaces(source: bytes) -> list[bytes]:
    if b"clojure." in source and _MORE_BEFORE_NAMESPACE.search(source):
        source = _without_metadata(_without_text(source))
    return _DECLARES_CLOJURE_NAMESPACE.findall(source)


def _calls_use(code: bytes) -> bool:
    """Whether code calls `use`: as `(use ...)`, or by way of `(-> ... use)`."""
    around: list[int] = []  # Where the forms begin that the current position is in.
    for match in _BRACKET_OR_END_OF_USE.finditer(code):
        if match[0] in _OPENING:
            around.append(match.start())
        elif match[0] != b"use":
            if around:
                around.pop()
        elif around and code[around[-1] : around[-1] + 1] == b"(":
            before = _BEFORE_USE.search(code, max(0, match.start() - _MAX_ALIAS), match.start())
            first = _SYMBOL.search(code, around[-1])
            if before is not None and first is not None and (first.start() == before.start(1) or first[0].endswith(_THREADS)):
                return True
    return False


def _source_needs_two_passes(source: bytes, first_party: frozenset[bytes]) -> bool:
    # Each step takes longer than the one before, and few files get to the last one.
    if not any(pattern.search(source) for pattern in _MAY_REFER_TO_ALL):
        return False
    code = _without_safe_references(_without_text(source), first_party)
    if not any(pattern.search(code) for pattern in _MAY_REFER_TO_ALL):
        return False
    code = _without_metadata(code)
    return _REFERS_TO_ALL.search(code) is not None or _calls_use(code)


def _hook_needs_two_passes(source: bytes) -> bool:
    return (
        b"ns-analysis" in source
        or _PART_OF_REFERRING_TO_ALL.search(_without_metadata(_without_safe_references(_without_text(source), frozenset()))) is not None
        or _strings_need_two_passes(source)
    )


def _strings_need_two_passes(source: bytes) -> bool:
    return any(text[0].startswith(b'"') and _PART_IN_STRING.search(text[0]) for text in _NOT_CODE.finditer(source))


def _hooks_need_two_passes(sources: Mapping[str, bytes], config: Mapping[str, bytes]) -> bool:
    for path, content in config.items():
        if path.endswith(_HOOK_EXTENSIONS) and _hook_needs_two_passes(content):
            return True
        # A hook can be written as a string in the configuration.
        if path.endswith(".edn") and (b"ns-analysis" in content or _strings_need_two_passes(content)):
            return True
    # So can one in the metadata of a macro, and newer versions of clj-kondo can use the macro itself.
    return any(
        b"clj-kondo" in source and (b"macroexpand-hook" in source or (b":hooks" in source and _hook_needs_two_passes(source)))
        for source in sources.values()
    )


def needs_two_passes(sources: Iterable[tuple[str, bytes]], config: Iterable[tuple[str, bytes]], *, check_hooks: bool) -> bool:
    """Whether the analysis of a file may depend on that of another first-party file.

    If so, all files have to be analysed twice, so that the second pass has the results of the
    first. clj-kondo looks up another file's analysis in two cases:

    - For `:refer :all` and `use` in a `.clj` file, to find out which names they bring in.
    - For a hook that calls `ns-analysis`. Such a hook can generate definitions from what it finds.
      A hook can also generate a `:refer :all`.

    Many hooks that call `ns-analysis` only report findings, which one pass is enough for. That is
    hard to tell from their code, so it is not attempted. With `check_hooks=False`, hooks are taken
    to be of that kind.

    `sources` are the first-party files and `config` the files of clj-kondo's configuration, as
    pairs of path and content.
    """
    by_path, config_by_path = dict(sources), dict(config)
    if any(b"clojure.core/use" in content for content in config_by_path.values()):
        return True  # `:lint-as {some/macro clojure.core/use}`
    if any(b"clj-kondo" in source and b"clojure.core/use" in source for source in by_path.values()):
        return True  # The same, in the metadata of a macro
    # There are few hooks, so this comes before the search in all sources, which can take seconds.
    if check_hooks and _hooks_need_two_passes(by_path, config_by_path):
        return True
    # clj-kondo looks up the names only from and in files that are not `.cljc` or `.cljs`.
    clj_files = {path: source for path, source in by_path.items() if not path.endswith((".cljc", ".cljs"))}
    first_party = frozenset(
        match[1].replace("_", "-").replace("/", ".").encode() for path in clj_files for match in _PATH_OF_CLOJURE_NAMESPACE.finditer(path)
    ).union(namespace for source in clj_files.values() for namespace in _declared_clojure_namespaces(source))
    return any(_source_needs_two_passes(source, first_party) for source in clj_files.values())
