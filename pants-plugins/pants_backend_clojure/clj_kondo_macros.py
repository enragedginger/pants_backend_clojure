"""What the text of first-party code and of clj-kondo's configuration says about how often to analyse.

A macro can say in its metadata how clj-kondo is to read it (`:clj-kondo/lint-as` and the like).
clj-kondo writes that down as it analyses the macro, and applies it from its next run on. To
analyse everything twice for that is slow, and the files that hold such macros are few. So they
are analysed first, by themselves, and then everything is, once.

Both functions here go by the text, and are quick rather than exact:

- A file that `may_configure_macros` misses costs time, and changes no finding: the analysis of
  everything comes upon the configuration, which is then seen to be new, and is run again.
- `needs_the_analysis_of_others` has to notice, for a no that should be a yes makes for wrong
  findings. A yes too many costs time. So wherever the text leaves it open, it says yes.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass

# `#_:clj-kondo/ignore` and `#_{:clj-kondo/ignore [...]}` are about the form that comes next, and
# what an `ns` form has is about the namespace. Neither is about a macro, and they are what most
# files that name clj-kondo name it for.
_IGNORE_HINT = re.compile(rb"#_\s*(?::clj-kondo/ignore|\{\s*:clj-kondo/ignore[^{}]*\})")
_NS_FORM = re.compile(rb"^\(ns\s.*?(?=^\(|\Z)", re.MULTILINE | re.DOTALL)

_NOT_IN_SYMBOL = rb"\s\[\](){}\"'`~@^,;"
_SYMBOL = re.compile(rb"[^" + _NOT_IN_SYMBOL + rb"]+")
# `:refer :all`, and `use` as a function that is called or as a clause of `ns`.
_REFERS_TO_ALL = re.compile(rb"(?:(:all|:use)|\(\s*+(?:clojure\.core/)?use)(?![^" + _NOT_IN_SYMBOL + rb"])")
# What most tests have, and needs no closer look.
_REFERS_TO_ALL_OF_CLOJURE_TEST = re.compile(rb"\[clojure\.test\s+:refer\s+:all\]")
_REFER = re.compile(rb":refer(?![^" + _NOT_IN_SYMBOL + rb"])")
_OPENING, _CLOSING = b"([{", b")]}"
_BRACKET = re.compile(rb"[()\[\]{}]")
_DECLARES_NAMESPACE = re.compile(rb"\((?:clojure\.core/)?(?:in-)?ns\s+'?((?:#?\^(?:\{[^}]*\}|\S+)\s*)*)([^" + _NOT_IN_SYMBOL + rb"]+)")

# Strings and comments, and characters, of which one is `\\"`.
_NOT_CODE = re.compile(rb"\"(?:[^\"\\]|\\.)*\"|;[^\n]*|\\.", re.DOTALL)
_METADATA = re.compile(rb"#?\^|#_")
_BLANKS = re.compile(rb"\s*")
# What a hook can put into the code it makes: a symbol that is quoted, by itself or in a list, or
# that is written in a string. (A `'` at the end of a symbol is a part of it.)
_QUOTE = re.compile(rb"(?<![^" + _NOT_IN_SYMBOL + rb"])['`]\s*|\(\s*(?:clojure\.core/)?quote\s+")
_CALLED = re.compile(rb"\(\s*([^" + _NOT_IN_SYMBOL + rb"]+)")
_SYMBOL_IN_STRING = re.compile(rb"\"\s*[`']?([^\s\"\\()\[\]{}]+)\s*\"")
_CODE_IN_STRING = re.compile(rb"\"\s*[`'\[]*\(")
_READS_CODE = (b"parse-string", b"parse-string-all", b"read-string")
# In a list that is quoted, not only what is called: `'[def defn]` can be put together to calls later.
_LIKE_A_DEFINITION = re.compile(rb"def(?!ault)|declare|intern|import-")
# Of these it is known that they define nothing for other files to see. Anything else might.
_DEFINES_NOTHING = frozenset(
    b"_ & % . .. -> ->> = and apply assoc binding case comment comp concat cond cond-> cond->> condp conj constantly deref do doall "
    b"doseq dosync dotimes doto fn fn* for future hash-map identity if if-let if-not if-some lazy-seq let let* letfn list locking "
    b"loop map merge new nil not or partial quote recur reify set some-> some->> str throw true try catch finally false update var "
    b"vec vector when when-first when-let when-not when-some while with-meta with-open with-redefs".split()
)
# What defines one name, the first symbol after it that is not metadata.
_DEFINES_ONE = frozenset((b"def", b"defn", b"defn-", b"defmacro", b"defmulti", b"defmethod", b"defonce"))
# `some.namespace/macro hook.namespace/function`, as under `:hooks`. In a lookahead, so that
# every two symbols that follow one another are found.
_HOOK = re.compile(rb"(?<![^\s{,])(?=([^\s{}\[\]()\",:/]+)/[^\s{}\[\]()\",]+[\s,]+([^\s{}\[\]()\",:/]+)/([^\s{}\[\]()\",]+))")
# `{:pattern "..." :name some-group}`, as under `:ns-groups`. A hook can be on a macro of a group.
_NAME_OF_GROUP = re.compile(rb":name\s+([^" + _NOT_IN_SYMBOL + rb"]+)")


def may_configure_macros(source: bytes) -> bool:
    """Whether a source file may have a macro, or a function, with configuration in its metadata."""
    return b"clj-kondo" in source and b"clj-kondo" in _NS_FORM.sub(b"", _IGNORE_HINT.sub(b"", source), count=1)


def _code_of(source: bytes) -> bytes:
    """A file with blanks for its strings, comments and characters: every position stays the same."""
    return _NOT_CODE.sub(lambda match: b" " * len(match[0]), source)


def _path_of(namespace: bytes) -> str:
    return namespace.decode(errors="replace").replace("-", "_").replace(".", "/")


def _with_enclosing_forms(code: bytes, matches: Iterable[re.Match[bytes]]) -> Iterator[tuple[re.Match[bytes], list[int]]]:
    """Each match with where the forms around its end begin, the outermost first."""
    around: list[int] = []
    brackets = _BRACKET.finditer(code)
    bracket = next(brackets, None)
    for match in matches:
        while bracket is not None and bracket.start() < match.end():
            if bracket[0] in _OPENING:
                around.append(bracket.start())
            elif around:
                around.pop()
            bracket = next(brackets, None)
        yield match, around


def _end_of_form(code: bytes, start: int) -> int:
    depth = 0
    for bracket in _BRACKET.finditer(code, start):
        depth += 1 if bracket[0] in _OPENING else -1
        if not depth:
            return bracket.end()
    return len(code)


def _first_symbol(code: bytes, start: int) -> bytes:
    """The first symbol, keyword or the like in the form that begins here."""
    first = _SYMBOL.search(code, start)
    return first[0] if first else b""


def _namespaces_referred_to(source: bytes, prefixes: frozenset[bytes]) -> set[bytes]:
    """The symbols of a file that may be a namespace of which it refers to all.

    That is, everything in the forms that `:refer :all` and `use` are in: whatever else these
    say, and however it is written. In a prefix list, `(app [macros :refer :all])`, the first part
    of the name is in another form; `prefixes` are the first parts that are of interest.
    """
    source = _REFERS_TO_ALL_OF_CLOJURE_TEST.sub(b"", source)
    if not _REFERS_TO_ALL.search(source):
        return set()
    code = _code_of(source)
    found: set[bytes] = set()
    seen: set[int] = set()
    for match, around in _with_enclosing_forms(code, _REFERS_TO_ALL.finditer(code)):
        inner = len(around) - 1
        if match[1] == b":all":
            # Out of `#?(:clj :all)` and `#?@(:clj [:refer :all])`, to the form that names a namespace.
            while inner >= 0 and _first_symbol(code, around[inner]).startswith(b":"):
                inner -= 1
        if inner < 0 or around[inner] in seen:
            continue
        start = around[inner]
        seen.add(start)
        form = code[start : _end_of_form(code, start)]
        if match[1] == b":all" and not _REFER.search(form):
            continue
        symbols = set(_SYMBOL.findall(form))
        first_parts = {_first_symbol(code, outer) for outer in around[:inner]}
        first_parts.update(_first_symbol(form, bracket.start()) for bracket in _BRACKET.finditer(form) if bracket[0] in _OPENING)
        found |= symbols
        found.update(b"%b.%b" % (first, symbol) for first in first_parts & prefixes for symbol in symbols)
    return found


def _refers_to_all_of_first_party(sources: Mapping[str, bytes]) -> bool:
    # clj-kondo does this for `.clj` files alone: those that refer, and those that are referred to.
    clj_files = {path: source for path, source in sources.items() if path.endswith(".clj")}
    # By what they declare, and by every end of their path: the root it starts from is not known here.
    namespaces = {match[2] for source in clj_files.values() for match in _DECLARES_NAMESPACE.finditer(source)}
    for path in clj_files:
        parts = path.removesuffix(".clj").replace("_", "-").split("/")
        namespaces.update(".".join(parts[start:]).encode() for start in range(max(1, len(parts) - 1)))
    prefixes = frozenset(namespace[:dot] for namespace in namespaces for dot in range(len(namespace)) if namespace[dot : dot + 1] == b".")
    return any(not namespaces.isdisjoint(_namespaces_referred_to(source, prefixes)) for source in clj_files.values())


@dataclass(frozen=True)
class _Form:
    """A top-level form of a file with hooks."""

    file: str  # Without extension
    names: frozenset[bytes]  # What it may define, and more
    symbols: frozenset[bytes]  # What it mentions, without namespace or alias
    may_make_definitions: bool


def _without_metadata(source: bytes) -> bytes:
    """The code of a file with blanks for metadata (`^:private`, `^{...}`) and what `#_` discards, too."""
    code = _code_of(source)
    parts, position = [], 0
    for match in _METADATA.finditer(code):
        if match.start() < position:
            continue
        # In the source, as `code` has blanks for a string, and then what follows is not metadata.
        blanks = _BLANKS.match(source, match.end())
        end = blanks.end() if blanks else match.end()
        if code[end : end + 1] in (b"{", b"[", b"("):
            end = _end_of_form(code, end)
        elif symbol := _SYMBOL.match(code, end):
            end = symbol.end()
        parts += [code[position : match.start()], b" " * (end - match.start())]
        position = end
    return b"".join((*parts, code[position:]))


def _may_make_definitions(form: bytes, with_strings: bytes) -> bool:
    """Whether the code that a function of a hook makes may define something."""

    def may_define(symbol: bytes) -> bool:
        namespace, _, name = symbol.rpartition(b"/")
        if symbol.startswith((b":", b"#", b"~")) or (not namespace and b"." in name.strip(b".")):
            return False  # A keyword, a number and the like, or the name of a namespace or class.
        if namespace.rpartition(b".")[2][:1].isupper():
            return False  # A static method or field of a Java class.
        return name not in _DEFINES_NOTHING or namespace not in (b"", b"clojure.core")

    for quote in _QUOTE.finditer(form):
        start = quote.end()
        if form[start : start + 1] in (b"(", b"[", b"{", b"#"):
            quoted = form[start : _end_of_form(form, start)]
            if any(may_define(called) for called in _CALLED.findall(quoted)):
                return True
            if any(_LIKE_A_DEFINITION.match(symbol.rpartition(b"/")[2]) for symbol in _SYMBOL.findall(quoted)):
                return True
        elif (symbol := _SYMBOL.match(form, start)) and may_define(symbol[0]):
            return True
    if any(b"def" in word or b"import" in word or word in (b"declare", b"intern") for word in _SYMBOL_IN_STRING.findall(with_strings)):
        return True
    return any(reads in form for reads in _READS_CODE) and _CODE_IN_STRING.search(with_strings) is not None


def _forms_of(file: str, source: bytes) -> Iterator[_Form]:
    code = _without_metadata(source)
    position = 0
    while (opening := _BRACKET.search(code, position)) is not None:
        start, position = opening.start(), _end_of_form(code, opening.start())
        form = code[start:position]
        symbols = _SYMBOL.findall(form)
        if not symbols or symbols[0] in (b"ns", b"comment"):
            continue
        # The second symbol is the name, or all may be: of a protocol, of an implementation, of a
        # definition inside something else.
        names = symbols[1:2] if symbols[0].rpartition(b"/")[2] in _DEFINES_ONE else symbols
        yield _Form(
            file=file,
            names=frozenset(name.rpartition(b"/")[2] for name in names),
            symbols=frozenset(symbol.rpartition(b"/")[2] for symbol in symbols),
            may_make_definitions=_may_make_definitions(form, source[start:position]),
        )


class _Hooks:
    """The functions of the files with hooks, and which of them a function may call."""

    def __init__(self, files: Mapping[str, bytes]) -> None:
        self.files = files
        self.forms = [form for file, source in files.items() for form in _forms_of(file, source)]
        self.by_name: dict[bytes, list[_Form]] = defaultdict(list)
        for form in self.forms:
            for name in form.names:
                self.by_name[name].append(form)
        # The files whose functions one can call: its own, and those of the namespaces it names.
        declared = {file: {match[2] for match in _DECLARES_NAMESPACE.finditer(_code_of(source))} for file, source in files.items()}
        symbols = {file: set(_SYMBOL.findall(source)) for file, source in files.items()}

        def names(file: str, namespace: bytes) -> bool:
            # `hooks.common`, or `(hooks [common])`.
            first, _, last = namespace.rpartition(b".")
            return namespace in files[file] or {first, last} <= symbols[file]

        self.can_call = {
            file: {other for other in files if other == file or not declared[other] or any(names(file, name) for name in declared[other])}
            for file in files
        }

    def defines_what_others_define(self, namespace: bytes, function: bytes) -> bool:
        """Whether a hook asks for the analysis of a namespace and may make definitions.

        Itself, or in anything that it calls, in its file or in one whose namespace that names. A
        name alone tells what is called, be it a local one, so this finds too much and not too little.
        """
        own = [form for form in self.forms if f"/{form.file}".endswith(f"/{_path_of(namespace)}")]
        pending = [form for form in own if function in form.names] or own
        reached = set(pending)
        while pending:
            caller = pending.pop()
            for name in caller.symbols:
                for form in self.by_name.get(name, ()):
                    if form not in reached and form.file in self.can_call[caller.file]:
                        reached.add(form)
                        pending.append(form)
        return any(b"ns-analysis" in form.symbols for form in reached) and any(form.may_make_definitions for form in reached)


def _uses_hook_that_defines_what_others_define(sources: Mapping[str, bytes], config: Mapping[str, bytes]) -> bool:
    settings = [content for path, content in config.items() if path.endswith(".edn")]
    if any(b"ns-analysis" in content for content in settings):
        return True  # A hook written out in the configuration itself.
    files = {path.rpartition(".")[0]: content for path, content in config.items() if not path.endswith(".edn")}
    if not any(b"ns-analysis" in content for content in files.values()):
        return False
    # A macro's metadata can hold any configuration, hooks included.
    settings += [source for source in sources.values() if b"clj-kondo" in source and b":hooks" in source]
    hooks = _Hooks(files)
    settings = [_code_of(content) for content in settings]
    configured = {pair for content in settings for pair in _HOOK.findall(content)}
    if any(b"#:" in content for content in settings):
        return True  # `#:some.namespace{macro hooks/function}`, which `_HOOK` does not read.
    checked = {hook: hooks.defines_what_others_define(*hook) for hook in {(namespace, function) for _, namespace, function in configured}}
    macro_namespaces = {macro for macro, namespace, function in configured if checked[namespace, function]}
    groups = {name for content in settings if b":ns-groups" in content for name in _NAME_OF_GROUP.findall(content)}
    if b"clojure.core" in macro_namespaces or macro_namespaces & groups:
        # Every file uses what is in `clojure.core`, and none has to name it. What is in a group
        # is for clj-kondo to say.
        return True
    # The last part of its name, for a prefix list has the first parts elsewhere.
    last_parts = {namespace.rpartition(b".")[2] for namespace in macro_namespaces}
    return any(part in source for source in sources.values() for part in last_parts)


def needs_the_analysis_of_others(sources: Iterable[tuple[str, bytes]], config: Iterable[tuple[str, bytes]]) -> bool:
    """Whether what clj-kondo makes of some file depends on its analysis of another first-party file.

    As it analyses a file, clj-kondo looks at that of others in two places only, and finds there
    what an earlier run left:

    - for `:refer :all` and `:use`, to know which names they bring. Without that it takes any
      name that it does not know for one of the first namespace referred to in this way, often
      `clojure.test`, and so does not see what a macro of the second defines;
    - for a hook that asks for it, with `ns-analysis`. Most that do only report something, and do
      that when files are linted. It matters here for a hook that makes definitions of what it
      learns, as for a macro that exports again what another namespace defines.

    `sources` are the first-party files and `config` those of clj-kondo's configuration, each as
    path and content.
    """
    by_path = dict(sources)
    return _refers_to_all_of_first_party(by_path) or _uses_hook_that_defines_what_others_define(by_path, dict(config))
