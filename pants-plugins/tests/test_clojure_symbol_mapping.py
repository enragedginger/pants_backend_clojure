"""Tests for looking up the artifacts that provide a third-party namespace.

These cover the lookup itself. That the rules feed it the right `packages` patterns and JAR
contents is tested through inference, in test_third_party_namespace_inference.py.
"""

from __future__ import annotations

from pants.engine.addresses import Address
from pants.util.frozendict import FrozenDict
from pants_backend_clojure.clojure_symbol_mapping import ClojureNamespaceMapping, ClojureNamespaceProviders

A = Address("3rdparty/jvm", target_name="a")
B = Address("3rdparty/jvm", target_name="b")
C = Address("3rdparty/jvm", target_name="c")


def providers(
    *, packages: dict[str, list[Address]] | None = None, in_jars: dict[str, list[Address]] | None = None
) -> ClojureNamespaceProviders:
    return ClojureNamespaceProviders.create(packages=packages or {}, in_jars=in_jars or {})


# ===== Namespaces found in JARs =====


def test_namespace_in_a_jar() -> None:
    found = providers(in_jars={"ring.core": [A], "ring.util.codec": [B]})

    assert found.addresses_for_namespace("ring.core") == (A,)
    assert found.addresses_for_namespace("ring.util.codec") == (B,)


def test_jar_namespace_is_matched_exactly() -> None:
    found = providers(in_jars={"ring.util.codec": [A]})

    assert found.addresses_for_namespace("ring") == ()
    assert found.addresses_for_namespace("ring.util") == ()
    assert found.addresses_for_namespace("ring.util.codec.more") == ()
    assert found.addresses_for_namespace("unknown") == ()


def test_namespace_in_two_jars_is_ambiguous() -> None:
    assert providers(in_jars={"shared.core": [B, A]}).addresses_for_namespace("shared.core") == (A, B)


def test_dashes_and_underscores_are_one_namespace() -> None:
    found = providers(packages={"my-lib.**": [A], "other_lib.core": [B]}, in_jars={"jar_lib.core": [C]})

    for namespace in ("my-lib.core", "my_lib.core", "my-lib.some-part", "my_lib.some_part"):
        assert found.addresses_for_namespace(namespace) == (A,), namespace
    assert found.addresses_for_namespace("other-lib.core") == (B,)
    assert found.addresses_for_namespace("jar-lib.core") == (C,)
    assert found.addresses_for_namespace("jar_lib.core") == (C,)


# ===== `packages` patterns =====


def test_exact_pattern_claims_one_namespace() -> None:
    found = providers(packages={"ring.core": [A]})

    assert found.addresses_for_namespace("ring.core") == (A,)
    assert found.addresses_for_namespace("ring") == ()
    assert found.addresses_for_namespace("ring.core.more") == ()
    assert found.addresses_for_namespace("ring.other") == ()


def test_recursive_pattern_claims_the_namespace_and_all_under_it() -> None:
    found = providers(packages={"ring.**": [A]})

    for namespace in ("ring", "ring.core", "ring.middleware.cookies", "ring.a.b.c.d"):
        assert found.addresses_for_namespace(namespace) == (A,), namespace


def test_recursive_pattern_matches_whole_segments() -> None:
    found = providers(packages={"ring.**": [A]})

    assert found.addresses_for_namespace("ringo.core") == ()
    assert found.addresses_for_namespace("other.ring.core") == ()
    assert found.addresses_for_namespace("rin") == ()


def test_claim_wins_over_what_the_jars_hold() -> None:
    found = providers(packages={"clojure.tools.reader.**": [A]}, in_jars={"clojure.tools.reader": [A, B], "clojure.tools.reader.edn": [B]})

    assert found.addresses_for_namespace("clojure.tools.reader") == (A,)
    assert found.addresses_for_namespace("clojure.tools.reader.edn") == (A,)


def test_jars_answer_where_no_pattern_matches() -> None:
    found = providers(packages={"acme.util.**": [A]}, in_jars={"acme.core": [B], "acme.util.strings": [B], "other.core": [C]})

    assert found.addresses_for_namespace("acme.util.strings") == (A,)
    assert found.addresses_for_namespace("acme.core") == (B,)
    assert found.addresses_for_namespace("other.core") == (C,)


def test_pattern_reaches_past_namespaces_other_jars_hold() -> None:
    """`acme.util` is on the way to a namespace in B's jar, which must not hide A's claim to it."""
    found = providers(packages={"acme.**": [A]}, in_jars={"acme.util.strings": [B]})

    assert found.addresses_for_namespace("acme.util") == (A,)
    assert found.addresses_for_namespace("acme.util.strings") == (A,)
    assert found.addresses_for_namespace("acme.util.strings.more") == (A,)


def test_most_specific_pattern_wins() -> None:
    found = providers(packages={"acme.**": [A], "acme.util.**": [B], "acme.io.files": [C]})

    assert found.addresses_for_namespace("acme.core") == (A,)
    assert found.addresses_for_namespace("acme.util") == (B,)
    assert found.addresses_for_namespace("acme.util.strings") == (B,)
    assert found.addresses_for_namespace("acme.io.files") == (C,)
    # An exact pattern claims neither its parent nor what is under it.
    assert found.addresses_for_namespace("acme.io") == (A,)
    assert found.addresses_for_namespace("acme.io.files.more") == (A,)


def test_same_pattern_on_two_artifacts_is_ambiguous() -> None:
    found = providers(packages={"shared.**": [B, A]})

    assert found.addresses_for_namespace("shared") == (A, B)
    assert found.addresses_for_namespace("shared.core") == (A, B)


def test_exact_and_recursive_pattern_on_one_name_claim_it_equally() -> None:
    found = providers(packages={"shared.core": [A], "shared.core.**": [B]})

    assert found.addresses_for_namespace("shared.core") == (A, B)
    assert found.addresses_for_namespace("shared.core.more") == (B,)


def test_artifact_claiming_a_namespace_twice_provides_it_once() -> None:
    found = providers(packages={"shared.core": [A], "shared.core.**": [A], "shared-core.**": [A]})

    assert found.addresses_for_namespace("shared.core") == (A,)


# ===== Resolves =====


def test_each_resolve_has_its_own_providers() -> None:
    mapping = ClojureNamespaceMapping(
        FrozenDict(
            {
                "one": providers(packages={"shared.**": [A]}, in_jars={"shared.core": [A, B]}),
                "two": providers(in_jars={"shared.core": [B, C]}),
            }
        )
    )

    assert mapping.addresses_for_namespace("shared.core", "one") == (A,)
    assert mapping.addresses_for_namespace("shared.other", "one") == (A,)
    assert mapping.addresses_for_namespace("shared.core", "two") == (B, C)
    assert mapping.addresses_for_namespace("shared.other", "two") == ()
    assert mapping.addresses_for_namespace("shared.core", "no-such-resolve") == ()
