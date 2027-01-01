from __future__ import annotations

from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.core.environments.rules import EnvironmentNameRequest
from pants.engine.internals.graph import _TargetParametrizations, _TargetParametrizationsRequest
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.engine.target import InvalidFieldException, SingleSourceField, SourcesField, Target
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.goals.check import ClojureCheckRequest
from pants_backend_clojure.goals.fmt import CljfmtRequest
from pants_backend_clojure.goals.lint import CljKondoRequest
from pants_backend_clojure.goals.package import ClojureDeployJarFieldSet
from pants_backend_clojure.target_types import (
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
    SkipCljfmtField,
    SkipCljKondoField,
    SkipClojureCheckField,
)
from tests.clojure_test_fixtures import clojure_rule_runner


@pytest.fixture
def rule_runner() -> RuleRunner:
    return clojure_rule_runner(
        QueryRule(_TargetParametrizations, [_TargetParametrizationsRequest]),
        options=[
            "--jvm-resolves={'jvm-default': '3rdparty/jvm/default.lock', 'java17': 'java17.lock', 'java21': 'java21.lock'}",
        ],
    )


@pytest.mark.parametrize(
    "field", [ClojureSourceField, ClojureSourcesGeneratorSourcesField, ClojureTestSourceField, ClojureTestsGeneratorSourcesField]
)
def test_only_files_that_clojure_reads_can_be_named(field: type[SourcesField]) -> None:
    """A `.cljs` file, which is for ClojureScript alone, is refused, and not taken for Clojure by every goal."""
    of_target = field("named.clj" if issubclass(field, SingleSourceField) else ["named.clj"], Address("src"))

    of_target.validate_resolved_files(["src/example.clj"])
    of_target.validate_resolved_files(["src/example.cljc"])
    with pytest.raises(InvalidFieldException, match=r"example\.cljs"):
        of_target.validate_resolved_files(["src/example.cljs"])


def _generated(rule_runner: RuleRunner, build: str, *files: str) -> set[Target]:
    """The targets that the generator `src/clj:lib`, declared by `build`, makes where there are `files`."""
    rule_runner.write_files({"src/clj/BUILD": f"{build}\n", **{f"src/clj/{file}": "" for file in files}})
    parametrizations = rule_runner.request(
        _TargetParametrizations, [_TargetParametrizationsRequest(Address("src/clj", target_name="lib"), description_of_origin="tests")]
    )
    return {target for parametrization in parametrizations for target in parametrization.parametrization.values()}


@pytest.mark.parametrize(
    "generator, target_type, files",
    [
        ("clojure_sources", ClojureSourceTarget, {"example.clj", "portable.cljc", "test_helpers.clj", "test_helpers.cljc"}),
        ("clojure_tests", ClojureTestTarget, {"example_test.clj", "portable_test.cljc"}),
    ],
)
def test_files_that_belong_to_a_generator_by_default(
    rule_runner: RuleRunner, generator: str, target_type: type[Target], files: set[str]
) -> None:
    """Each file is a target, and belongs to one of the two: a test, by Clojure's naming, if its name ends in `_test`.

    So `test_helpers.clj` is no test but a helper, and a source.
    """
    targets = _generated(
        rule_runner,
        f"{generator}(name='lib')",
        *("example.clj", "portable.cljc", "test_helpers.clj", "test_helpers.cljc", "example_test.clj", "portable_test.cljc"),
        *("browser.cljs", "browser_test.cljs", "notes.txt"),
    )

    assert {type(target) for target in targets} == {target_type}
    assert {target[ClojureSourceField].value for target in targets} == files


@pytest.mark.parametrize(
    "generator, target_type, file, fields",
    [
        ("clojure_sources", ClojureSourceTarget, "example.clj", {}),
        ("clojure_tests", ClojureTestTarget, "example_test.clj", {"timeout": 120, "extra_env_vars": ["HOME", "PORT=8080"]}),
    ],
)
def test_generator_gives_its_targets_the_fields_it_has(
    rule_runner: RuleRunner, generator: str, target_type: type[Target], file: str, fields: dict[str, object]
) -> None:
    """A field that is set on `clojure_sources` or `clojure_tests` is there for each file."""
    fields = {"resolve": "java17", "jdk": "17", "dependencies": ["//3rdparty/jvm:clojure"], **fields}

    targets = _generated(rule_runner, f"{generator}(name='lib', **{fields!r})", file)

    assert targets == {target_type({"source": file, **fields}, Address("src/clj", target_name="lib", relative_file_path=file))}


# -----------------------------------------------------------------------------------------------
# clojure_deploy_jar target type tests
# -----------------------------------------------------------------------------------------------


def test_clojure_deploy_jar_main_field_required() -> None:
    """Test that the main field is required for clojure_deploy_jar."""
    assert ClojureMainNamespaceField.required is True
    assert ClojureMainNamespaceField.alias == "main"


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
    target = rule_runner.get_target(Address("test/clj", target_name="t"))
    field_set = ClojureTestFieldSet.create(target)
    assert EnvironmentNameRequest.from_field_set(field_set).raw_value == "some_env"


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
    target = rule_runner.get_target(Address("src", target_name="app"))
    field_set = ClojureDeployJarFieldSet.create(target)
    assert EnvironmentNameRequest.from_field_set(field_set).raw_value == "some_env"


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
    target = rule_runner.get_target(Address("src/clj", target_name="lib", relative_file_path=file_name))

    assert target[SkipCljfmtField].value is True
    assert target[SkipCljKondoField].value is True
    assert not CljfmtRequest.field_set_type.is_applicable(target)
    assert not CljKondoRequest.field_set_type.is_applicable(target)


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
    target = rule_runner.get_target(Address("src/clj", target_name="lib", relative_file_path=file_name))

    assert target[SkipCljfmtField].value is False
    assert target[SkipCljKondoField].value is False
    assert CljfmtRequest.field_set_type.is_applicable(target)
    assert CljKondoRequest.field_set_type.is_applicable(target)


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

    rule_runner.write_files({**files, "src/clj/BUILD": build.format(field="") + "\n"})
    target = rule_runner.get_target(address)
    assert target[SkipClojureCheckField].value is False
    assert ClojureCheckRequest.field_set_type.is_applicable(target)

    rule_runner.write_files({**files, "src/clj/BUILD": build.format(field=", skip_clojure_check=True") + "\n"})
    target = rule_runner.get_target(address)
    assert target[SkipClojureCheckField].value is True
    assert not ClojureCheckRequest.field_set_type.is_applicable(target)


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
