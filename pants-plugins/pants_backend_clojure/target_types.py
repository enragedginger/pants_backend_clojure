from __future__ import annotations

import os.path
import re
from collections.abc import Iterable
from dataclasses import dataclass

from pants.core.environments.target_types import EnvironmentField
from pants.core.goals.run import RestartableField
from pants.core.goals.test import (
    TestExtraEnvVarsField,
    TestFieldSet,
    TestTimeoutField,
)
from pants.engine.addresses import Address
from pants.engine.target import (
    COMMON_TARGET_FIELDS,
    BoolField,
    DictStringToStringField,
    FieldSet,
    InvalidFieldException,
    MultipleSourcesField,
    OverridesField,
    SingleSourceField,
    SpecialCasedDependencies,
    StringField,
    StringSequenceField,
    Target,
    TargetFilesGenerator,
    generate_file_based_overrides_field_help_message,
    generate_multiple_sources_field_help_message,
)
from pants.jvm.target_types import (
    JvmDependenciesField,
    JvmJdkField,
    JvmResolveField,
    OutputPathField,
)
from pants.util.frozendict import FrozenDict


def path_of(source: SingleSourceField) -> str:
    """The path of the file as snapshots have it, and with them everything that reads the file.

    `file_path` is not always that. `source` may be written `./core.clj`. And where a target such as
    `clojure_sources` generates one for `valid?.clj`, Pants writes its `source` as a pattern for
    just that file, `valid[?].clj`.
    """
    return os.path.normpath(re.sub(r"\[([*?[])\]", r"\1", source.file_path))


class ClojureSourceField(SingleSourceField):
    expected_file_extensions = (".clj", ".cljc")


class ClojureGeneratorSourcesField(MultipleSourcesField):
    expected_file_extensions = (".clj", ".cljc")


class SkipCljfmtField(BoolField):
    alias = "skip_cljfmt"
    default = False
    help = "If true, don't run cljfmt on this target's code."


class SkipCljKondoField(BoolField):
    alias = "skip_clj_kondo"
    default = False
    help = "If true, don't run clj-kondo on this target's code."


class SkipClojureCheckField(BoolField):
    alias = "skip_clojure_check"
    default = False
    help = (
        "If true, don't load this target's code when running `pants check`.\n\n"
        "`check` loads each file, which runs its top-level forms. Set this on a file that must not "
        "be run that way: a script that starts a server, waits for input or exits when it is loaded. "
        "(A namespace that a checked file requires is still loaded, through that file.)"
    )


@dataclass(frozen=True)
class ClojureFieldSet(FieldSet):
    required_fields = (ClojureSourceField,)

    sources: ClojureSourceField


@dataclass(frozen=True)
class CljfmtFieldSet(FieldSet):
    """Field set for targets that can be formatted with cljfmt."""

    required_fields = (ClojureSourceField,)

    sources: ClojureSourceField
    skip_cljfmt: SkipCljfmtField

    @classmethod
    def opt_out(cls, tgt: Target) -> bool:
        return tgt.get(SkipCljfmtField).value


@dataclass(frozen=True)
class CljKondoFieldSet(FieldSet):
    """Field set for targets that can be linted with clj-kondo."""

    required_fields = (ClojureSourceField,)

    sources: ClojureSourceField
    skip_clj_kondo: SkipCljKondoField
    resolve: JvmResolveField

    @classmethod
    def opt_out(cls, tgt: Target) -> bool:
        return tgt.get(SkipCljKondoField).value


@dataclass(frozen=True)
class ClojureGeneratorFieldSet(FieldSet):
    required_fields = (ClojureGeneratorSourcesField,)

    sources: ClojureGeneratorSourcesField


# -----------------------------------------------------------------------------------------------
# `clojure_source` and `clojure_sources` targets
# -----------------------------------------------------------------------------------------------


class ClojureSourceTarget(Target):
    alias = "clojure_source"
    core_fields = (
        *COMMON_TARGET_FIELDS,
        EnvironmentField,
        JvmDependenciesField,
        ClojureSourceField,
        JvmResolveField,
        JvmJdkField,
        SkipCljfmtField,
        SkipCljKondoField,
        SkipClojureCheckField,
    )
    help = "A single Clojure source file containing application or library code."


class ClojureSourcesGeneratorSourcesField(ClojureGeneratorSourcesField):
    default = (
        "*.clj",
        "*.cljc",
        # Test files, which `clojure_tests` takes by default, are left out. A Clojure test
        # namespace ends in `-test`; a file named `test_*` is usually a helper, and is a source.
        "!*_test.clj",
        "!*_test.cljc",
    )
    help = generate_multiple_sources_field_help_message("Example: `sources=['Example.clj', 'New*.clj', '!OldExample.clj']`")


class ClojureSourcesOverridesField(OverridesField):
    help = generate_file_based_overrides_field_help_message(
        "clojure_sources",
        """
        overrides={
            "generated.clj": {"skip_cljfmt": True, "skip_clj_kondo": True},
            "serve.clj": {"skip_clojure_check": True},
            ("legacy_a.clj", "legacy_b.clj"): {"tags": ["legacy"]},
        }
        """,
    )


class ClojureSourcesGeneratorTarget(TargetFilesGenerator):
    alias = "clojure_sources"
    core_fields = (
        *COMMON_TARGET_FIELDS,
        ClojureSourcesGeneratorSourcesField,
        ClojureSourcesOverridesField,
    )
    generated_target_cls = ClojureSourceTarget
    copied_fields = COMMON_TARGET_FIELDS
    moved_fields = (
        EnvironmentField,
        JvmDependenciesField,
        JvmResolveField,
        JvmJdkField,
        SkipCljfmtField,
        SkipCljKondoField,
        SkipClojureCheckField,
    )
    help = "Generate a `clojure_source` target for each file in the `sources` field."


# -----------------------------------------------------------------------------------------------
# `clojure_test` and `clojure_tests` targets
# -----------------------------------------------------------------------------------------------


class ClojureTestSourceField(ClojureSourceField):
    """A Clojure test file using clojure.test."""


class ClojureTestTimeoutField(TestTimeoutField):
    """Timeout for Clojure tests."""


class ClojureTestExtraEnvVarsField(TestExtraEnvVarsField):
    """Extra environment variables for Clojure tests."""


class ClojureTestAllowNoTestsField(BoolField):
    alias = "allow_no_tests"
    default = False
    help = (
        "If true, the file passes when it runs no tests.\n\n"
        "By default a test file that runs no test and asserts nothing fails: a file whose tests are all "
        "commented out, or that turns out to hold none, would otherwise pass for the wrong reason. "
        "A file of helpers is better left out of the test target than allowed here."
    )


class ClojureTestTarget(Target):
    alias = "clojure_test"
    core_fields = (
        *COMMON_TARGET_FIELDS,
        EnvironmentField,
        ClojureTestSourceField,
        ClojureTestTimeoutField,
        ClojureTestExtraEnvVarsField,
        ClojureTestAllowNoTestsField,
        JvmDependenciesField,
        JvmResolveField,
        JvmJdkField,
        SkipCljfmtField,
        SkipCljKondoField,
        SkipClojureCheckField,
    )
    help = "A single Clojure test file using clojure.test."


class ClojureTestsGeneratorSourcesField(ClojureGeneratorSourcesField):
    default = ("*_test.clj", "*_test.cljc")
    help = generate_multiple_sources_field_help_message("Example: `sources=['*_test.clj', '!skip_test.clj']`")


@dataclass(frozen=True)
class ClojureTestFieldSet(TestFieldSet):
    required_fields = (
        ClojureTestSourceField,
        JvmJdkField,
    )

    sources: ClojureTestSourceField
    timeout: ClojureTestTimeoutField
    resolve: JvmResolveField
    jdk_version: JvmJdkField
    dependencies: JvmDependenciesField
    extra_env_vars: ClojureTestExtraEnvVarsField
    allow_no_tests: ClojureTestAllowNoTestsField
    # Pants's `_compute_env_field` (pants.core.environments.rules)
    # iterates the FieldSet's *attributes* looking for an
    # EnvironmentField — adding it to the Target's core_fields only
    # isn't enough; the FieldSet must surface it too, or the
    # environment defaults to `__local__` even when the target sets
    # `environment="buildbuddy_arm64"`.
    environment: EnvironmentField


class ClojureTestsOverridesField(OverridesField):
    help = generate_file_based_overrides_field_help_message(
        "clojure_tests",
        """
        overrides={
            "slow_test.clj": {"timeout": 600},
            "db_test.clj": {"extra_env_vars": ["DATABASE_URL"], "dependencies": [":fixtures"]},
            ("a_test.clj", "b_test.clj"): {"tags": ["integration"]},
        }
        """,
    )


class ClojureTestsGeneratorTarget(TargetFilesGenerator):
    alias = "clojure_tests"
    core_fields = (
        *COMMON_TARGET_FIELDS,
        ClojureTestsGeneratorSourcesField,
        ClojureTestsOverridesField,
    )
    generated_target_cls = ClojureTestTarget
    copied_fields = COMMON_TARGET_FIELDS
    moved_fields = (
        EnvironmentField,
        ClojureTestTimeoutField,
        ClojureTestExtraEnvVarsField,
        ClojureTestAllowNoTestsField,
        JvmDependenciesField,
        JvmJdkField,
        JvmResolveField,
        SkipCljfmtField,
        SkipCljKondoField,
        SkipClojureCheckField,
    )
    help = "Generate a `clojure_test` target for each file in the `sources` field."


# -----------------------------------------------------------------------------------------------
# `clojure_deploy_jar` target for creating uberjars
# -----------------------------------------------------------------------------------------------


class ClojureMainNamespaceField(StringField):
    alias = "main"
    required = True
    help = (
        "Main namespace for the executable JAR. This namespace will be AOT compiled "
        "along with all namespaces it transitively requires. For others, see `aot_namespaces`.\n\n"
        "The namespace must have (:gen-class) in its ns declaration and, to be started "
        "with `java -jar`, define a -main function.\n\n"
        "Example:\n"
        "  (ns my.app.core\n"
        "    (:gen-class))\n"
        "  (defn -main [& args]\n"
        '    (println "Hello, World!"))\n\n'
        "To avoid AOT compilation entirely (source-only JAR), use 'clojure.main' "
        "as the main namespace and invoke your app namespace at runtime:\n"
        "  java -jar app.jar -m my.actual.namespace"
    )


class ClojureProvidedDependenciesField(SpecialCasedDependencies):
    alias = "provided"
    help = (
        "Dependencies that are 'provided' where the JAR runs, and so are left out of it.\n\n"
        "The code is compiled against them as usual. The JAR then holds everything that can be reached "
        "from this target without passing through a provided one: the provided targets themselves, and "
        "whatever is reachable only through them, are left out. A dependency that the rest of the "
        "application uses too is kept (the Clojure runtime, for one, which every Clojure target depends on).\n\n"
        "A `jvm_artifact` named here is left out even if a library that is kept depends on it, as with an "
        "explicit 'provided' scope in Maven. Its own dependencies in the lockfile go with it unless "
        "something kept reaches them without passing through a provided artifact. Artifacts are "
        "matched by group and artifact; the version is ignored.\n\n"
        "A target named here must be something the JAR would otherwise contain: one this target "
        "depends on, in `dependencies` or through them, or an artifact that another artifact brings "
        "in. Otherwise it has no effect, and Pants warns.\n\n"
        "Common use cases:\n"
        "- Servlet APIs or application server libraries that will be provided at runtime\n"
        "- Platform-specific dependencies that are available in the deployment environment\n"
        "- Large runtime libraries (like Apache Spark) that the cluster supplies\n\n"
        "Example:\n"
        "  clojure_deploy_jar(\n"
        "      name='webapp',\n"
        "      main='my.web.handler',\n"
        "      dependencies=[':servlet-api', ':my-lib'],\n"
        "      provided=[':servlet-api'],  # Container provides this at runtime\n"
        "  )"
    )


class ClojureDirectLinkingField(BoolField):
    alias = "direct_linking"
    default = False
    help = (
        "Compile the JAR with Clojure's direct linking (`:direct-linking true`).\n\n"
        "A compiled call from one function to another then becomes a static call, which is faster and makes "
        "for smaller classes. The price is that giving a var a new function at run time (`with-redefs`, "
        "`alter-var-root`, an instrumentation library) no longer changes what compiled callers call, except "
        "for vars marked `^:redef` or `^:dynamic`.\n\n"
        "It applies to every namespace compiled into the JAR: your own, and those of libraries that ship as "
        "source. Compiled code also comes to depend on the exact classes of what it calls: a `provided` Clojure "
        "namespace has to be there compiled, not as source, where the JAR runs.\n\n"
        "Off by default, as it is in Clojure itself. It has no meaning for a source-only JAR "
        '(`main="clojure.main"`), where nothing is compiled.'
    )


class ClojureAotNamespacesField(StringSequenceField):
    alias = "aot_namespaces"
    help = (
        "Namespaces to compile into the JAR besides `main` and all that it requires.\n\n"
        "Name here what the application loads at run time (`requiring-resolve`, a system that is put together from "
        "configuration). It works without being named, and is then compiled each time the application starts.\n\n"
        "`my-app.plugins` is that namespace alone. `my-app.plugins.**` is `my-app.plugins` and every namespace under it, of "
        "the `clojure_source` targets that the JAR contains. Name one of a library, or in a `resources` target, in full. "
        "An entry that begins with `!` takes out what the others name; a namespace that something else requires is "
        "compiled all the same.\n\n"
        "The JAR has to contain the namespaces. Pants does not infer a dependency from this field: put what `main` does not "
        "lead to in `dependencies`.\n\n"
        "Example:\n"
        '  aot_namespaces=["my-app.handlers.**", "!my-app.handlers.dev", "some-library.jdbc"]'
    )

    @classmethod
    def compute_value(cls, raw_value: Iterable[str] | None, address: Address) -> tuple[str, ...] | None:
        entries = super().compute_value(raw_value, address)
        for entry in entries or ():
            if not _AOT_NAMESPACES_ENTRY.fullmatch(entry):
                raise InvalidFieldException(
                    f"The `{cls.alias}` field of the target {address} has the entry {entry!r}. An entry is a namespace, as "
                    "`my-app.core`, or a namespace and all under it, as `my-app.**`, with a `!` before it to take it out."
                )
        if entries and all(entry.startswith("!") for entry in entries):
            raise InvalidFieldException(
                f"The `{cls.alias}` field of the target {address} only takes namespaces out. Name those to compile as well."
            )
        return entries


_AOT_NAMESPACES_ENTRY = re.compile(r"!?[^\s!*/\[\](){}\"'`~@^,;\\:#]+?(\.\*\*)?")


# Attributes that the build decides, by their names in lower case, each with the reason.
_MANIFEST_NAMES_OF_THE_BUILD = {
    "main-class": "The class that starts the JAR comes from the `:gen-class` of the `main` namespace.",
    "manifest-version": "It is always 1.0.",
    "x-source-only": 'A JAR with `main="clojure.main"` has it.',
}
# Attributes that the build gives a value which this field can replace. A manifest does not go by
# the case of its names, but what puts it together does: these have to be written the same way.
_MANIFEST_NAMES_WITH_DEFAULTS = {name.lower(): name for name in ("Build-Jdk-Spec", "Created-By", "Multi-Release")}


class ClojureManifestField(DictStringToStringField):
    alias = "manifest"
    value: FrozenDict[str, str] | None
    help = (
        "Attributes to add to the main section of the JAR's manifest (`META-INF/MANIFEST.MF`).\n\n"
        "Example, for a library that needs `--add-opens java.base/java.nio=ALL-UNNAMED`:\n"
        '  manifest={"Add-Opens": "java.base/java.nio"}\n\n'
        "Java goes by `Add-Opens`, `Add-Exports` and `Enable-Native-Access` in the manifest of the JAR that it is "
        "started with, as in `java -jar app.jar` and `pants run`. It ignores them in a JAR that is on a classpath.\n\n"
        "`Main-Class` cannot be set here: it comes from the `:gen-class` of the `main` namespace."
    )

    @classmethod
    def compute_value(cls, raw_value: dict[str, str] | None, address: Address) -> FrozenDict[str, str] | None:
        attributes = super().compute_value(raw_value, address)
        if attributes is None:
            return None

        def invalid(problem: str) -> InvalidFieldException:
            return InvalidFieldException(f"The `{cls.alias}` field of the target {address} {problem}")

        result: dict[str, str] = {}
        seen: dict[str, str] = {}
        for name, value in attributes.items():
            lowercase = name.lower()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,69}", name):
                raise invalid(
                    f"has the name {name!r}. The name of a manifest attribute is up to 70 letters, digits, `-` and `_`, "
                    "and starts with a letter or a digit."
                )
            if lowercase in _MANIFEST_NAMES_OF_THE_BUILD:
                raise invalid(f"cannot set `{name}`. {_MANIFEST_NAMES_OF_THE_BUILD[lowercase]}")
            if lowercase in seen:
                raise invalid(f"has both `{seen[lowercase]}` and `{name}`. A manifest takes them for the same name.")
            if not value.strip() or re.search(r"[\r\n\0]", value):
                raise invalid(f"has the value {value!r} for `{name}`. A value is one line of text, and not empty.")
            seen[lowercase] = name
            result[_MANIFEST_NAMES_WITH_DEFAULTS.get(lowercase, name)] = value
        return FrozenDict(result)


class ClojureDeployJarTarget(Target):
    alias = "clojure_deploy_jar"
    core_fields = (
        *COMMON_TARGET_FIELDS,
        EnvironmentField,
        JvmDependenciesField,
        ClojureMainNamespaceField,
        ClojureAotNamespacesField,
        ClojureProvidedDependenciesField,
        ClojureDirectLinkingField,
        ClojureManifestField,
        JvmResolveField,
        JvmJdkField,
        OutputPathField,
        RestartableField,
    )
    help = (
        "A Clojure application packaged as an executable JAR (uberjar).\n\n"
        "The main namespace will be AOT compiled along with all its transitive "
        "dependencies. All dependencies are packaged into a single JAR file that can be "
        "executed with `java -jar`. Set `direct_linking=True` to compile with direct linking.\n\n"
        "`pants run` packages the JAR and starts it, with the JDK of the `jdk` field. Arguments for "
        "the application go after `--`.\n\n"
        "The main namespace must have (:gen-class) in its ns declaration and, to be "
        "started with `java -jar`, define a -main function.\n\n"
        "To create a source-only JAR (no AOT compilation), use 'clojure.main' as the "
        "main namespace."
    )
