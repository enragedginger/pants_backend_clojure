"""Tests for reading `:config-paths` out of a clj-kondo `config.edn`."""

from __future__ import annotations

import pytest
from pants_backend_clojure.clj_kondo_config import config_paths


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
    assert config_paths(config) == expected
