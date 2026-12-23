"""Reading the one thing in a clj-kondo `config.edn` that Pants has to know: `:config-paths`.

`:config-paths` names further directories to take configuration and hooks from. They are often
outside `.clj-kondo/`: a repository of several libraries points it at the configuration that the
libraries export (`../log/resources/clj-kondo.exports/org/log`). clj-kondo runs in a sandbox,
which holds only what Pants puts there, so Pants has to find these directories by itself.
"""

from __future__ import annotations

import re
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


def _read_collection(text: str, at: int, opener: str) -> tuple[list[Any], int]:
    forms: list[Any] = _Map() if opener == "{" else []
    while True:
        at = _BLANK.match(text, at).end()  # type: ignore[union-attr]
        if text.startswith(_CLOSERS[opener], at):
            return forms, at + 1
        form, at = _read(text, at)
        if form is not _NOTHING:
            forms.append(form)


def config_paths(config_edn: str) -> tuple[str, ...]:
    """The `:config-paths` of a clj-kondo `config.edn`, as written there.

    Empty if it has none, and also if the file is not EDN: clj-kondo reads the same file, and
    its complaint about it is the one to show.
    """
    try:
        config, _ = _read_form(config_edn, 0)
    except (_NotEdn, RecursionError):
        return ()
    if not isinstance(config, _Map):
        return ()
    for key, value in zip(config[::2], config[1::2], strict=False):
        if isinstance(key, _Symbol) and key == ":config-paths" and isinstance(value, list):
            return tuple(path for path in value if isinstance(path, str) and not isinstance(path, _Symbol))
    return ()
