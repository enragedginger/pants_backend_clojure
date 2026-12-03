from __future__ import annotations

from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.core.environments.rules import EnvironmentNameRequest
from pants.core.environments.target_types import LOCAL_ENVIRONMENT_MATCHER
from pants.engine.internals.graph import _TargetParametrizations, _TargetParametrizationsRequest
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.engine.target import Target
from pants.jvm import jvm_common
from pants.jvm.target_types import (
    JvmDependenciesField,
    JvmJdkField,
    JvmResolveField,
)
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.goals.check import ClojureCheckFieldSet
from pants_backend_clojure.goals.package import ClojureDeployJarFieldSet
from pants_backend_clojure.target_types import (
    CljfmtFieldSet,
    CljKondoFieldSet,
    ClojureDeployJarTarget,
    ClojureMainNamespaceField,
    ClojureSourceField,
    ClojureSourcesGeneratorSourcesField,
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestFieldSet,
    ClojureTestsGeneratorSourcesField,
    ClojureTestsGeneratorTarget,
    ClojureTestSourceField,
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
        target_types=[
            ClojureSourceTarget,
            ClojureSourcesGeneratorTarget,
            ClojureTestTarget,
            ClojureTestsGeneratorTarget,
            ClojureDeployJarTarget,
        ],
        rules=[
            *target_types_rules(),
            *jvm_common.rules(),
            QueryRule(_TargetParametrizations, [_TargetParametrizationsRequest]),
        ],
    )
    return rule_runner


_JVM_RESOLVES = {
    "jvm-default": "3rdparty/jvm/default.lock",
    "java17": "locks/jvm/java17.lock.jsonc",
    "java21": "locks/jvm/java21.lock.jsonc",
}


def assert_generated(
    rule_runner: RuleRunner,
    address: Address,
    *,
    build_content: str,
    expected_targets: set[Target],
) -> None:
    rule_runner.write_files({"BUILD": build_content})
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    parametrizations = rule_runner.request(
        _TargetParametrizations,
        [
            _TargetParametrizationsRequest(
                address,
                description_of_origin="tests",
            ),
        ],
    )
    assert expected_targets == {t for parametrization in parametrizations for t in parametrization.parametrization.values()}


def test_clojure_source_field_extensions() -> None:
    """Test that ClojureSourceField accepts .clj and .cljc files."""
    assert ClojureSourceField.expected_file_extensions == (".clj", ".cljc")


def test_clojure_sources_field_extensions() -> None:
    """Test that ClojureGeneratorSourcesField accepts .clj and .cljc files."""
    assert ClojureSourcesGeneratorSourcesField.expected_file_extensions == (".clj", ".cljc")


def test_clojure_sources_default_globs() -> None:
    """Test that clojure_sources has correct default glob patterns."""
    assert ClojureSourcesGeneratorSourcesField.default == (
        "*.clj",
        "*.cljc",
        "!*_test.clj",
        "!*_test.cljc",
    )


def test_generate_clojure_source_targets(rule_runner: RuleRunner) -> None:
    """Test that clojure_sources generates individual clojure_source targets."""
    rule_runner.write_files(
        {
            "src/clj/BUILD": "clojure_sources(name='lib')\n",
            "src/clj/example.clj": "(ns example.core)",
            "src/clj/util.clj": "(ns example.util)",
            "src/clj/shared.cljc": "(ns example.shared)",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    # Request the generator target
    parametrizations = rule_runner.request(
        _TargetParametrizations,
        [
            _TargetParametrizationsRequest(
                Address("src/clj", target_name="lib"),
                description_of_origin="tests",
            ),
        ],
    )

    # The generator should create individual targets for each .clj and .cljc file
    generated_targets = {t for parametrization in parametrizations for t in parametrization.parametrization.values()}

    # Check that we got three targets (one for each file)
    assert len(generated_targets) == 3

    # Check that all targets are ClojureSourceTarget instances
    assert all(isinstance(t, ClojureSourceTarget) for t in generated_targets)

    # Check that the targets have the expected source files
    source_files = {t[ClojureSourceField].value for t in generated_targets}
    assert source_files == {"example.clj", "util.clj", "shared.cljc"}


def test_clojure_source_with_resolve(rule_runner: RuleRunner) -> None:
    """Test that clojure_source respects the resolve field."""
    rule_runner.write_files({"src/clj/BUILD": 'clojure_sources(name="lib", resolve="java17")\n', "src/clj/example.clj": ""})
    assert_generated(
        rule_runner,
        Address("src/clj", target_name="lib"),
        build_content='clojure_sources(name="lib", resolve="java17")\n',
        expected_targets={
            ClojureSourceTarget(
                {
                    ClojureSourceField.alias: "example.clj",
                    JvmResolveField.alias: "java17",
                },
                Address("src/clj", target_name="lib", relative_file_path="example.clj"),
            ),
        },
    )


def test_clojure_source_with_jdk(rule_runner: RuleRunner) -> None:
    """Test that clojure_source respects the jdk field."""
    rule_runner.write_files({"src/clj/BUILD": 'clojure_sources(name="lib", jdk="17")\n', "src/clj/example.clj": ""})
    assert_generated(
        rule_runner,
        Address("src/clj", target_name="lib"),
        build_content='clojure_sources(name="lib", jdk="17")\n',
        expected_targets={
            ClojureSourceTarget(
                {
                    ClojureSourceField.alias: "example.clj",
                    JvmJdkField.alias: "17",
                },
                Address("src/clj", target_name="lib", relative_file_path="example.clj"),
            ),
        },
    )


def test_clojure_source_with_dependencies(rule_runner: RuleRunner) -> None:
    """Test that clojure_source respects the dependencies field."""
    rule_runner.write_files(
        {"src/clj/BUILD": 'clojure_sources(name="lib", dependencies=["//3rdparty/jvm:clojure"])\n', "src/clj/example.clj": ""}
    )
    assert_generated(
        rule_runner,
        Address("src/clj", target_name="lib"),
        build_content='clojure_sources(name="lib", dependencies=["//3rdparty/jvm:clojure"])\n',
        expected_targets={
            ClojureSourceTarget(
                {
                    ClojureSourceField.alias: "example.clj",
                    JvmDependenciesField.alias: ["//3rdparty/jvm:clojure"],
                },
                Address("src/clj", target_name="lib", relative_file_path="example.clj"),
            ),
        },
    )


def test_clojure_sources_excludes_test_files(rule_runner: RuleRunner) -> None:
    """Test that clojure_sources can exclude test files using glob patterns."""
    rule_runner.write_files(
        {
            "src/clj/BUILD": "clojure_sources(name='lib', sources=['*.clj', '!*_test.clj'])\n",
            "src/clj/example.clj": "(ns example.core)",
            "src/clj/example_test.clj": "(ns example.core-test)",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    parametrizations = rule_runner.request(
        _TargetParametrizations,
        [
            _TargetParametrizationsRequest(
                Address("src/clj", target_name="lib"),
                description_of_origin="tests",
            ),
        ],
    )

    generated_targets = {t for parametrization in parametrizations for t in parametrization.parametrization.values()}

    # Should only have one target (example.clj), not the test file
    assert len(generated_targets) == 1
    source_files = {t[ClojureSourceField].value for t in generated_targets}
    assert source_files == {"example.clj"}


# -----------------------------------------------------------------------------------------------
# Test target type tests
# -----------------------------------------------------------------------------------------------


def test_clojure_test_field_extensions() -> None:
    """Test that ClojureTestSourceField accepts .clj and .cljc files."""
    assert ClojureTestSourceField.expected_file_extensions == (".clj", ".cljc")


def test_clojure_tests_default_globs() -> None:
    """Test that clojure_tests has correct default glob patterns for test files."""
    assert ClojureTestsGeneratorSourcesField.default == (
        "*_test.clj",
        "*_test.cljc",
    )


def test_clojure_sources_excludes_tests_by_default() -> None:
    """Test that clojure_sources excludes test files by default."""
    assert "!*_test.clj" in ClojureSourcesGeneratorSourcesField.default
    assert "!*_test.cljc" in ClojureSourcesGeneratorSourcesField.default


def test_a_file_named_test_something_is_a_source_by_default() -> None:
    """`test_helpers.clj` is a helper in Clojure's naming, not a test: a test namespace ends in `-test`."""
    assert not any("test_*" in glob for glob in ClojureSourcesGeneratorSourcesField.default)
    assert not any("test_*" in glob for glob in ClojureTestsGeneratorSourcesField.default)


def test_generate_clojure_test_targets(rule_runner: RuleRunner) -> None:
    """Test that clojure_tests generates individual clojure_test targets."""
    rule_runner.write_files(
        {
            "test/clj/BUILD": "clojure_tests(name='tests')\n",
            "test/clj/example_test.clj": "(ns example.core-test)",
            "test/clj/util_test.clj": "(ns example.util-test)",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    parametrizations = rule_runner.request(
        _TargetParametrizations,
        [
            _TargetParametrizationsRequest(
                Address("test/clj", target_name="tests"),
                description_of_origin="tests",
            ),
        ],
    )

    generated_targets = {t for parametrization in parametrizations for t in parametrization.parametrization.values()}

    assert len(generated_targets) == 2
    assert all(isinstance(t, ClojureTestTarget) for t in generated_targets)

    source_files = {t[ClojureTestSourceField].value for t in generated_targets}
    assert source_files == {"example_test.clj", "util_test.clj"}


def test_clojure_test_with_timeout(rule_runner: RuleRunner) -> None:
    """Test that clojure_test respects the timeout field."""
    rule_runner.write_files({"test/clj/BUILD": 'clojure_tests(name="tests", timeout=120)\n', "test/clj/example_test.clj": ""})
    assert_generated(
        rule_runner,
        Address("test/clj", target_name="tests"),
        build_content='clojure_tests(name="tests", timeout=120)\n',
        expected_targets={
            ClojureTestTarget(
                {
                    ClojureTestSourceField.alias: "example_test.clj",
                    ClojureTestTimeoutField.alias: 120,
                },
                Address("test/clj", target_name="tests", relative_file_path="example_test.clj"),
            ),
        },
    )


def test_clojure_test_with_resolve(rule_runner: RuleRunner) -> None:
    """Test that clojure_test respects the resolve field."""
    rule_runner.write_files({"test/clj/BUILD": 'clojure_tests(name="tests", resolve="java17")\n', "test/clj/example_test.clj": ""})
    assert_generated(
        rule_runner,
        Address("test/clj", target_name="tests"),
        build_content='clojure_tests(name="tests", resolve="java17")\n',
        expected_targets={
            ClojureTestTarget(
                {
                    ClojureTestSourceField.alias: "example_test.clj",
                    JvmResolveField.alias: "java17",
                },
                Address("test/clj", target_name="tests", relative_file_path="example_test.clj"),
            ),
        },
    )


def test_clojure_tests_with_dependencies(rule_runner: RuleRunner) -> None:
    """Test that clojure_test respects the dependencies field."""
    rule_runner.write_files(
        {
            "test/clj/BUILD": 'clojure_tests(name="tests", dependencies=["//src:lib"])\n',
            "test/clj/example_test.clj": "",
        }
    )
    assert_generated(
        rule_runner,
        Address("test/clj", target_name="tests"),
        build_content='clojure_tests(name="tests", dependencies=["//src:lib"])\n',
        expected_targets={
            ClojureTestTarget(
                {
                    ClojureTestSourceField.alias: "example_test.clj",
                    JvmDependenciesField.alias: ["//src:lib"],
                },
                Address("test/clj", target_name="tests", relative_file_path="example_test.clj"),
            ),
        },
    )


# -----------------------------------------------------------------------------------------------
# clojure_deploy_jar target type tests
# -----------------------------------------------------------------------------------------------


def test_clojure_deploy_jar_main_field_required() -> None:
    """Test that the main field is required for clojure_deploy_jar."""
    assert ClojureMainNamespaceField.required is True
    assert ClojureMainNamespaceField.alias == "main"


def test_clojure_deploy_jar_target_type_alias() -> None:
    """Test that clojure_deploy_jar has the correct alias."""
    assert ClojureDeployJarTarget.alias == "clojure_deploy_jar"


def test_clojure_deploy_jar_has_required_fields() -> None:
    """Test that clojure_deploy_jar target has all expected fields."""
    field_aliases = {field.alias for field in ClojureDeployJarTarget.core_fields}

    # Core fields that should be present
    assert "main" in field_aliases
    assert "dependencies" in field_aliases
    assert "resolve" in field_aliases
    assert "jdk" in field_aliases
    assert "output_path" in field_aliases
    assert "provided" in field_aliases
    # aot field should NOT be present (removed in simplification)
    assert "aot" not in field_aliases


def test_clojure_deploy_jar_with_minimal_config(rule_runner: RuleRunner) -> None:
    """Test creating a clojure_deploy_jar with minimal configuration."""
    rule_runner.write_files(
        {
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj")

                clojure_deploy_jar(
                    name="app",
                    main="my.app.core",
                    dependencies=[":core"],
                )
                """
            ),
            "src/core.clj": "(ns my.app.core (:gen-class))",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    target = rule_runner.get_target(Address("src", target_name="app"))

    # Check that it's the right type
    assert isinstance(target, ClojureDeployJarTarget)

    # Check main field
    assert target[ClojureMainNamespaceField].value == "my.app.core"


def test_clojure_deploy_jar_with_resolve(rule_runner: RuleRunner) -> None:
    """Test creating a clojure_deploy_jar with a specific resolve."""
    rule_runner.write_files(
        {
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj", resolve="java17")

                clojure_deploy_jar(
                    name="app",
                    main="my.app.core",
                    dependencies=[":core"],
                    resolve="java17",
                )
                """
            ),
            "src/core.clj": "(ns my.app.core (:gen-class))",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    target = rule_runner.get_target(Address("src", target_name="app"))

    # Check resolve field
    assert target[JvmResolveField].value == "java17"


def test_clojure_deploy_jar_with_jdk(rule_runner: RuleRunner) -> None:
    """Test creating a clojure_deploy_jar with a specific JDK."""
    rule_runner.write_files(
        {
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj")

                clojure_deploy_jar(
                    name="app",
                    main="my.app.core",
                    dependencies=[":core"],
                    jdk="17",
                )
                """
            ),
            "src/core.clj": "(ns my.app.core (:gen-class))",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    target = rule_runner.get_target(Address("src", target_name="app"))

    # Check JDK field
    assert target[JvmJdkField].value == "17"


# -----------------------------------------------------------------------------------------------
# EnvironmentField wiring tests
# -----------------------------------------------------------------------------------------------


def test_environment_field_present_on_all_targets() -> None:
    """The `environment` field must be wired onto every Clojure target.

    Concrete targets carry it in `core_fields`; the generator targets carry it as a
    `moved_field` (so it ends up on the generated targets, not the generator itself).
    """
    for tgt_cls in (ClojureSourceTarget, ClojureTestTarget, ClojureDeployJarTarget):
        assert "environment" in {f.alias for f in tgt_cls.core_fields}
    for gen_cls in (ClojureSourcesGeneratorTarget, ClojureTestsGeneratorTarget):
        assert "environment" in {f.alias for f in gen_cls.moved_fields}


def test_clojure_test_field_set_surfaces_environment(rule_runner: RuleRunner) -> None:
    """`ClojureTestFieldSet` must surface `environment` so `pants test` honors `environment=`.

    Pants resolves the environment for the `test` goal via
    `EnvironmentNameRequest.from_field_set` → `_compute_env_field`, which scans the field set's
    attributes for an `EnvironmentField`. Without the attribute the value falls back to `__local__`.
    """
    rule_runner.write_files(
        {
            "test/clj/BUILD": dedent(
                """\
                clojure_test(name="t", source="example_test.clj", environment="some_env")
                """
            ),
            "test/clj/example_test.clj": "(ns example.core-test)",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    target = rule_runner.get_target(Address("test/clj", target_name="t"))
    field_set = ClojureTestFieldSet.create(target)
    assert EnvironmentNameRequest.from_field_set(field_set).raw_value == "some_env"


def test_clojure_test_field_set_defaults_to_local(rule_runner: RuleRunner) -> None:
    """When no `environment=` is set, the test field set resolves to the local matcher."""
    rule_runner.write_files(
        {
            "test/clj/BUILD": dedent(
                """\
                clojure_test(name="t", source="example_test.clj")
                """
            ),
            "test/clj/example_test.clj": "(ns example.core-test)",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    target = rule_runner.get_target(Address("test/clj", target_name="t"))
    field_set = ClojureTestFieldSet.create(target)
    assert EnvironmentNameRequest.from_field_set(field_set).raw_value == LOCAL_ENVIRONMENT_MATCHER


def test_clojure_deploy_jar_field_set_surfaces_environment(rule_runner: RuleRunner) -> None:
    """`ClojureDeployJarFieldSet` must surface `environment` so `pants package` honors `environment=`.

    This is the regression guard for the deploy-jar fix: before the field was surfaced on the field
    set, `package` always resolved to `__local__` regardless of the target's `environment=` setting.
    """
    rule_runner.write_files(
        {
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj")

                clojure_deploy_jar(
                    name="app",
                    main="my.app.core",
                    dependencies=[":core"],
                    environment="some_env",
                )
                """
            ),
            "src/core.clj": "(ns my.app.core (:gen-class))",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    target = rule_runner.get_target(Address("src", target_name="app"))
    field_set = ClojureDeployJarFieldSet.create(target)
    assert EnvironmentNameRequest.from_field_set(field_set).raw_value == "some_env"


def test_clojure_deploy_jar_field_set_defaults_to_local(rule_runner: RuleRunner) -> None:
    """When no `environment=` is set, the deploy-jar field set resolves to the local matcher."""
    rule_runner.write_files(
        {
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj")

                clojure_deploy_jar(
                    name="app",
                    main="my.app.core",
                    dependencies=[":core"],
                )
                """
            ),
            "src/core.clj": "(ns my.app.core (:gen-class))",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    target = rule_runner.get_target(Address("src", target_name="app"))
    field_set = ClojureDeployJarFieldSet.create(target)
    assert EnvironmentNameRequest.from_field_set(field_set).raw_value == LOCAL_ENVIRONMENT_MATCHER


# -----------------------------------------------------------------------------------------------
# Skip fields (`skip_cljfmt`, `skip_clj_kondo`, `skip_clojure_check`)
# -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("generator", "file_name"),
    [
        ("clojure_sources", "example.clj"),
        ("clojure_tests", "example_test.clj"),
    ],
)
def test_generators_pass_skip_fields_to_generated_targets(rule_runner: RuleRunner, generator: str, file_name: str) -> None:
    """`skip_cljfmt` and `skip_clj_kondo` set on a generator must reach the targets it generates.

    Almost every target comes from a generator, so this is how users set the skip fields.
    """
    rule_runner.write_files(
        {
            "src/clj/BUILD": f'{generator}(name="lib", skip_cljfmt=True, skip_clj_kondo=True)\n',
            f"src/clj/{file_name}": "",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    target = rule_runner.get_target(Address("src/clj", target_name="lib", relative_file_path=file_name))

    assert target[SkipCljfmtField].value is True
    assert target[SkipCljKondoField].value is True
    assert not CljfmtFieldSet.is_applicable(target)
    assert not CljKondoFieldSet.is_applicable(target)


@pytest.mark.parametrize(
    ("generator", "file_name"),
    [
        ("clojure_sources", "example.clj"),
        ("clojure_tests", "example_test.clj"),
    ],
)
def test_generated_targets_are_formatted_and_linted_by_default(rule_runner: RuleRunner, generator: str, file_name: str) -> None:
    """Without the skip fields, generated source and test targets are formatted and linted."""
    rule_runner.write_files(
        {
            "src/clj/BUILD": f'{generator}(name="lib")\n',
            f"src/clj/{file_name}": "",
        }
    )
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ]
    )

    target = rule_runner.get_target(Address("src/clj", target_name="lib", relative_file_path=file_name))

    assert target[SkipCljfmtField].value is False
    assert target[SkipCljKondoField].value is False
    assert CljfmtFieldSet.is_applicable(target)
    assert CljKondoFieldSet.is_applicable(target)


@pytest.mark.parametrize(
    ("build", "address"),
    [
        ('clojure_source(name="lib", source="example.clj"{field})', Address("src/clj", target_name="lib")),
        ('clojure_test(name="lib", source="example_test.clj"{field})', Address("src/clj", target_name="lib")),
        ('clojure_sources(name="lib"{field})', Address("src/clj", target_name="lib", relative_file_path="example.clj")),
        ('clojure_tests(name="lib"{field})', Address("src/clj", target_name="lib", relative_file_path="example_test.clj")),
    ],
    ids=["clojure_source", "clojure_test", "clojure_sources", "clojure_tests"],
)
def test_skip_clojure_check_takes_a_target_out_of_check(rule_runner: RuleRunner, build: str, address: Address) -> None:
    """`skip_clojure_check=True` keeps `pants check` from loading the file; without it, it is checked.

    On a generator the field must reach the targets it generates, which is where `check` looks.
    """
    files = {"src/clj/example.clj": "", "src/clj/example_test.clj": ""}
    options = [f"--jvm-resolves={repr(_JVM_RESOLVES)}", "--jvm-default-resolve=jvm-default"]

    rule_runner.write_files({**files, "src/clj/BUILD": build.format(field="") + "\n"})
    rule_runner.set_options(options)
    target = rule_runner.get_target(address)
    assert target[SkipClojureCheckField].value is False
    assert ClojureCheckFieldSet.is_applicable(target)

    rule_runner.write_files({**files, "src/clj/BUILD": build.format(field=", skip_clojure_check=True") + "\n"})
    rule_runner.set_options(options)
    target = rule_runner.get_target(address)
    assert target[SkipClojureCheckField].value is True
    assert not ClojureCheckFieldSet.is_applicable(target)


# -----------------------------------------------------------------------------------------------
# JVM fields that Clojure source and test targets must not have
# -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target",
    [
        'clojure_source(name="t", source="example.clj", {field})',
        'clojure_sources(name="t", {field})',
        'clojure_test(name="t", source="example_test.clj", {field})',
        'clojure_tests(name="t", {field})',
    ],
    ids=["clojure_source", "clojure_sources", "clojure_test", "clojure_tests"],
)
@pytest.mark.parametrize(
    "field",
    [
        # Pants core reads this on every target that has it and fails JVM dependency inference
        # for the whole repo unless a first-party type mapping backs the claim. The plugin has
        # no such mapping, so on a Clojure target the field could only ever break the build.
        'experimental_provides_types=["example.Thing"]',
        # The JVM `main()` class of a runnable source. Nothing reads it on a Clojure target;
        # `clojure_deploy_jar` has its own `main` field, which is a namespace. Only the source
        # targets ever had it, so the two test-target cases have always passed.
        'main="example.Main"',
    ],
    ids=["experimental_provides_types", "main"],
)
def test_source_and_test_targets_reject_jvm_only_fields(rule_runner: RuleRunner, target: str, field: str) -> None:
    rule_runner.write_files(
        {
            "src/clj/BUILD": target.format(field=field) + "\n",
            "src/clj/example.clj": "",
            "src/clj/example_test.clj": "",
        }
    )

    with pytest.raises(ExecutionError) as exc_info:
        rule_runner.get_target(Address("src/clj", target_name="t"))

    field_name = field.partition("=")[0]
    assert f"Unrecognized field `{field_name}=" in str(exc_info.value)
