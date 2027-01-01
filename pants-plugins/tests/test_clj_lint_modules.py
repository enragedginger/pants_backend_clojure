"""Tests for linting where modules of a repository have a clj-kondo configuration of their own."""

from __future__ import annotations

from textwrap import dedent

import pytest
from pants.testutil.rule_runner import RuleRunner
from tests.clojure_test_fixtures import EMPTY_LOCKFILE, local_jar_artifacts
from tests.test_clj_lint_analysis import _rule_runner, findings, lint


@pytest.fixture
def rule_runner() -> RuleRunner:
    """Sees every `.clj-kondo` directory of the repository, which Pants would ignore by default."""
    return _rule_runner(bootstrap_args=("--pants-ignore=+['!.clj-kondo/']",))


def write(rule_runner: RuleRunner, files: dict[str, str]) -> list[str]:
    """Write the files, and a target for each directory with Clojure files. Returns the Clojure files."""
    clojure = [path for path in files if path.endswith((".clj", ".cljc")) and "/hooks/" not in path]
    targets = {f"{path.rpartition('/')[0]}/BUILD": "clojure_sources(name='src')\n" for path in clojure}
    rule_runner.write_files({"3rdparty/jvm/default.lock": EMPTY_LOCKFILE, **targets, **files})
    return clojure


def _unused_binding(level: str) -> str:
    return f"{{:linters {{:unused-binding {{:level :{level}}}}}}}\n"


# The root and two modules, one inside the other, each with another level for the same finding. The
# directory in `c` is there by accident.
_LEVELS = {
    ".clj-kondo/config.edn": _unused_binding("error"),
    "a/.clj-kondo/config.edn": _unused_binding("off"),
    "a/b/.clj-kondo/config.edn": "{}\n",  # A warning is what clj-kondo gives by default.
    "c/.clj-kondo/.lock": "",
    **{
        f"{module}/src/{module.replace('/', '')}.clj": f"(ns {module.replace('/', '')})\n\n(let [x 1] 2)\n"
        for module in ("a", "a/b", "c", "d")
    },
}


def test_nearest_configuration_is_used(rule_runner: RuleRunner) -> None:
    files = write(rule_runner, _LEVELS)

    assert findings(lint(rule_runner, files)) == [
        "a/b/src/ab.clj:3:7: warning: unused binding x",
        "c/src/c.clj:3:7: error: unused binding x",
        "d/src/d.clj:3:7: error: unused binding x",
    ]
    # Alone, a file gets the same findings.
    assert findings(lint(rule_runner, ["a/b/src/ab.clj"])) == ["a/b/src/ab.clj:3:7: warning: unused binding x"]


@pytest.mark.parametrize("option", ["--no-clj-kondo-nearest-config", "--clj-kondo-args=--config-dir .clj-kondo"])
def test_configuration_of_the_root_for_all_files(rule_runner: RuleRunner, option: str) -> None:
    files = write(rule_runner, _LEVELS)

    found = findings(lint(rule_runner, files, options=(option,)))

    assert found == [f"{path}:3:7: error: unused binding x" for path in sorted(files)]


def test_configurations_of_modules_that_pants_does_not_see() -> None:
    rule_runner = _rule_runner(bootstrap_args=("--pants-ignore=+['!/.clj-kondo/']",))
    files = write(rule_runner, _LEVELS)

    assert findings(lint(rule_runner, files)) == [f"{path}:3:7: error: unused binding x" for path in sorted(files)]


def test_modules_without_a_configuration_at_the_root(rule_runner: RuleRunner) -> None:
    files = write(rule_runner, {path: content for path, content in _LEVELS.items() if path != ".clj-kondo/config.edn"})

    found = findings(lint(rule_runner, files))

    assert found == [f"{path}:3:7: warning: unused binding x" for path in ("a/b/src/ab.clj", "c/src/c.clj", "d/src/d.clj")]


def test_module_whose_macros_are_configured_by_its_own_configuration(rule_runner: RuleRunner) -> None:
    """Another module that uses what they define does not need that configuration.

    `defone` is configured by `:lint-as`, `deftwo` by a hook, and `defthree` in the metadata of the macro.
    """
    files = write(
        rule_runner,
        {
            "one/.clj-kondo/config.edn": "{:lint-as {one.macros/defone clojure.core/def}\n"
            ' :config-paths ["../exported" "../../missing/.clj-kondo"]}\n',
            "one/exported/config.edn": "{:hooks {:analyze-call {one.macros/deftwo hooks.two/deftwo}}}\n",
            "one/exported/hooks/two.clj_kondo": "(ns hooks.two (:require [clj-kondo.hooks-api :as api]))\n"
            "(defn deftwo [{:keys [node]}]\n"
            "  {:node (api/list-node (list* (api/token-node 'def) (rest (:children node))))})\n",
            "one/src/one/macros.clj": dedent(
                """\
                (ns one.macros)

                (defmacro defone [n v] `(def ~n ~v))
                (defmacro deftwo [n v] `(def ~n ~v))
                (defmacro defthree {:clj-kondo/lint-as 'clojure.core/def} [n v] `(def ~n ~v))
                """
            ),
            "one/src/one/vars.clj": "(ns one.vars\n  (:require [one.macros :as m]))\n\n(m/defone a 1)\n(m/deftwo b 2)\n(m/defthree c 3)\n",
            "two/.clj-kondo/config.edn": "{}\n",
            "two/src/two.clj": "(ns two\n  (:require [one.macros :as m] [one.vars :as v]))\n\n"
            "(m/defthree d [v/a v/b v/c])\n\n[d v/missing]\n",
        },
    )

    assert findings(lint(rule_runner, files, one_batch_per_file=True)) == ["two/src/two.clj:6:4: warning: Unresolved var: v/missing"]


def test_configuration_that_a_library_ships_reaches_a_module(rule_runner: RuleRunner) -> None:
    """Unless the module has some for that library, which then counts for it and for no other module."""
    config = "{{:lint-as {{lib.macros/defthing {}}}}}\n"
    library = {
        "lib/macros.clj": "(ns lib.macros)\n\n(defmacro defthing [n v] `(def ~n ~v))\n",
        "clj-kondo.exports/org/lib/config.edn": config.format("clojure.core/def"),
    }
    source = "(ns {0}\n  (:require [lib.macros :as m]))\n\n(m/defthing x 1)\n\nx\n"
    files = write(
        rule_runner,
        {
            "one/.clj-kondo/config.edn": "{}\n",
            "one/src/one.clj": source.format("one"),
            "two/.clj-kondo/config.edn": "{}\n",
            "two/.clj-kondo/imports/org/lib/config.edn": config.format("clojure.core/comment"),
            "two/src/two.clj": source.format("two"),
        },
    )
    rule_runner.write_files(local_jar_artifacts({"lib": library}))

    found = findings(lint(rule_runner, files))

    assert [finding for finding in found if "Unresolved symbol" in finding] == ["two/src/two.clj:4:13: error: Unresolved symbol: x"]


@pytest.mark.parametrize("directory", ["", "one/"])
@pytest.mark.parametrize("config", ["", "; Nothing yet.\n"])
def test_configuration_of_a_library_beside_an_empty_one(rule_runner: RuleRunner, directory: str, config: str) -> None:
    files = write(
        rule_runner,
        {
            f"{directory}.clj-kondo/config.edn": config,
            f"{directory}.clj-kondo/imports/org/lib/config.edn": "{:lint-as {one.macros/defthing clojure.core/def}}\n",
            "one/src/one/macros.clj": "(ns one.macros)\n\n(defmacro defthing [n v] `(def ~n ~v))\n",
            "one/src/one/vars.clj": "(ns one.vars\n  (:require [one.macros :as m]))\n\n(m/defthing x 1)\n(def y 2)\n",
            "one/src/one/uses.clj": "(ns one.uses\n  (:require [one.vars :as v]))\n\n[v/x v/y v/z]\n",
            "two/.clj-kondo/config.edn": "{}\n",
            "two/src/two.clj": "(ns two)\n",
        },
    )

    assert findings(lint(rule_runner, files, one_batch_per_file=True)) == ["one/src/one/uses.clj:4:10: warning: Unresolved var: v/z"]


@pytest.mark.parametrize(
    "config", ["{:linters {:type-mismatch {:level :off}}}", "{:ignore true}", "{:auto-load-configs false}", "{:skip-comments true}"]
)
@pytest.mark.parametrize("options", [(), ("--clj-kondo-single-analysis-pass",)])
def test_settings_that_make_clj_kondo_see_less(
    rule_runner: RuleRunner, config: str, options: tuple[str, ...], caplog: pytest.LogCaptureFixture
) -> None:
    """They count for the module that has them, and do not change what is known about the others."""
    files = write(
        rule_runner,
        {
            "one/src/one/macros.clj": "(ns one.macros)\n\n(defmacro defthing {:clj-kondo/lint-as 'clojure.core/def} [n v] `(def ~n ~v))\n",
            "one/src/one/vars.clj": "(ns one.vars\n  (:require [one.macros :as m]))\n\n(m/defthing x 1)\n\n"
            '(defn f [y] (if y (str y) "b"))\n\n(comment (def z 1))\n',
            "two/src/two.clj": "(ns two\n  (:require [one.vars :as v]))\n\n(inc (v/f v/x))\n\n[v/z]\n",
            "three/.clj-kondo/config.edn": f"{config}\n",
            "three/src/three.clj": "(ns three)\n",
        },
    )

    found = findings(lint(rule_runner, files, options=options, one_batch_per_file=True))

    assert found == ["two/src/two.clj:4:6: error: Expected: number, received: string."]
    assert "single_analysis_pass" not in caplog.text


def test_type_that_is_known_from_another_module(rule_runner: RuleRunner) -> None:
    """What `f` returns is what `g` returns. clj-kondo finds that out only if it analyses both in one run."""
    files = write(
        rule_runner,
        {
            "one/.clj-kondo/config.edn": "{}\n",
            "one/src/one.clj": '(ns one)\n\n(defn g [] "text")\n',
            "two/.clj-kondo/config.edn": "{}\n",
            "two/src/two.clj": "(ns two\n  (:require [one :as o]))\n\n(defn f [] (o/g))\n",
            "three/src/three.clj": "(ns three\n  (:require [two :as t]))\n\n(inc (t/f))\n",
        },
    )

    assert findings(lint(rule_runner, files)) == ["three/src/three.clj:4:6: error: Expected: number, received: string."]


def test_file_patterns_of_a_module(rule_runner: RuleRunner) -> None:
    """They are written for paths from the module, and apply to its own files only.

    `gen` is not read at all. So nothing is known about it, and a var that it lacks is no finding.
    """
    source = "(ns {0})\n\n(let [x 1] 2)\n\n(def known 1)\n"
    files = write(
        rule_runner,
        {
            "one/.clj-kondo/config.edn": '{:exclude-files "^src/gen"\n :output {:exclude-files ["^src/quiet"]}}\n',
            "one/src/gen.clj": source.format("gen"),
            "one/src/quiet.clj": source.format("quiet"),
            "one/src/other.clj": "(ns other\n  (:require [gen] [quiet]))\n\n[gen/missing quiet/missing]\n",
            "two/src/gen2.clj": source.format("gen2"),
            "two/src/quiet2.clj": source.format("quiet2"),
        },
    )

    assert findings(lint(rule_runner, files)) == [
        "one/src/other.clj:4:14: warning: Unresolved var: quiet/missing",
        "two/src/gen2.clj:3:7: warning: unused binding x",
        "two/src/quiet2.clj:3:7: warning: unused binding x",
    ]


def test_pattern_for_a_file_with_a_question_mark_in_its_name(rule_runner: RuleRunner) -> None:
    unused_binding = "(ns {})\n\n(let [x 1] 2)\n"
    write(
        rule_runner,
        {
            ".clj-kondo/config.edn": "{}\n",
            "a/.clj-kondo/config.edn": r'{:exclude-files "^valid\\?[.]clj$"}',
            "a/valid?.clj": unused_binding.format("valid?"),
            "a/other?.clj": unused_binding.format("other?"),
        },
    )

    # As Pants writes the names of these files in the targets that it makes for them.
    assert findings(lint(rule_runner, ["a/valid[?].clj", "a/other[?].clj"])) == ["a/other?.clj:3:7: warning: unused binding x"]


def test_only_some_files_of_a_module(rule_runner: RuleRunner) -> None:
    """From the root of the repository, no path would begin with `src/`, and nothing would be linted."""
    files = write(
        rule_runner,
        {
            "one/.clj-kondo/config.edn": '{:exclude-files "^(?!src/)"}\n',
            "one/src/one.clj": "(ns one)\n\n(let [x 1] 2)\n",
            "one/dev/two.clj": "(ns two)\n\n(let [x 1] 2)\n",
        },
    )

    assert findings(lint(rule_runner, files)) == ["one/src/one.clj:3:7: warning: unused binding x"]


@pytest.mark.parametrize("pattern", ["^old/", r"^\\Qold/\\E"])
def test_files_that_the_root_excludes(rule_runner: RuleRunner, pattern: str) -> None:
    """They are not analysed either: the namespace is then the one of the other file. Python cannot read the second pattern."""
    files = write(
        rule_runner,
        {
            ".clj-kondo/config.edn": f'{{:exclude-files "{pattern}"}}\n',
            "one/.clj-kondo/config.edn": "{}\n",
            "one/src/one.clj": "(ns one\n  (:require [real :as r]))\n\n(r/f 1 2)\n(r/f 1)\n",
            "lib/src/real.clj": "(ns real)\n\n(defn f [x y] [x y])\n",
            "old/src/real.clj": "(ns real)\n\n(defn f [x] x)\n\n(let [x 1] 2)\n",
        },
    )
    expected = ["one/src/one.clj:5:1: error: real/f is called with 1 arg but expects 2"]

    assert findings(lint(rule_runner, ["one/src/one.clj"])) == expected
    assert findings(lint(rule_runner, files)) == expected


def test_pattern_that_cannot_be_used(rule_runner: RuleRunner, caplog: pytest.LogCaptureFixture) -> None:
    """It is no harm to the other modules: a wrong call from one to another is still found."""
    files = write(
        rule_runner,
        {
            "one/.clj-kondo/config.edn": '{:exclude-files "*.clj"}\n',
            "one/src/one.clj": "(ns one)\n",
            "two/src/two.clj": "(ns two)\n\n(defn f [x] x)\n",
            "three/src/three.clj": "(ns three\n  (:require [two :as t]))\n\n(t/f 1 2)\n",
        },
    )

    found = findings(lint(rule_runner, [file for file in files if "one" not in file]))

    assert found == ["three/src/three.clj:4:1: error: two/f is called with 2 args but expects 1"]
    assert caplog.text.count("Pants cannot use a file pattern in one/.clj-kondo/config.edn") == 1


# A module that defines `a` with a macro, and one with a configuration of its own that uses `a`. The
# second is linted alone. That `a` exists is then known only from the analysis of all files.
_DEFINES = {
    "one/src/one/macros.clj": "(ns one.macros)\n\n(defmacro mkvar [n v] `(def ~n ~v))\n",
    "one/src/one/vars.clj": "(ns one.vars\n  (:require [one.macros :as m]))\n\n(def b 1)\n(m/mkvar a 1)\n",
    "two/.clj-kondo/config.edn": "{}\n",
    "two/src/two.clj": "(ns two\n  (:require [one.vars :as v]))\n\n[v/a v/b]\n",
}
_IS_DEF = "{:lint-as {one.macros/mkvar clojure.core/def}}\n"
_IS_COMMENT = "{:lint-as {one.macros/mkvar clojure.core/comment}}\n"
_CONFIGURED_IN_METADATA = _DEFINES["one/src/one/macros.clj"].replace("mkvar ", "mkvar {:clj-kondo/lint-as 'clojure.core/comment} ")


@pytest.mark.parametrize(
    ("configs", "is_known"),
    [
        pytest.param({"one/.clj-kondo/config.edn": _IS_DEF}, True, id="plain"),
        pytest.param({"one/.clj-kondo/config.edn": _IS_COMMENT}, False, id="read-as-comment"),
        pytest.param(
            {"one/.clj-kondo/config.edn": _IS_DEF, "one/src/one/macros.clj": _CONFIGURED_IN_METADATA},
            True,
            id="config-before-metadata",
        ),
        pytest.param(
            {".clj-kondo/config.edn": _IS_DEF, "one/src/one/macros.clj": _CONFIGURED_IN_METADATA},
            True,
            id="config-of-root-before-metadata",
        ),
        pytest.param(
            {
                "one/.clj-kondo/config.edn": _IS_DEF,
                "three/.clj-kondo/config.edn": "^:replace {:lint-as ^:replace {x/y clojure.core/def}}\n",
                "three/src/three.clj": "(ns three)\n",
            },
            True,
            id="replace-in-another-module",
        ),
        pytest.param(
            {
                ".clj-kondo/config.edn": _IS_COMMENT,
                "one/.clj-kondo/config.edn": "{}\n",
                "one/.clj-kondo/imports/org/lib/config.edn": _IS_DEF,
            },
            True,
            id="imports-of-a-module-after-the-root",
        ),
        pytest.param(
            {
                "one/.clj-kondo/config.edn": "{:auto-load-configs false}\n",
                "one/.clj-kondo/imports/org/lib/config.edn": _IS_DEF,
            },
            False,
            id="imports-that-are-not-loaded",
        ),
        pytest.param({".clj-kondo/imports/org/lib/config.edn": _IS_COMMENT}, False, id="imports-without-a-config"),
    ],
)
def test_precedence_in_the_analysis_of_all_files(rule_runner: RuleRunner, configs: dict[str, str], is_known: bool) -> None:
    write(rule_runner, {**_DEFINES, **configs})

    found = findings(lint(rule_runner, ["two/src/two.clj"]))

    assert found == ([] if is_known else ["two/src/two.clj:4:2: warning: Unresolved var: v/a"])


def test_namespace_that_two_modules_have(rule_runner: RuleRunner) -> None:
    build = "(ns build)\n\n(defn {0} [] 1)\n\n({0})\n"
    files = write(
        rule_runner,
        {
            "one/.clj-kondo/config.edn": "{}\n",
            "one/build.clj": build.format("jar"),
            "two/.clj-kondo/config.edn": "{}\n",
            "two/build.clj": build.format("install"),
        },
    )

    assert findings(lint(rule_runner, files, one_batch_per_file=True)) == []


def test_module_that_names_the_configuration_of_another_directory(rule_runner: RuleRunner) -> None:
    """What a developer's own clj-kondo left there is not used."""
    files = write(
        rule_runner,
        {
            ".clj-kondo/config.edn": _unused_binding("error"),
            ".clj-kondo/inline-configs/one.clj/config.edn": _unused_binding("off"),
            ".clj-kondo/.cache/v1/clj/one.transit.json": "this is not a cache entry",
            "one/.clj-kondo/config.edn": '{:config-paths ["../../.clj-kondo"]}\n',
            "one/src/one.clj": "(ns one)\n\n(let [x 1] 2)\n",
        },
    )

    assert findings(lint(rule_runner, files)) == ["one/src/one.clj:3:7: error: unused binding x"]


@pytest.mark.parametrize("same", [True, False])
def test_hooks_of_two_modules_with_one_name(rule_runner: RuleRunner, caplog: pytest.LogCaptureFixture, same: bool) -> None:
    hook = "(ns hooks.core)\n\n(defn f [{:keys [node]}] {:node node})\n"
    files = write(
        rule_runner,
        {
            "one/.clj-kondo/config.edn": "{}\n",
            "one/.clj-kondo/hooks/core.clj": hook,
            "one/src/one.clj": "(ns one)\n",
            "two/.clj-kondo/config.edn": '{:config-paths ["../shared"]}\n',
            "two/shared/hooks/core.clj": hook if same else hook.replace("f ", "g "),
            "two/src/two.clj": "(ns two)\n",
        },
    )

    lint(rule_runner, files)

    message = "not the same content: one/.clj-kondo/hooks/core.clj, two/shared/hooks/core.clj"
    assert caplog.text.count(message) == (0 if same else 1)
