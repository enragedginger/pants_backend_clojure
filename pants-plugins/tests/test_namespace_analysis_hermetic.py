"""Tests that the analysis of namespaces depends on nothing outside what Pants gives it.

The analysis decides which dependencies are inferred, and Pants keeps its result for the files
analysed. Anything else that clj-kondo consults, on the machine it happens to run on, would
make that result wrong for every other machine.
"""

from __future__ import annotations

from pants.core.util_rules import config_files, external_tool, source_files
from pants.engine.rules import QueryRule
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.namespace_analysis import ClojureNamespaceAnalysis, ClojureNamespaceAnalysisRequest
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import ClojureSourceTarget


def test_clj_kondo_directory_above_the_one_it_runs_in_is_neither_read_nor_written(tmp_path) -> None:
    """clj-kondo looks for a `.clj-kondo` directory where it runs and then in every directory above.

    One that it finds above, it takes its configuration from, and keeps its cache in: a cache
    outside anything Pants knows of, read and written by every run. Here there is one in the
    directory that the process directories are made in, and the repository has none.
    """
    execution_root = tmp_path / "execution"
    outside = execution_root / ".clj-kondo"
    outside.mkdir(parents=True)
    # A config that would change what is analysed: comment blocks are left out of the analysis
    # unless a namespace's own config says otherwise, as this does for the namespace below.
    (outside / "config.edn").write_text("{:config-in-ns {analysed.anywhere {:config-in-comment {:skip-comments false}}}}\n")
    rule_runner = RuleRunner(
        bootstrap_args=[f"--local-execution-root-dir={execution_root}"],
        rules=[
            *config_files.rules(),
            *external_tool.rules(),
            *source_files.rules(),
            *namespace_analysis_rules(),
            QueryRule(ClojureNamespaceAnalysis, [ClojureNamespaceAnalysisRequest]),
        ],
        target_types=[ClojureSourceTarget],
    )
    # A file of this test's own, so that the analysis is run here and not handed back from an
    # earlier run of the same file.
    snapshot = rule_runner.make_snapshot(
        {"analysed/anywhere.clj": "(ns analysed.anywhere)\n\n(comment\n  (require '[only.in.a.comment :as c]))\n"}
    )

    analysis = rule_runner.request(ClojureNamespaceAnalysis, [ClojureNamespaceAnalysisRequest(snapshot)])

    assert analysis.namespaces == {"analysed/anywhere.clj": "analysed.anywhere"}
    assert analysis.requires.get("analysed/anywhere.clj", ()) == ()
    assert sorted(path.name for path in outside.iterdir()) == ["config.edn"]
