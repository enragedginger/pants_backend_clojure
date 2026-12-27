"""Tests of what is read off the text of sources and configuration before clj-kondo analyses them."""

from __future__ import annotations

import time

import pytest
from pants_backend_clojure.clj_kondo_macros import may_configure_macros, needs_the_analysis_of_others


@pytest.mark.parametrize(
    "source",
    [
        "(ns a)\n\n(defmacro m {:clj-kondo/lint-as 'clojure.core/def} [x] x)\n",
        "(ns a)\n\n(defmacro ^{:private true :clj-kondo/lint-as 'clojure.core/let} m [x] x)\n",
        "(ns a)\n\n(defn f {:clj-kondo/ignore [:unresolved-symbol]} [x] x)\n",
        "(ns a)\n\n(defmacro m #:clj-kondo{:lint-as 'clojure.core/def} [x] x)\n",
        "(ns a {:clj-kondo/config '{:linters {}}}\n  (:require [b]))\n\n(defmacro m {:clj-kondo/lint-as 'clojure.core/def} [x] x)\n",
        "(defmacro m {:clj-kondo/lint-as 'clojure.core/def} [x] x)\n",
    ],
)
def test_file_that_may_configure_macros(source: str) -> None:
    assert may_configure_macros(source.encode())


@pytest.mark.parametrize(
    "source",
    [
        "(ns a)\n\n(defn f [x] x)\n",
        "(ns a)\n\n#_:clj-kondo/ignore\n(defn f [x] x)\n",
        "(ns a)\n\n(defn f [x]\n  #_{:clj-kondo/ignore [:unused-binding :redundant-do]}\n  (do x))\n",
        "(ns a\n  {:clj-kondo/config '{:linters {:unused-binding {:level :off}}}}\n  (:require [b]))\n\n(defn f [x] x)\n",
    ],
)
def test_file_that_names_clj_kondo_for_other_reasons(source: str) -> None:
    assert not may_configure_macros(source.encode())


def _needs(source: str, config: dict[str, str] | None = None) -> bool:
    sources = {"src/app/some_macros.clj": "(ns app.some-macros)\n", "src/app/portable.cljc": "(ns app.portable)\n", "src/app/a.clj": source}
    return needs_the_analysis_of_others(
        [(path, content.encode()) for path, content in sources.items()],
        [(path, content.encode()) for path, content in (config or {}).items()],
    )


@pytest.mark.parametrize(
    "clause",
    [
        "(:require [app.some-macros :refer :all])",
        "(:require [clojure.string :as str]\n            [app.some-macros :as m :refer :all])",
        "(:require (app [some-macros :refer :all]))",
        "(:use app.some-macros)",
        "(:use [clojure.set :only (union)] [app.some-macros])",
        "(:require [app.some-macros :exclude [other] :refer :all])",
        "(:require [app.some-macros :rename {a b} :refer :all])",
        "(:require [app.some-macros ; ours (all of them)\n            :refer :all])",
        "(:require [app.some-macros :refer ; all\n            :all])",
        "(:require [^:ours app.some-macros :refer :all])",
        "(:require #?(:clj [app.some-macros :refer :all]))",
        "(:require [app.some-macros :refer #?(:clj :all)])",
        "(:require [app.some-macros #?@(:clj [:refer :all])])",
        "(:require (app [other :as o] [some-macros :refer :all]))",
        "(:use [clojure.test] ; :-)\n        [app.some-macros])",
        "(:use [clojure.test] (app [some-macros :exclude (other)]))",
        "(:use (app some-macros))",
        "(:use[clojure.test] [app.some-macros])",
        "(:require [clojure.test :refer :all]))\n(use '[app.some-macros]",
        "(:require [clojure.test :refer :all]))\n(clojure.core/use '[app.some-macros :exclude [x]]",
        "(:require [clojure.test :refer :all]))\n(require '[app.some-macros :refer :all]",
    ],
)
def test_reference_to_all_of_a_first_party_namespace(clause: str) -> None:
    assert _needs(f"(ns app.a {clause})\n")


@pytest.mark.parametrize(
    "clause",
    [
        "(:require [app.some-macros :as m] [clojure.test :refer :all])",
        "(:require [app.some-macros :refer [m]])",
        "(:use clojure.test)",
        # clj-kondo looks for the names of a `.clj` file only.
        "(:require [app.portable :refer :all])",
        '"To (use app.some-macros) is not to say it."',
        "(:require [app.some-macros :as m]))\n;; (use 'app.some-macros)\n(m/f \\( :all",
        "(:require [app.some-macros :as m]))\n(m/f {:status :all} (m/use 1)",
        "(:require [app.some-macros :as m] [clojure.test :refer [is] #_all] [clojure.set :refer :all])",
    ],
)
def test_no_reference_to_all_of_a_first_party_namespace(clause: str) -> None:
    assert not _needs(f"(ns app.a {clause})\n")


@pytest.mark.parametrize(
    "declaration",
    [
        '(ns ^{:doc "With a } in it"} app.some-macros)\n',
        '(ns #^{:author "me"} app.some-macros)\n',
        "(in-ns 'app.some-macros)\n",
        "",
    ],
)
def test_reference_to_all_of_a_namespace_however_that_is_declared(declaration: str) -> None:
    sources = [("src/app/some_macros.clj", declaration.encode()), ("src/app/a.clj", b"(ns app.a (:use app.some-macros))")]
    assert needs_the_analysis_of_others(sources, [])


def test_reference_to_all_of_a_namespace_in_a_file_with_another_name() -> None:
    sources = [("src/scripts/x.clj", b"(ns app.some-macros)"), ("src/app/a.clj", b"(ns app.a (:use app.some-macros))")]
    assert needs_the_analysis_of_others(sources, [])


_CONFIG = "{:hooks {:analyze-call {lib.exports/export-all hooks.my-exports/export-all}}}\n"
_USES_HOOK = "(ns app.a (:require [lib.exports :as e]))\n(e/export-all app.b)\n"
_ASKS_AND_DEFINES = """(ns hooks.my-exports (:require [clj-kondo.hooks-api :as api]))
(defn export-all [{:keys [node]}]
  (let [names (keys (:clj (api/ns-analysis (api/sexpr (second (:children node))))))]
    {:node (api/list-node (list* (api/token-node 'do)
                                 (map #(api/list-node [(api/token-node 'def) (api/token-node %) (api/token-node nil)]) names)))}))
"""


@pytest.mark.parametrize(
    "hooks",
    [
        _ASKS_AND_DEFINES,
        "(ns hooks.my-exports)\n(defmacro export-all [n]\n  `(do ~@(for [v (keys (api/ns-analysis n))] `(def ~v nil))))\n",
        "(ns hooks.my-exports)\n(defn names-of [n] (keys (api/ns-analysis n)))\n"
        "(defmacro export-all [n]\n  `(do ~@(for [v (names-of n)] `(declare ~v))))\n",
        "(ns hooks.my-exports)\n(defn define [v] (list 'def v))\n(defn export-all [n]\n  (map define (keys (api/ns-analysis n))))\n",
        # Three functions, of which the hook does neither itself.
        "(ns hooks.my-exports)\n(defn define [v] (list 'def v))\n(defn names-of [n] (keys (api/ns-analysis n)))\n"
        "(defn export-all [n]\n  (map define (names-of n)))\n",
        "(ns hooks.my-exports)\n(defn ^:private names-of [n] (keys (api/ns-analysis n)))\n"
        "(defn export-all [n]\n  (map #(list 'def %) (names-of n)))\n",
        '(ns hooks.my-exports)\n(defn ^{:doc "x" :private true} names-of "Names." [n] (keys (api/ns-analysis n)))\n'
        "(def define (partial list 'defrecord))\n(def export-all (comp define names-of))\n",
        "(ns hooks.my-exports)\n(let [names-of #(keys (api/ns-analysis %))]\n"
        "  (defn export-all [n]\n    (map #(list `declare %) (names-of n))))\n",
        "(ns hooks.my-exports)\n(defn export-all [n]\n"
        '  (api/parse-string (str "(do (def " (first (keys (api/ns-analysis n))) " nil))")))\n',
        "(ns hooks.my-exports)\n(defn export-all [n]\n  (map #(list 'app.macros/defthing %) (keys (api/ns-analysis n))))\n",
        "(ns hooks.my-exports)\n(defn export-all [n]\n  `(potemkin/import-vars [~n ~@(keys (api/ns-analysis n))]))\n",
        "(ns hooks.my-exports)\n(defn export-all [n]\n  (map #(list (quote def) %) (keys (api/ns-analysis n))))\n",
        '(ns hooks.my-exports)\n(defn export-all [n]\n  (map #(list (symbol "def") %) (keys (api/ns-analysis n))))\n',
        "(ns hooks.my-exports)\n(defn export-all [n]\n  (map #(list 'exported %) (keys (api/ns-analysis n))))\n",
        "(ns hooks.my-exports)\n(defn export-all [n]\n  (map #(map api/token-node (concat '[def] [%])) (keys (api/ns-analysis n))))\n",
        "(ns hooks.my-exports)\n(defn export-all [n]\n  (map #(list (get '{:public def} :public) %) (keys (api/ns-analysis n))))\n",
        "(ns hooks.my-exports)\n(defn export-all [n]\n  (map #(list (second '(do def)) %) (keys (api/ns-analysis n))))\n",
        '(ns hooks.my-exports)\n(defn export-all [n]\n  (map #(list #_"the name" (do \'def) %) (keys (api/ns-analysis n))))\n',
        '(ns hooks.my-exports)\n(defn ^"[Ljava.lang.Object;" names-of [n] (keys (api/ns-analysis n)))\n'
        "(defn export-all [n]\n  (map #(list 'def %) (names-of n)))\n",
        # A map that holds a vector comes before the name.
        "(ns hooks.my-exports)\n(defn ^{:clj-kondo/ignore [:unused-binding]} names-of [n] (keys (api/ns-analysis n)))\n"
        "(defn export-all [n]\n  (map #(list 'def %) (names-of n)))\n",
        "(ns hooks.my-exports)\n(defn #_{:clj-kondo/ignore [:unused-binding]} names-of [n] (keys (api/ns-analysis n)))\n"
        "(defn export-all [n]\n  (map #(list 'def %) (names-of n)))\n",
    ],
)
def test_hook_that_defines_what_another_namespace_defines(hooks: str) -> None:
    config = {".clj-kondo/config.edn": _CONFIG, ".clj-kondo/hooks/my_exports.clj": hooks}
    assert _needs(_USES_HOOK, config)
    assert not _needs("(ns app.a)\n", config)


def test_hook_on_what_every_file_uses() -> None:
    config = {
        ".clj-kondo/config.edn": "{:hooks {:analyze-call {clojure.core/load hooks.my-exports/export-all}}}\n",
        ".clj-kondo/hooks/my_exports.clj": _ASKS_AND_DEFINES,
    }
    assert _needs("(ns app.a)\n", config)


@pytest.mark.parametrize("required", ["(:require [hooks.helpers :as h])", "(:require (hooks [helpers :as h]))", "(:use hooks.helpers)"])
def test_hook_that_defines_with_the_help_of_other_files(required: str) -> None:
    config = {
        ".clj-kondo/config.edn": _CONFIG,
        ".clj-kondo/hooks/my_exports.clj": f"(ns hooks.my-exports {required})\n(defn export-all [n] (map h/define (h/names-of n)))\n",
        ".clj-kondo/hooks/helpers.clj": (
            "(ns hooks.helpers (:require [hooks.more :as more]))\n(defn define [v] (list 'def v))\n(defn names-of [n] (more/keys-of n))\n"
        ),
        ".clj-kondo/hooks/more.clj": "(ns hooks.more)\n(defn keys-of [n] (keys (api/ns-analysis n)))\n",
    }
    assert _needs(_USES_HOOK, config)


def test_hook_on_a_macro_of_a_group_of_namespaces() -> None:
    config = {
        ".clj-kondo/config.edn": '{:ns-groups [{:pattern "lib.*" :name exporting}]\n'
        " :hooks {:analyze-call {exporting/export-all hooks.my-exports/export-all}}}\n",
        ".clj-kondo/hooks/my_exports.clj": _ASKS_AND_DEFINES,
    }
    assert _needs(_USES_HOOK, config)


def test_hook_that_a_macro_configures() -> None:
    source = (
        "(ns app.a)\n(defmacro export-all\n"
        "  {:clj-kondo/config '{:hooks {:analyze-call {app.a/export-all hooks.my-exports/export-all}}}} [n])\n"
    )
    assert _needs(source, {".clj-kondo/hooks/my_exports.clj": _ASKS_AND_DEFINES})


def test_hook_that_is_written_out_in_the_configuration() -> None:
    config = '{:hooks {:analyze-call {lib.exports/export-all "(fn [n] (list (quote def) (ns-analysis n)))"}}}\n'
    assert _needs(_USES_HOOK, {".clj-kondo/config.edn": config})


@pytest.mark.parametrize(
    "config",
    [
        "{:hooks {:analyze-call {lib.exports/export-all ; ours\n                         hooks.my-exports/export-all}}}\n",
        "{:hooks {:analyze-call #:lib.exports{export-all hooks.my-exports/export-all}}}\n",
    ],
)
def test_other_ways_to_configure_a_hook(config: str) -> None:
    assert _needs(_USES_HOOK, {".clj-kondo/config.edn": config, ".clj-kondo/hooks/my_exports.clj": _ASKS_AND_DEFINES})


def test_hook_on_a_macro_that_is_required_with_a_prefix_list() -> None:
    config = {".clj-kondo/config.edn": _CONFIG, ".clj-kondo/hooks/my_exports.clj": _ASKS_AND_DEFINES}
    assert _needs("(ns app.a (:require (lib [exports :as e])))\n(e/export-all app.b)\n", config)


def test_hook_that_defines_with_a_name_that_another_file_with_hooks_has() -> None:
    config = {
        ".clj-kondo/config.edn": _CONFIG,
        ".clj-kondo/hooks/my_exports.clj": _ASKS_AND_DEFINES.replace("'def)", "'app.macros/defthing)"),
        ".clj-kondo/hooks/macros.clj": "(ns hooks.macros)\n(defn defthing [n] n)\n",
    }
    assert _needs(_USES_HOOK, config)


def test_much_data_with_the_keyword_all() -> None:
    """A second is ample. It took minutes when each `:all` had the file read again from there."""
    source = "(ns app.a (:require [app.some-macros :as m]))\n(def data [" + "{:id 1 :scope :all :nested [{:refer 1}]}\n" * 20_000 + "])\n"
    before = time.process_time()
    assert not _needs(source)
    assert time.process_time() - before < 5


def test_hook_whose_helpers_file_has_one_that_defines() -> None:
    """Every hook requires the file, and the one that asks does not call what defines something there."""
    config = {
        ".clj-kondo/config.edn": _CONFIG,
        ".clj-kondo/hooks/my_exports.clj": "(ns hooks.my-exports (:require [hooks.common :as common]))\n"
        "(defn- defn-arity? [v] (:arity v))\n"
        "(defn export-all [n] (when (defn-arity? (common/analysis n)) (common/report n)))\n"
        '(comment (list \'def (api/parse-string "(def x)")))\n',
        ".clj-kondo/hooks/common.clj": "(ns hooks.common)\n"
        "(defn analysis [n] (api/ns-analysis n))\n(defn report [n] (api/reg-finding! n))\n"
        "(defmacro traced [n & tail]\n  `(def ~n (fn ~@tail)))\n",
    }
    assert not _needs(_USES_HOOK, config)


def test_hook_that_only_reports() -> None:
    """One function asks for the analysis of a namespace. Another makes a definition, and does not ask."""
    hooks = """(ns hooks.my-exports (:require [clj-kondo.hooks-api :as api]))
;; Not a word about (def x) here.
(defn export-all [{:keys [node]}]
  "As for a (defn) of `api/ns-analysis`."
  (when-not (:clj (api/ns-analysis (api/sexpr (second (:children node)))))
    (api/reg-finding! {:message "no such namespace"})))
(defmacro traced [n & tail]
  `(do (defn f# ~@tail) (def ~n f#)))
"""
    assert not _needs(_USES_HOOK, {".clj-kondo/config.edn": _CONFIG, ".clj-kondo/hooks/my_exports.clj": hooks})
