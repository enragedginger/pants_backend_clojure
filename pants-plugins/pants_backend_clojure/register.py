"""Clojure backend for Pants."""

from pants.jvm import jvm_common
from pants.jvm.dependency_inference import artifact_mapper

from pants_backend_clojure import (
    clojure_symbol_mapping,
    compile_clj,
    dependency_inference,
    namespace_analysis,
    provided_dependencies,
    tools_build_uberjar,
)
from pants_backend_clojure.git_dependencies import ClojureGitDepTarget
from pants_backend_clojure.goals import (
    check,
    export,
    fmt,
    generate_deps,
    lint,
    package,
    repl,
    run,
    test,
)
from pants_backend_clojure.goals.fetch_git_deps import rules as fetch_git_deps_rules
from pants_backend_clojure.subsystems import tools_build
from pants_backend_clojure.target_types import (
    ClojureDeployJarTarget,
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestsGeneratorTarget,
    ClojureTestTarget,
)
from pants_backend_clojure.target_types import (
    rules as target_type_rules,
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
    """Register rules with Pants."""
    return [
        *target_type_rules(),
        *compile_clj.rules(),
        *provided_dependencies.rules(),
        *package.rules(),
        *fmt.rules(),
        *lint.rules(),
        *test.rules(),
        *repl.rules(),
        *run.rules(),
        *dependency_inference.rules(),
        *generate_deps.rules(),
        *export.rules(),
        *check.rules(),
        *clojure_symbol_mapping.rules(),
        *namespace_analysis.rules(),
        *tools_build.rules(),
        *tools_build_uberjar.rules(),
        *jvm_common.rules(),
        *artifact_mapper.rules(),
        *fetch_git_deps_rules(),
    ]


def build_file_aliases():
    """`jvm_exclude` and the other names that BUILD files of JVM code use."""
    return jvm_common.build_file_aliases()
