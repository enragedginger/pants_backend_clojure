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


@pytest.fixture
def rule_runner() -> RuleRunner:
    return RuleRunner(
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


def _format(rule_runner: RuleRunner, files: dict[str, str]) -> str:
    """Format `src/app/core.clj` in a repository that also has `files`, and return the result."""
    rule_runner.write_files({"src/app/BUILD": "clojure_sources()\n", "src/app/core.clj": _SOURCE, **files})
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
