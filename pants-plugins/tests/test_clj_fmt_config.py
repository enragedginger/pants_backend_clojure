"""Tests for which cljfmt configuration file is used.

cljfmt takes its rules from a config file. The one it is given is the file at the root of the
repository, under any of the four names cljfmt knows; it applies to every file formatted.
"""

from __future__ import annotations

import pytest
from pants.core.goals.fmt import FmtResult
from pants.core.util_rules import config_files, external_tool, source_files
from pants.core.util_rules.source_files import SourceFiles, SourceFilesRequest
from pants.engine.addresses import Address
from pants.engine.fs import Digest, DigestContents
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.goals.fmt import CljfmtRequest
from pants_backend_clojure.goals.fmt import rules as fmt_rules
from pants_backend_clojure.target_types import ClojureSourcesGeneratorTarget, ClojureSourceTarget
from pants_backend_clojure.target_types import rules as target_types_rules

# cljfmt takes the spaces out from inside the parentheses, unless its config tells it not to.
_SOURCE = "(ns app.core)\n\n(defn f [x]\n  ( inc x ))\n"
_FORMATTED = "(ns app.core)\n\n(defn f [x]\n  (inc x))\n"
_KEEP_SURROUNDING_WHITESPACE = "{:remove-surrounding-whitespace? false}\n"


def _rule_runner(bootstrap_args: tuple[str, ...] = ()) -> RuleRunner:
    return RuleRunner(
        bootstrap_args=bootstrap_args,
        rules=[
            *config_files.rules(),
            *external_tool.rules(),
            *fmt_rules(),
            *source_files.rules(),
            *target_types_rules(),
            QueryRule(FmtResult, [CljfmtRequest.Batch]),
            QueryRule(SourceFiles, [SourceFilesRequest]),
            QueryRule(DigestContents, [Digest]),
        ],
        target_types=[ClojureSourceTarget, ClojureSourcesGeneratorTarget],
    )


@pytest.fixture
def rule_runner() -> RuleRunner:
    return _rule_runner()


def _format(rule_runner: RuleRunner, files: dict[str, str], source: str = _SOURCE) -> str:
    """Format `src/app/core.clj` in a repository that also has `files`, and return the result."""
    rule_runner.write_files({"src/app/BUILD": "clojure_sources()\n", "src/app/core.clj": source, **files})
    rule_runner.set_options(["--backend-packages=pants_backend_clojure"], env_inherit={"PATH", "PYENV_ROOT", "HOME"})
    field_set = CljfmtRequest.field_set_type.create(rule_runner.get_target(Address("src/app", relative_file_path="core.clj")))
    sources = rule_runner.request(SourceFiles, [SourceFilesRequest([field_set.sources])])
    result = rule_runner.request(FmtResult, [CljfmtRequest.Batch("", (field_set,), snapshot=sources.snapshot, partition_metadata=None)])
    [formatted] = rule_runner.request(DigestContents, [result.output.digest])
    return formatted.content.decode()


def test_without_a_config_file_cljfmt_uses_its_defaults(rule_runner: RuleRunner) -> None:
    assert _format(rule_runner, {}) == _FORMATTED


@pytest.mark.parametrize("name", [".cljfmt.edn", "cljfmt.edn"])
def test_config_file_at_the_root_is_used(rule_runner: RuleRunner, name: str) -> None:
    """Under a name that starts with a dot too: Pants ignores directories named so, not files."""
    assert _format(rule_runner, {name: _KEEP_SURROUNDING_WHITESPACE}) == _SOURCE


def test_config_file_in_a_subdirectory_is_not_used(rule_runner: RuleRunner) -> None:
    """Not even for the files beside it. There are no rules for one directory alone."""
    assert (
        _format(rule_runner, {"src/app/.cljfmt.edn": _KEEP_SURROUNDING_WHITESPACE, "src/.cljfmt.edn": _KEEP_SURROUNDING_WHITESPACE})
        == _FORMATTED
    )


def test_config_file_outside_the_repository_is_not_used(tmp_path) -> None:
    """cljfmt looks for its config where it runs and then in every directory above that.

    Where it runs is a directory Pants makes for the purpose, and what lies above that is the
    machine's business, not the repository's: a config file there would format the same code
    differently on one machine than on another. Here there is one, in the directory that the
    process directories are made in, and the repository has none of its own.
    """
    execution_root = tmp_path / "execution"
    execution_root.mkdir()
    (execution_root / ".cljfmt.edn").write_text(_KEEP_SURROUNDING_WHITESPACE)
    rule_runner = _rule_runner(bootstrap_args=(f"--local-execution-root-dir={execution_root}",))
    # A source of this test's own. Pants keeps the result of a process and gives it back for
    # the same inputs; with another test's source, this one would be handed that test's result
    # and cljfmt would not run here at all.
    source = _SOURCE.replace("defn f ", "defn formatted-on-any-machine ")

    assert _format(rule_runner, {}, source) == _FORMATTED.replace("defn f ", "defn formatted-on-any-machine ")


@pytest.mark.parametrize("args", ["--help", "--version"])
def test_cljfmt_that_was_made_to_print_its_usage_is_not_taken_for_having_formatted(rule_runner: RuleRunner, args: str) -> None:
    """Told `--help` or `--version`, cljfmt prints that, formats nothing and exits 0.

    Reported as it stands, `pants fmt` would say the files needed no change, and `pants lint`
    would pass files that are not formatted.
    """
    rule_runner.write_files({"src/app/BUILD": "clojure_sources()\n", "src/app/core.clj": _SOURCE})
    rule_runner.set_options(
        ["--backend-packages=pants_backend_clojure", f"--cljfmt-args={args}"], env_inherit={"PATH", "PYENV_ROOT", "HOME"}
    )
    field_set = CljfmtRequest.field_set_type.create(rule_runner.get_target(Address("src/app", relative_file_path="core.clj")))
    sources = rule_runner.request(SourceFiles, [SourceFilesRequest([field_set.sources])])

    with pytest.raises(ExecutionError) as raised:
        rule_runner.request(FmtResult, [CljfmtRequest.Batch("", (field_set,), snapshot=sources.snapshot, partition_metadata=None)])

    message = str(raised.value.wrapped_exceptions[0])
    assert "formatted nothing" in message
    assert "[cljfmt].args" in message
    assert args in message


@pytest.mark.parametrize("name", [".cljfmt.clj", "cljfmt.clj"])
def test_config_written_as_code_is_not_read(rule_runner: RuleRunner, name: str) -> None:
    """cljfmt knows these two names as well, for a config that is Clojure code. The binary that
    Pants runs does not read them, so such a file changes nothing: the defaults apply."""
    source = _SOURCE.replace("defn f ", f"defn with-{name.strip('.').replace('.', '-')} ")

    assert _format(rule_runner, {name: _KEEP_SURROUNDING_WHITESPACE}, source) == source.replace("( inc x )", "(inc x)")


def test_of_the_two_config_files_the_dotted_one_is_used(rule_runner: RuleRunner) -> None:
    assert _format(rule_runner, {".cljfmt.edn": _KEEP_SURROUNDING_WHITESPACE, "cljfmt.edn": "{}\n"}) == _SOURCE
    assert _format(rule_runner, {".cljfmt.edn": "{}\n", "cljfmt.edn": _KEEP_SURROUNDING_WHITESPACE}) == _FORMATTED
