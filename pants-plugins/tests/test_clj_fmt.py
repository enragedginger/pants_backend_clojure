from __future__ import annotations

from textwrap import dedent

import pytest
from pants.core.goals.fmt import FmtResult
from pants.core.util_rules.partitions import Partitions
from pants.core.util_rules.source_files import SourceFiles, SourceFilesRequest
from pants.engine.addresses import Address
from pants.engine.fs import Digest, DigestContents
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.process import ProcessExecutionFailure
from pants.engine.rules import QueryRule
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.goals.fmt import CljfmtRequest
from pants_backend_clojure.goals.fmt import rules as fmt_rules
from tests.clojure_test_fixtures import clojure_rule_runner, set_options


@pytest.fixture
def rule_runner() -> RuleRunner:
    return clojure_rule_runner(
        *fmt_rules(),
        QueryRule(Partitions, [CljfmtRequest.PartitionRequest]),
        QueryRule(FmtResult, [CljfmtRequest.Batch]),
        QueryRule(SourceFiles, [SourceFilesRequest]),
        QueryRule(DigestContents, [Digest]),
    )


def run_cljfmt(
    rule_runner: RuleRunner,
    targets: list[Address],
    *,
    extra_args: list[str] | None = None,
) -> FmtResult:
    set_options(
        rule_runner,
        [
            *(extra_args or []),
        ],
    )
    field_sets = [CljfmtRequest.field_set_type.create(rule_runner.get_target(address)) for address in targets]
    input_sources = rule_runner.request(
        SourceFiles,
        [SourceFilesRequest(field_set.sources for field_set in field_sets)],
    )
    fmt_result = rule_runner.request(
        FmtResult,
        [
            CljfmtRequest.Batch(
                "",
                tuple(field_sets),
                snapshot=input_sources.snapshot,
                partition_metadata=None,
            )
        ],
    )
    return fmt_result


def test_every_file_of_a_batch_is_formatted(rule_runner: RuleRunner) -> None:
    """Each to its own content. One that is formatted already is as it was, and so is an empty one."""
    formatted = {
        "app/core.clj": "(ns app.core)\n\n(defn foo [x]\n  (inc x))\n",
        "app/core_test.clj": "(ns app.core-test)\n\n(defn bar [y]\n  (inc y))\n",
        "app/done.clj": "(ns app.done)\n\n(defn add [x y]\n  (+ x y))\n",
        "app/empty.clj": "",
        "app/portable.cljc": "(ns app.portable)\n\n(defn baz [z]\n  (inc z))\n\n#?(:clj (defn f [] :jvm)\n   :cljs (defn f [] :js))\n",
    }
    before = {path: content.replace("  (inc ", "( inc ") for path, content in formatted.items()}
    rule_runner.write_files({"app/BUILD": "clojure_sources(name='src')\nclojure_tests(name='tests')\n", **before})
    targets = [
        *(Address("app", target_name="src", relative_file_path=name) for name in ("core.clj", "done.clj", "empty.clj", "portable.cljc")),
        Address("app", target_name="tests", relative_file_path="core_test.clj"),
    ]

    result = run_cljfmt(rule_runner, targets)

    assert result.did_change
    assert {file.path: file.content.decode() for file in rule_runner.request(DigestContents, [result.output.digest])} == formatted

    rule_runner.write_files(formatted)
    assert not run_cljfmt(rule_runner, targets).did_change


@pytest.mark.parametrize(("option", "partitions"), [("--cljfmt-skip", 0), ("--no-cljfmt-skip", 1)])
def test_cljfmt_skip_option_leaves_nothing_to_format(rule_runner: RuleRunner, option: str, partitions: int) -> None:
    """Pants makes the partitions for cljfmt, and makes none when `[cljfmt].skip` is set.

    What is this backend's own is having asked for that: the request says its partitions are
    Pants' to make, and names the subsystem whose `skip` option is the one consulted.
    """
    rule_runner.write_files({"BUILD": "clojure_source(name='example', source='example.clj')", "example.clj": "(ns example)\n"})
    set_options(rule_runner, [option])
    field_set = CljfmtRequest.field_set_type.create(rule_runner.get_target(Address("", target_name="example")))

    made = rule_runner.request(Partitions, [CljfmtRequest.PartitionRequest((field_set,))])

    assert len(list(made)) == partitions


# -----------------------------------------------------------------------------------------------
# cljfmt failures
#
# A FmtResult cannot say "cljfmt failed": it only carries the files before and after. So the rule
# has to raise, or `pants fmt` reports "made no changes" and `pants lint` passes.
# -----------------------------------------------------------------------------------------------

_UNBALANCED = dedent(
    """\
    (ns example.bad)

    (defn broken [x y
    """
)


def _cljfmt_failure(rule_runner: RuleRunner, targets: list[Address], *, extra_args: list[str] | None = None) -> str:
    """Run cljfmt expecting the rule to raise; return the error text the user would see."""
    with pytest.raises(ExecutionError) as exc_info:
        run_cljfmt(rule_runner, targets, extra_args=extra_args)
    assert len(exc_info.value.wrapped_exceptions) == 1
    wrapped = exc_info.value.wrapped_exceptions[0]
    assert isinstance(wrapped, ProcessExecutionFailure)
    return str(wrapped)


def test_unparseable_file_fails_the_whole_batch(rule_runner: RuleRunner) -> None:
    """One unparseable file fails the batch, even though cljfmt formats the files around it.

    The rule cannot return the files that were formatted and also report the one that failed,
    and reporting the failure matters more.
    """
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                clojure_source(name='a_good', source='a_good.clj')
                clojure_source(name='bad', source='bad.clj')
                clojure_source(name='z_good', source='z_good.clj')
                """
            ),
            "a_good.clj": "(ns example.a-good)\n(defn foo [  x  ] x)\n",
            "bad.clj": _UNBALANCED,
            "z_good.clj": "(ns example.z-good)\n(defn bar [  y  ] y)\n",
        }
    )

    error = _cljfmt_failure(
        rule_runner,
        [Address("", target_name="a_good"), Address("", target_name="bad"), Address("", target_name="z_good")],
    )

    # cljfmt 0.16.2 does reformat the other two files here (its stderr says so); that work is
    # given up in order to report the failure.
    assert "Failed to format file: bad.clj" in error


def test_invalid_cljfmt_args_fail(rule_runner: RuleRunner) -> None:
    """An argument cljfmt rejects is an error, not "no changes"."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": "(ns example.core)\n(defn foo  [x]  x)\n",
        }
    )

    error = _cljfmt_failure(rule_runner, [Address("", target_name="example")], extra_args=["--cljfmt-args=--no-such-option"])

    assert "Unknown option" in error
    assert "--no-such-option" in error


def test_malformed_config_file_fails(rule_runner: RuleRunner) -> None:
    """A config file cljfmt cannot read is an error, not "no changes"."""
    rule_runner.write_files(
        {
            ".cljfmt.edn": "{:indents {my-macro [[:block 1]",
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": "(ns example.core)\n(defn foo  [x]  x)\n",
        }
    )

    error = _cljfmt_failure(rule_runner, [Address("", target_name="example")])

    assert "EOF while reading" in error
