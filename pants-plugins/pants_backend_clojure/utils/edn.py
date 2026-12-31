"""Reading and writing EDN, as far as the plugin needs it."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any

EdnValue = str | bool | int | None | Iterable["EdnValue"] | Mapping[str, "EdnValue"]


def edn_string(text: str) -> str:
    """EDN has strings as JSON has them: quotes, backslashes and others are escaped the same way."""
    return json.dumps(text, ensure_ascii=False)


def edn(value: EdnValue) -> str:
    if value is None:
        return "nil"
    if isinstance(value, str):
        return edn_string(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{edn(key)} {edn(of_key)}" for key, of_key in value.items()) + "}"
    return "[" + " ".join(edn(each) for each in value) + "]"


_BLANK = re.compile(r"(?:[\s,]+|;[^\n]*)*")
_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"', re.DOTALL)
_CHARACTER = re.compile(r"\\(?:[A-Za-z0-9]+|.)", re.DOTALL)
_TOKEN = re.compile(r'[^\s,;"()\[\]{}^\\]+')
_CLOSERS = {"(": ")", "[": "]", "{": "}", "#{": "}"}
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}


class NotEdn(Exception):
    pass


class EdnSymbol(str):
    """A keyword, symbol, number or character: anything that is neither a string nor a collection."""


class EdnMap(list):
    """The forms of a map, keys and values in turn."""


# What a discarded form (`#_ form`) reads as.
_NOTHING = object()


def _read(text: str, at: int) -> tuple[Any, int]:
    """Read the form at `at`, and return it with the position after it."""
    at = _BLANK.match(text, at).end()  # type: ignore[union-attr]
    if at >= len(text):
        raise NotEdn("unexpected end")
    if text.startswith("#_", at):
        _, at = read_form(text, at + 2)
        return _NOTHING, at
    if text[at] == "^":  # Metadata, and then the form that has it.
        _, at = read_form(text, at + 1)
        return read_form(text, at)
    opener = "#{" if text.startswith("#{", at) else text[at]
    if opener in _CLOSERS:
        return _read_collection(text, at + len(opener), opener)
    if match := _STRING.match(text, at):
        return re.sub(r"\\(.)", lambda m: _ESCAPES.get(m[1], m[1]), match[1], flags=re.DOTALL), match.end()
    if match := _CHARACTER.match(text, at) or _TOKEN.match(text, at):
        if match[0].startswith("#"):  # A tag, and then the form that it tags.
            return read_form(text, match.end())
        return EdnSymbol(match[0]), match.end()
    raise NotEdn(f"unexpected {text[at]!r}")


def read_form(text: str, at: int) -> tuple[Any, int]:
    """Like `_read`, but passes over discarded forms."""
    form = _NOTHING
    while form is _NOTHING:
        form, at = _read(text, at)
    return form, at


def start_of_form(text: str) -> int:
    """Where the first form begins that is not discarded."""
    at = _BLANK.match(text, 0).end()  # type: ignore[union-attr]
    while text.startswith("#_", at):
        _, at = read_form(text, at + 2)
        at = _BLANK.match(text, at).end()  # type: ignore[union-attr]
    return at


def _read_collection(text: str, at: int, opener: str) -> tuple[list[Any], int]:
    forms: list[Any] = EdnMap() if opener == "{" else []
    while True:
        at = _BLANK.match(text, at).end()  # type: ignore[union-attr]
        if text.startswith(_CLOSERS[opener], at):
            return forms, at + 1
        form, at = _read(text, at)
        if form is not _NOTHING:
            forms.append(form)


def value_of(form: Any, key: str) -> Any:
    """The value of a keyword in a map, or nothing if there is none."""
    if isinstance(form, EdnMap):
        for name, value in zip(form[::2], form[1::2], strict=False):
            if isinstance(name, EdnSymbol) and name == key:
                return value
    return None


def strings_in(form: Any) -> tuple[str, ...]:
    return tuple(item for item in form if is_string(item)) if isinstance(form, list) else ()


def is_string(form: Any) -> bool:
    return isinstance(form, str) and not isinstance(form, EdnSymbol)
