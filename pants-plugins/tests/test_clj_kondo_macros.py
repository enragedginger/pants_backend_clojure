"""Tests of the decision whether clj-kondo has to analyse first-party code twice."""

from __future__ import annotations

import time

import pytest
from pants_backend_clojure.clj_kondo_macros import may_configure_macros, needs_two_passes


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


def _needs(source: str, config: dict[str, str] | None = None, more: dict[str, str] | None = None, *, check_hooks: bool = True) -> bool:
    sources = {
        "src/app/some_macros.clj": "(ns app.some-macros)\n",
        "src/app/portable.cljc": "(ns app.portable)\n",
        "src/app/a.clj": source,
        **(more or {}),
    }
    return needs_two_passes(
        [(path, content.encode()) for path, content in sources.items()],
        [(path, content.encode()) for path, content in (config or {}).items()],
        check_hooks=check_hooks,
    )


@pytest.mark.parametrize(
    "clause",
    [
        "(:require [app.some-macros :refer :all])",
        "(:require [clojure.string :as str]\n            [app.some-macros :as m :refer :all])",
        "(:require (app [some-macros :refer :all]))",
        "(:use app.some-macros)",
        "[:use app.some-macros]",
        "(:use [clojure.set :only (union)] [app.some-macros])",
        "(:require [app.some-macros :exclude [other] :refer :all])",
        "(:require [app.some-macros ; ours (all of them)\n            :refer :all])",
        "(:require [app.some-macros :refer ; all\n            :all])",
        "(:require [app.some-macros :refer, :all])",
        "(:require [app.some-macros :refer #_[x] ^:y :all])",
        '(:require [app.some-macros :refer #_"x" :all])',
        "(:require [app.some-macros :refer #_ #_ [a] [b] :all])",
        "(:require [app.some-macros :refer #_'[a] :all])",
        "(:require [app.some-macros :refer #_#{a} :all])",
        "(:require [app.some-macros :refer #_^:x y :all])",
        "(:require [app.some-macros :refer #_\\newline :all])",
        "(:require [^:ours app.some-macros :refer :all])",
        "(:require #?(:clj [app.some-macros :refer :all]))",
        "(:require [app.some-macros :refer #?(:clj :all)])",
        "(:require [app.some-macros #?@(:clj [:refer :all])])",
        "(:use [clojure.test] ; :-)\n        [app.some-macros])",
        "(:use (app some-macros))",
        "(:use[clojure.test] [app.some-macros])",
        "(:require [clojure.test :refer :all]))\n(use '[app.some-macros]",
        "(:require [clojure.test :refer :all]))\n(clojure.core/use 'app.some-macros",
        "(:require [clojure.core :as c]))\n(c/use 'app.some-macros",
        "(:require [clojure.test :refer :all]))\n(-> 'app.some-macros use",
        "(:require [clojure.test :refer :all]))\n(doto 'app.some-macros (println) use",
        "(:require #_ [clojure.test :refer :all] [clojure.set :as s] [app.some-macros :refer :all])",
        "(:require [clojure.test :refer :all]))\n(require '[app.some-macros :refer :all]",
        # Not a first-party namespace as far as one can see, but not one of Clojure either.
        "(:require [macros :refer :all])",
        "(:require [midje.sweet :refer :all])",
    ],
)
def test_reference_to_all_of_a_namespace(clause: str) -> None:
    assert _needs(f"(ns app.a {clause})\n")
    assert _needs(f"(ns app.a {clause})\n", check_hooks=False)


@pytest.mark.parametrize(
    "clause",
    [
        "(:require [app.some-macros :as m] [clojure.test :refer :all])",
        "(:require [clojure.test :as t :refer :all]\n            [clojure.core.async :refer :all])",
        "(:require [app.some-macros :refer [m]])",
        "(:use clojure.test)",
        "(:use [clojure.test])",
        '"To (use app.some-macros) is not to say it."',
        "(:require [app.some-macros :as m]))\n;; (use 'app.some-macros)\n(m/f \\( :all",
        "(:require [app.some-macros :as m]))\n(m/f {:status :all, :use 1} m/used :user",
        "(:require [app.some-macros :as m]))\n(defn f [{:keys [use]}]\n  (->> (m/f use ::m/use) (contains? #{1} use)",
        "(:require [app.some-macros :as m] [clojure.test :refer [is] #_all] [clojure.set :refer :all])",
    ],
)
def test_no_reference_to_all_of_a_first_party_namespace(clause: str) -> None:
    assert not _needs(f"(ns app.a {clause})\n")


def test_script_with_a_quote_in_its_first_line() -> None:
    assert _needs('#!/usr/bin/env -S "clojure -M\n(ns app.a (:require [app.some-macros :refer :all]))\n')


def test_portable_file_that_refers_to_all() -> None:
    """clj-kondo looks up the names for a `.clj` file only."""
    assert not _needs("(ns app.a)\n", more={"src/app/b.cljc": "(ns app.b (:require [app.some-macros :refer :all]))\n"})


def test_first_party_namespace_that_is_named_like_one_of_clojure() -> None:
    source = "(ns app.a (:require [clojure.my-test :refer :all]))\n"
    assert not _needs(source)
    assert _needs(source, more={"src/clojure/my_test.clj": ""})
    assert _needs(source, more={"src/extras.clj": "(ns clojure.my-test)\n"})
    assert _needs(source, more={"src/extras.clj": '(ns ^{:doc "d"} clojure.my-test)\n'})
    assert _needs(source, more={"src/extras.clj": "(ns ; ours\n  clojure.my-test)\n"})


@pytest.mark.parametrize("start", ['(ns ^{:doc "x" :a {:b 1}} macros)', "(ns ; ours\n  macros)"])
def test_namespace_of_one_segment_however_that_is_declared(start: str) -> None:
    assert _needs("(ns uses (:require [clojure.test :refer :all] [macros :refer :all]))\n", more={"src/macros.clj": start})


@pytest.mark.parametrize("check_hooks", [True, False])
def test_macro_that_is_read_as_use(check_hooks: bool) -> None:
    metadata = "(ns app.a)\n(defmacro all-of {:clj-kondo/lint-as 'clojure.core/use} [n])\n"
    assert _needs(metadata, check_hooks=check_hooks)
    config = {".clj-kondo/config.edn": "{:lint-as {app.api/all-of clojure.core/use}}\n"}
    assert _needs("(ns app.a)\n", config, check_hooks=check_hooks)


_CONFIG = "{:hooks {:analyze-call {lib.exports/export-all hooks.my-exports/export-all}}}\n"
_ASKS = "(ns hooks.my-exports)\n(defn export-all [n]\n  {:node (when (api/ns-analysis n) n)})\n"


@pytest.mark.parametrize(
    "hooks",
    [
        {"my_exports.clj": _ASKS},
        {"my_exports.clj_kondo": _ASKS},
        {"my_exports.clj": _ASKS, "my_exports.md": "What the hook does.\n"},
        # In another file, whatever its `ns` form looks like.
        {
            "my_exports.clj": "(ns hooks.my-exports (:require [hooks.helpers :as h]))\n(defn export-all [n] (h/export n))\n",
            "helpers.clj": '(ns ^{:author "me" :a {:b 1}} hooks.helpers)\n(defn export [n] (api/ns-analysis n))\n',
        },
        # A hook that generates a reference to all of a namespace.
        {"my_exports.clj": "(ns hooks.my-exports)\n(defmacro export-all [n]\n  `(require '[~n :refer :all]))\n"},
        {"my_exports.clj": "(ns hooks.my-exports)\n(defn export-all [n]\n  [:refer (api/keyword-node :all)])\n"},
        {"my_exports.clj": "(ns hooks.my-exports)\n(defn export-all [n]\n  (list 'use n))\n"},
        {"my_exports.clj": '(ns hooks.my-exports)\n(defn export-all [n]\n  (list (symbol "use") n))\n'},
        {"my_exports.clj": '(ns hooks.my-exports)\n(defn export-all [n]\n  (api/parse-string (str "(use \'" n ")")))\n'},
        {"my_exports.clj": '(ns hooks.my-exports)\n(defn export-all [n]\n  (api/parse-string (str "(require \'[" n " :refer :all])")))\n'},
    ],
)
def test_hook_that_may_depend_on_another_namespace(hooks: dict[str, str]) -> None:
    config = {".clj-kondo/config.edn": _CONFIG, **{f".clj-kondo/hooks/{name}": content for name, content in hooks.items()}}
    # Whether a source file names the macro makes no difference: another hook can generate the call.
    assert _needs("(ns app.a)\n", config)
    assert not _needs("(ns app.a)\n", config, check_hooks=False)


@pytest.mark.parametrize(
    "hook", ["(fn [n] (list (quote def) (ns-analysis n)))", "(fn [n] (list (quote require) [n :refer :all]))", "(use 'lib.hooks) identity"]
)
def test_hook_that_is_written_as_a_string(hook: str) -> None:
    config = f'{{:hooks {{:analyze-call {{lib.exports/export-all "{hook}"}}}}}}'
    assert _needs("(ns app.a)\n", {".clj-kondo/config.edn": config})
    assert _needs(f"(ns app.a)\n(defmacro export-all {{:clj-kondo/config '{config}}} [n])\n")


def test_macro_that_clj_kondo_expands() -> None:
    assert _needs("(ns app.a)\n(defmacro m {:clj-kondo/macroexpand-hook true} [n])\n")


def test_hook_that_does_not_depend_on_another_namespace() -> None:
    hooks = """;; For the terms of use, see LICENSE.
(ns hooks.my-exports
  "Hooks to use for exports."
  (:require [clj-kondo.hooks-api :as api] [clojure.test :refer :all]))
(defn export-all [{:keys [node]}]
  "Reports all uses."
  (api/reg-finding! {:message "It is better to use defn"}))
(use-fixtures :each identity)
"""
    config = {".clj-kondo/config.edn": '{:linters {:x {:message "of use"}}}', ".clj-kondo/hooks/my_exports.clj": hooks}
    assert not _needs("(ns app.a)\n", config)


@pytest.mark.parametrize("data", ["{:id 1 :scope :all :nested [{:refer 1}]}\n", "foo use bar\n"])
def test_large_file_is_read_quickly(data: str) -> None:
    source = "(ns app.a (:require [app.some-macros :as m]))\n(def data [" + data * 20_000 + "])\n"
    before = time.process_time()
    assert not _needs(source)
    assert time.process_time() - before < 5
