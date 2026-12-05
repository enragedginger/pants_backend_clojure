"""Tests for `overrides` on `clojure_sources` and `clojure_tests`.

A generator makes a target for each file, all with the generator's own field values.
`overrides` gives one file, or a few, values of their own: a test that needs longer, a
generated file that is not to be formatted.
"""

from __future__ import annotations

from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.target import Tags
from pants.jvm import jvm_common
from pants.jvm.target_types import JvmDependenciesField, JvmJdkField
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.goals.check import ClojureCheckFieldSet
from pants_backend_clojure.target_types import (
    CljfmtFieldSet,
    CljKondoFieldSet,
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestExtraEnvVarsField,
    ClojureTestsGeneratorTarget,
    ClojureTestTarget,
    ClojureTestTimeoutField,
    SkipCljfmtField,
    SkipCljKondoField,
    SkipClojureCheckField,
)
from pants_backend_clojure.target_types import rules as target_types_rules


@pytest.fixture
def rule_runner() -> RuleRunner:
    rule_runner = RuleRunner(
        target_types=[ClojureSourceTarget, ClojureSourcesGeneratorTarget, ClojureTestTarget, ClojureTestsGeneratorTarget],
        rules=[*target_types_rules(), *jvm_common.rules()],
    )
    rule_runner.set_options(["--jvm-resolves={'jvm-default': '3rdparty/jvm/default.lock'}", "--jvm-default-resolve=jvm-default"])
    return rule_runner


def _generated(rule_runner: RuleRunner, file_name: str):
    return rule_runner.get_target(Address("src/clj", target_name="lib", relative_file_path=file_name))


def test_override_skips_the_tools_for_one_file_and_not_for_its_sibling(rule_runner: RuleRunner) -> None:
    """The main use: one file of a `clojure_sources` that a tool should leave alone."""
    rule_runner.write_files(
        {
            "src/clj/BUILD": dedent(
                """\
                clojure_sources(
                    name="lib",
                    overrides={
                        "generated.clj": {"skip_cljfmt": True, "skip_clj_kondo": True, "skip_clojure_check": True},
                    },
                )
                """
            ),
            "src/clj/generated.clj": "",
            "src/clj/written.clj": "",
        }
    )

    generated, written = _generated(rule_runner, "generated.clj"), _generated(rule_runner, "written.clj")

    assert (generated[SkipCljfmtField].value, generated[SkipCljKondoField].value, generated[SkipClojureCheckField].value) == (
        True,
        True,
        True,
    )
    assert not CljfmtFieldSet.is_applicable(generated)
    assert not CljKondoFieldSet.is_applicable(generated)
    assert ClojureCheckFieldSet.opt_out(generated)

    assert (written[SkipCljfmtField].value, written[SkipCljKondoField].value, written[SkipClojureCheckField].value) == (False, False, False)
    assert CljfmtFieldSet.is_applicable(written)
    assert CljKondoFieldSet.is_applicable(written)
    assert not ClojureCheckFieldSet.opt_out(written)


def test_override_gives_one_test_file_its_own_timeout_and_environment(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            "src/clj/BUILD": dedent(
                """\
                clojure_tests(
                    name="lib",
                    timeout=60,
                    overrides={
                        "slow_test.clj": {"timeout": 600, "extra_env_vars": ["DATABASE_URL=jdbc:h2:mem:slow"]},
                    },
                )
                """
            ),
            "src/clj/slow_test.clj": "",
            "src/clj/quick_test.clj": "",
        }
    )

    slow, quick = _generated(rule_runner, "slow_test.clj"), _generated(rule_runner, "quick_test.clj")

    assert slow[ClojureTestTimeoutField].value == 600
    assert slow[ClojureTestExtraEnvVarsField].value == ("DATABASE_URL=jdbc:h2:mem:slow",)
    assert quick[ClojureTestTimeoutField].value == 60
    assert quick[ClojureTestExtraEnvVarsField].value is None


@pytest.mark.parametrize(
    ("generator", "first", "second"), [("clojure_sources", "a.clj", "b.clj"), ("clojure_tests", "a_test.clj", "b_test.clj")]
)
def test_override_for_several_files_at_once_and_of_dependencies_and_jdk(
    rule_runner: RuleRunner, generator: str, first: str, second: str
) -> None:
    """A key can be a tuple of files, and the fields a file target has can all be overridden."""
    rule_runner.write_files(
        {
            "src/clj/BUILD": dedent(
                f"""\
                {generator}(
                    name="lib",
                    overrides={{
                        ({first!r}, {second!r}): {{"jdk": "21", "dependencies": ["src/other:thing"], "tags": ["special"]}},
                    }},
                )
                """
            ),
            f"src/clj/{first}": "",
            f"src/clj/{second}": "",
        }
    )

    for file_name in (first, second):
        target = _generated(rule_runner, file_name)
        assert target[JvmJdkField].value == "21"
        assert target[JvmDependenciesField].value == ("src/other:thing",)
        assert target[Tags].value == ("special",)


@pytest.mark.parametrize(("generator", "file_name"), [("clojure_sources", "a.clj"), ("clojure_tests", "a_test.clj")])
def test_override_of_a_field_the_file_targets_do_not_have_is_refused(rule_runner: RuleRunner, generator: str, file_name: str) -> None:
    rule_runner.write_files(
        {
            "src/clj/BUILD": f'{generator}(name="lib", overrides={{{file_name!r}: {{"no_such_field": True}}}})\n',
            f"src/clj/{file_name}": "",
        }
    )

    with pytest.raises(ExecutionError) as raised:
        _generated(rule_runner, file_name)

    # Pants' usual error for a field a target does not have, naming the fields it does.
    assert "Unrecognized field `no_such_field=True`" in str(raised.value)
    assert "skip_cljfmt" in str(raised.value)


def test_override_for_a_file_the_generator_does_not_have_is_refused(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            "src/clj/BUILD": 'clojure_sources(name="lib", overrides={"missing.clj": {"skip_cljfmt": True}})\n',
            "src/clj/a.clj": "",
        }
    )

    with pytest.raises(ExecutionError) as raised:
        _generated(rule_runner, "a.clj")

    assert "missing.clj" in str(raised.value)
