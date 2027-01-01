"""Clojure backend for Pants."""

from pants.jvm import jvm_common
from pants.jvm.dependency_inference import artifact_mapper

from pants_backend_clojure import compile_clj, dependency_inference
from pants_backend_clojure.git_dependencies import ClojureGitDepTarget
from pants_backend_clojure.goals import (
    check,
    export,
    fetch_git_deps,
    fmt,
    generate_deps,
    lint,
    package,
    repl,
    run,
    test,
)
from pants_backend_clojure.target_types import (
    ClojureDeployJarTarget,
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestsGeneratorTarget,
    ClojureTestTarget,
)


def target_types():
    """Register target types with Pants."""
    return [
        ClojureSourceTarget,
        ClojureSourcesGeneratorTarget,
        ClojureTestTarget,
        ClojureTestsGeneratorTarget,
        ClojureDeployJarTarget,
        ClojureGitDepTarget,
        # `jvm_artifact` and the other JVM targets, which every JVM backend of Pants registers:
        # with them the plugin loads without `pants.backend.experimental.java` beside it.
        *jvm_common.target_types(),
    ]


def rules():
    """Register rules with Pants. Each module brings the rules of the plugin's modules that it uses."""
    return [
        *compile_clj.rules(),
        *dependency_inference.rules(),
        *check.rules(),
        *export.rules(),
        *fetch_git_deps.rules(),
        *fmt.rules(),
        *generate_deps.rules(),
        *lint.rules(),
        *package.rules(),
        *repl.rules(),
        *run.rules(),
        *test.rules(),
        *jvm_common.rules(),
        *artifact_mapper.rules(),
    ]


def build_file_aliases():
    """`jvm_exclude` and the other names that BUILD files of JVM code use."""
    return jvm_common.build_file_aliases()
