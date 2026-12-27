"""Tests of what is read off the text of sources and configuration before clj-kondo analyses them."""

from __future__ import annotations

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
        # With this clj-kondo does not see what the macros define, however often it is run.
        "(:require [app.some-macros]))\n(use 'app.some-macros",
    ],
)
def test_no_reference_to_all_of_a_first_party_namespace(clause: str) -> None:
    assert not _needs(f"(ns app.a {clause})\n")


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
