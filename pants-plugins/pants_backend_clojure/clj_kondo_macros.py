"""What the text of first-party code and of clj-kondo's configuration says about how often to analyse.

A macro can say in its metadata how clj-kondo is to read it (`:clj-kondo/lint-as` and the like).
clj-kondo writes that down as it analyses the macro, and applies it from its next run on. To
analyse everything twice for that is slow, and the files that hold such macros are few. So they
are analysed first, by themselves, and then everything is, once.

Both functions here go by the text, and are quick rather than exact:

- A file that `may_configure_macros` misses costs time, and changes no finding: the analysis of
  everything comes upon the configuration, which is then seen to be new, and is run again.
- `needs_the_analysis_of_others` says yes too often rather than too seldom, which costs the same.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

# `#_:clj-kondo/ignore` and `#_{:clj-kondo/ignore [...]}` are about the form that comes next, and
# what an `ns` form has is about the namespace. Neither is about a macro, and they are what most
# files that name clj-kondo name it for.
_IGNORE_HINT = re.compile(rb"#_\s*(?::clj-kondo/ignore|\{\s*:clj-kondo/ignore[^{}]*\})")
_NS_FORM = re.compile(rb"^\(ns\s.*?(?=^\(|\Z)", re.MULTILINE | re.DOTALL)

_NOT_IN_SYMBOL = rb"\s\[\](){}\"'`~@^,;"
_SYMBOL = re.compile(rb"[^" + _NOT_IN_SYMBOL + rb"]+")
# `[some.namespace :refer :all]`, and all that is in a `(:use ...)` clause.
_REFERS_TO_ALL = re.compile(rb"[\[(]\s*([^" + _NOT_IN_SYMBOL + rb"]++)[^\[\](){}]*?:refer\s+:all")
_USE = re.compile(rb"\(:use\s((?:[^()]|\([^()]*\))*)\)")

# Strings and comments, and characters, of which one is `\\"`.
_NOT_CODE = re.compile(rb"\"(?:[^\"\\]|\\.)*\"|;[^\n]*|\\.", re.DOTALL)
_TOP_LEVEL = re.compile(rb"^(?=\()", re.MULTILINE)
# A definition in what a hook makes of a call: a quoted symbol, or a form that is not at the
# start of a line, where the definitions of the hook's own file are.
_MAKES_DEFINITIONS = re.compile(
    rb"(?:'|(?<=[^\n])\()(?:clojure\.core/)?(?:def|defn-?|defmacro|defmulti|defonce|declare|intern)(?=[" + _NOT_IN_SYMBOL + rb"])"
)
# `some.namespace/macro hook.namespace/function`, as under `:hooks`. In a lookahead, so that
# every two symbols that follow one another are found.
_HOOK = re.compile(rb"(?<![^\s{,])(?=([^\s{}\[\]()\",:/]+)/[^\s{}\[\]()\",]+[\s,]+([^\s{}\[\]()\",:/]+)/)")


def may_configure_macros(source: bytes) -> bool:
    """Whether a source file may have a macro, or a function, with configuration in its metadata."""
    return b"clj-kondo" in source and b"clj-kondo" in _NS_FORM.sub(b"", _IGNORE_HINT.sub(b"", source), count=1)


def _path_of(namespace: bytes) -> str:
    return namespace.decode(errors="replace").replace("-", "_").replace(".", "/")


def _refers_to_all_of_first_party(sources: Mapping[str, bytes]) -> bool:
    # clj-kondo does this for `.clj` files alone: those that refer, and those that are referred to.
    clj_files = {path: source for path, source in sources.items() if path.endswith(".clj")}
    referred = set()
    for source in clj_files.values():
        if b":all" in source:
            referred.update(_REFERS_TO_ALL.findall(source))
        if b"(:use" in source:
            for used in _USE.findall(source):
                referred.update(_SYMBOL.findall(used))
    endings = tuple(f"/{_path_of(namespace)}.clj" for namespace in referred if not namespace.startswith(b":"))
    return any(f"/{path}".endswith(endings) for path in clj_files)


def _defines_what_others_define(hooks: bytes) -> bool:
    """Whether a file with hooks has one that asks for the analysis of a namespace and makes definitions.

    It may do both in one function, or one of them in a function that it calls.
    """
    functions = [function for function in _TOP_LEVEL.split(_NOT_CODE.sub(b" ", hooks)) if len(function.split(maxsplit=2)) > 2]
    asking = [function for function in functions if b"ns-analysis" in function]
    defining = [function for function in functions if _MAKES_DEFINITIONS.search(function)]

    def calls(function: bytes, other: bytes) -> bool:
        return other.split(maxsplit=2)[1] in _SYMBOL.findall(function)

    return any(one is other or calls(one, other) or calls(other, one) for one in asking for other in defining)


def _uses_hook_that_defines_what_others_define(sources: Mapping[str, bytes], config: Mapping[str, bytes]) -> bool:
    hooks = [
        path.rpartition(".")[0]
        for path, content in config.items()
        if not path.endswith(".edn") and b"ns-analysis" in content and _defines_what_others_define(content)
    ]
    if not hooks:
        return False
    configured = {pair for path, content in config.items() if path.endswith(".edn") for pair in _HOOK.findall(content)}
    macro_namespaces = {macro for macro, hook in configured if any(f"/{path}".endswith(f"/{_path_of(hook)}") for path in hooks)}
    # Every file uses what is in `clojure.core`, and none has to name it.
    return b"clojure.core" in macro_namespaces or any(namespace in source for source in sources.values() for namespace in macro_namespaces)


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

    Not seen is a hook that does one of the two, asking and defining, with the help of another file.

    `sources` are the first-party files and `config` those of clj-kondo's configuration, each as
    path and content.
    """
    by_path = dict(sources)
    return _refers_to_all_of_first_party(by_path) or _uses_hook_that_defines_what_others_define(by_path, dict(config))
