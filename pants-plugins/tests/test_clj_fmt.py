from __future__ import annotations

from textwrap import dedent

import pytest
from pants.core.goals.fmt import FmtResult
from pants.core.util_rules import config_files, external_tool, source_files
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
from pants_backend_clojure.target_types import (
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
)
from pants_backend_clojure.target_types import rules as target_types_rules


@pytest.fixture
def rule_runner() -> RuleRunner:
    rule_runner = RuleRunner(
        rules=[
            *config_files.rules(),
            *external_tool.rules(),
            *fmt_rules(),
            *source_files.rules(),
            *target_types_rules(),
            QueryRule(Partitions, [CljfmtRequest.PartitionRequest]),
            QueryRule(FmtResult, [CljfmtRequest.Batch]),
            QueryRule(SourceFiles, [SourceFilesRequest]),
            QueryRule(DigestContents, [Digest]),
        ],
        target_types=[
            ClojureSourceTarget,
            ClojureSourcesGeneratorTarget,
        ],
    )
    return rule_runner


def run_cljfmt(
    rule_runner: RuleRunner,
    targets: list[Address],
    *,
    extra_args: list[str] | None = None,
) -> FmtResult:
    rule_runner.set_options(
        [
            "--backend-packages=pants_backend_clojure",
            *(extra_args or []),
        ],
        env_inherit={"PATH", "PYENV_ROOT", "HOME"},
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


def test_format_unformatted_code(rule_runner: RuleRunner) -> None:
    """Test that cljfmt formats unformatted code."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": dedent(
                """\
                (ns example.core)

                (defn foo  [  x  ]
                  (+    x
                     1))

                (defn bar[y z]
                  (+ y
                  z))
                """
            ),
        }
    )

    tgt = Address("", target_name="example")
    fmt_result = run_cljfmt(rule_runner, [tgt])

    assert fmt_result.output != fmt_result.input
    assert fmt_result.did_change

    # The formatted output should have consistent spacing
    output_contents = rule_runner.request(
        DigestContents,
        [fmt_result.output.digest],
    )
    output_content = output_contents[0].content.decode()

    # Basic checks for proper formatting
    # cljfmt removes extra spaces inside brackets
    assert "[  x  ]" not in output_content  # Extra spaces in parameters removed
    assert "[x]" in output_content or "[x  y]" in output_content or "[x y]" in output_content
    # Note: cljfmt may keep formatting more subtle than full whitespace removal


def test_already_formatted_code(rule_runner: RuleRunner) -> None:
    """Test that cljfmt doesn't modify already-formatted code."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='formatted', source='formatted.clj')",
            "formatted.clj": dedent(
                """\
                (ns example.formatted)

                (defn add [x y]
                  (+ x y))

                (defn multiply [x y]
                  (* x y))
                """
            ),
        }
    )

    tgt = Address("", target_name="formatted")
    fmt_result = run_cljfmt(rule_runner, [tgt])

    assert not fmt_result.did_change


def test_skip_cljfmt_field(rule_runner: RuleRunner) -> None:
    """Test that skip_cljfmt field prevents formatting.

    `pants fmt` formats exactly the targets its field set is applicable to, so a skipped target
    must not be applicable, and an ordinary one must be.
    """
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                clojure_source(
                    name='skipped',
                    source='skipped.clj',
                    skip_cljfmt=True,
                )
                clojure_source(
                    name='formatted',
                    source='formatted.clj',
                )
                """
            ),
            "skipped.clj": dedent(
                """\
                (ns example.skipped)

                (defn foo  [  x  ]
                  (+    x    1))
                """
            ),
            "formatted.clj": "(ns example.formatted)\n",
        }
    )

    skipped = rule_runner.get_target(Address("", target_name="skipped"))
    formatted = rule_runner.get_target(Address("", target_name="formatted"))

    assert not CljfmtRequest.field_set_type.is_applicable(skipped)
    assert CljfmtRequest.field_set_type.is_applicable(formatted)


def _formatted(rule_runner: RuleRunner, fmt_result: FmtResult) -> dict[str, str]:
    return {file.path: file.content.decode() for file in rule_runner.request(DigestContents, [fmt_result.output.digest])}


def test_format_multiple_files(rule_runner: RuleRunner) -> None:
    """Every file of a batch is formatted, each to its own content."""
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                clojure_source(name='file1', source='file1.clj')
                clojure_source(name='file2', source='file2.clj')
                """
            ),
            "file1.clj": "(ns example.file1)\n\n(defn foo [x]\n( inc x ))\n",
            "file2.clj": "(ns example.file2)\n\n(defn bar [y]\n      ( dec y ))\n",
        }
    )

    fmt_result = run_cljfmt(rule_runner, [Address("", target_name="file1"), Address("", target_name="file2")])

    assert _formatted(rule_runner, fmt_result) == {
        "file1.clj": "(ns example.file1)\n\n(defn foo [x]\n  (inc x))\n",
        "file2.clj": "(ns example.file2)\n\n(defn bar [y]\n  (dec y))\n",
    }


def test_cljfmt_with_cljc_files(rule_runner: RuleRunner) -> None:
    """A `.cljc` file is formatted, its reader conditional left as written."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='example', source='example.cljc')",
            "example.cljc": dedent(
                """\
                (ns example.cljc)

                (defn portable [x]
                ( inc x ))

                #?(:clj (defn jvm-only [] :jvm)
                   :cljs (defn js-only [] :js))
                """
            ),
        }
    )

    fmt_result = run_cljfmt(rule_runner, [Address("", target_name="example")])

    assert _formatted(rule_runner, fmt_result) == {
        "example.cljc": dedent(
            """\
            (ns example.cljc)

            (defn portable [x]
              (inc x))

            #?(:clj (defn jvm-only [] :jvm)
               :cljs (defn js-only [] :js))
            """
        )
    }


def test_empty_file(rule_runner: RuleRunner) -> None:
    """Test that cljfmt handles empty files gracefully."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='empty', source='empty.clj')",
            "empty.clj": "",
        }
    )

    tgt = Address("", target_name="empty")
    fmt_result = run_cljfmt(rule_runner, [tgt])

    # Empty file should remain unchanged
    assert not fmt_result.did_change


@pytest.mark.parametrize(("option", "partitions"), [("--cljfmt-skip", 0), ("--no-cljfmt-skip", 1)])
def test_cljfmt_skip_option_leaves_nothing_to_format(rule_runner: RuleRunner, option: str, partitions: int) -> None:
    """Pants makes the partitions for cljfmt, and makes none when `[cljfmt].skip` is set.

    What is this backend's own is having asked for that: the request says its partitions are
    Pants' to make, and names the subsystem whose `skip` option is the one consulted.
    """
    rule_runner.write_files({"BUILD": "clojure_source(name='example', source='example.clj')", "example.clj": "(ns example)\n"})
    rule_runner.set_options(["--backend-packages=pants_backend_clojure", option], env_inherit={"PATH", "PYENV_ROOT", "HOME"})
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


def test_unparseable_file_fails(rule_runner: RuleRunner) -> None:
    """A file cljfmt cannot parse is an error that names the file, not "no changes"."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='bad', source='bad.clj')",
            "bad.clj": _UNBALANCED,
        }
    )

    error = _cljfmt_failure(rule_runner, [Address("", target_name="bad")])

    assert "Failed to format file: bad.clj" in error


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
