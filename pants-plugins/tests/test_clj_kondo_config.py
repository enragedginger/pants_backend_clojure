"""Tests for reading and writing the parts of a clj-kondo `config.edn` that Pants has to know about."""

from __future__ import annotations

import pytest
from pants_backend_clojure.clj_kondo_config import FilePatterns, combined_config, config_for_analysis, parse_config


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ('{:config-paths ["a" "../b"]}', ("a", "../b")),
        ('{:config-paths ["a", "b"], :linters {}}', ("a", "b")),
        ('{:config-paths ^:replace ["a"]}', ("a",)),
        ('^:replace {:config-paths ^{:replace true} ["a"]}', ("a",)),
        ("{:config-paths ^:replace []}", ()),
        ('; {:config-paths ["no"]}\n{:config-paths [; "no"\n "a" #_"no" #_ #_ "no" "no" "b"]}', ("a", "b")),
        ('{#_#_:config-paths ["no"] :config-paths ["a"]}', ("a",)),
        ('{:linters {:config-paths ["no"]}}', ()),
        ('{:note ":config-paths [\\"no\\"]" :config-paths ["a"]}', ("a",)),
        (r'{:config-paths ["with \"quotes\"" "back\\slash"]}', ('with "quotes"', "back\\slash")),
        (r'{:chars [\{ \" \; \newline \\] :config-paths ["a"]}', ("a",)),
        ('{:set #{a "b"} :tagged #inst "2020-01-01" :list (1 -2.5 nil) :config-paths ["a"]}', ("a",)),
        ('{:config-paths ["a"', ()),
        ("{:config-paths}", ()),
        ("{:config-paths nil}", ()),
        ("[:config-paths]", ()),
        ("this is not valid edn {{{", ()),
        ("", ()),
    ],
)
def test_config_paths(config: str, expected: tuple[str, ...]) -> None:
    assert parse_config(config).config_paths == expected


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (r'{:exclude-files "src/a\\.clj"}', FilePatterns(exclude=r"src/a\.clj")),
        ('{:output {:exclude-files ["^a" "b"] :include-files ["c"]}}', FilePatterns(None, ("^a", "b"), ("c",))),
        ('{:exclude-files nil :output "x"}', FilePatterns()),
        ("{:exclude-files", FilePatterns()),
    ],
)
def test_file_patterns(config: str, expected: FilePatterns) -> None:
    assert parse_config(config).patterns == expected


@pytest.mark.parametrize(
    ("patterns", "excluded", "hidden"),
    [
        (FilePatterns(), "", ""),
        (FilePatterns("^test/|b"), "test/a src/b", ""),
        (FilePatterns("^(?!src/)"), "test/a", ""),
        (FilePatterns(r"^(?<directory>src)/b"), "src/b", ""),
        (FilePatterns(None, ("^src/a", "^test")), "", "test/a src/a"),
        (FilePatterns(None, ("b",), ("^src/",)), "", "test/a src/b"),
    ],
)
def test_files_that_patterns_apply_to(patterns: FilePatterns, excluded: str, hidden: str) -> None:
    files = ["test/a", "src/a", "src/b"]
    assert patterns.error is None
    assert [file for file in files if patterns.excludes(file)] == excluded.split()
    assert [file for file in files if patterns.hides_findings_of(file)] == hidden.split()


@pytest.mark.parametrize("pattern", ["*.clj", r"\p{Alpha}", "[a&&b]"])
def test_pattern_that_python_cannot_use(pattern: str) -> None:
    assert FilePatterns(exclude=pattern).error is not None
    assert FilePatterns(output_include=("a", pattern)).error is not None


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ("{}", '{:config-paths ["imports/x/y"] }'),
        ("; {\n #_ {:b} {:a 1}", '; { #_ {:b} {:config-paths ["imports/x/y"] :a 1}'),
        (
            '{:a {:config-paths ["no"]} :config-paths ["b" "c"] :d 1}',
            '{:a {:config-paths ["no"]} :config-paths ["b" "c" "imports/x/y"] :d 1}',
        ),
        ('{:config-paths ^:replace ["b"] :lint-as ^{:replace true} {a/b c/d}}', '{:config-paths ["b" "imports/x/y"] :lint-as {a/b c/d}}'),
        ('^:replace {:a "^:b" :c \\^ #_^:d :e}', '{:config-paths ["imports/x/y"] :a "^:b" :c \\^ #_ :e}'),
        ("{:auto-load-configs false}", "{:auto-load-configs false}"),
        ("", '{:config-paths ["imports/x/y"] }'),
        ("; {}\n #_{:a 1} ; b", '{:config-paths ["imports/x/y"] }'),
        ("{:auto-load-configs true}", '{:config-paths ["imports/x/y"] :auto-load-configs true}'),
        ("{:config-paths nil}", '{:config-paths ["imports/x/y"]}'),
        ('{:config-paths ["imports/x/y" "b"]}', '{:config-paths ["imports/x/y" "b"]}'),
        ('{:config-paths "b"}', '{:config-paths "b"}'),
        ("{:not edn", "{:not edn"),
        ('#include "other.edn"', '#include "other.edn"'),
    ],
)
def test_config_for_analysis(config: str, expected: str) -> None:
    changed = config_for_analysis(config, ["imports/x/y"])

    assert changed.split() == expected.split()


def test_combined_config() -> None:
    config = combined_config(["../../.clj-kondo", 'odd"name'])

    parsed = parse_config(config)
    assert parsed.config_paths == ("../../.clj-kondo", 'odd"name')
    assert parsed.patterns.excludes("a/.clj-kondo/hooks/b.clj")
    assert not parsed.patterns.excludes("a/x.clj-kondo/b.clj")
    assert parse_config(combined_config([], exclude="^x|y")).patterns.exclude == r"(?:^|/)\.clj-kondo/|(?:^x|y)"
