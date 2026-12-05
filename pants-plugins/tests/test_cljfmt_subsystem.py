"""Tests for where the cljfmt binary is downloaded from."""

from __future__ import annotations

import pytest
from pants.core.util_rules.external_tool import ExternalToolError
from pants.engine.platform import Platform
from pants.testutil.option_util import create_subsystem
from pants_backend_clojure.subsystems.cljfmt import Cljfmt


def _cljfmt() -> Cljfmt:
    return create_subsystem(Cljfmt, version=Cljfmt.default_version)


def _platforms_with_a_known_version() -> set[str]:
    return {entry.split("|")[1] for entry in Cljfmt.default_known_versions}


@pytest.mark.parametrize(
    "platform, asset",
    [
        (Platform.linux_x86_64, "cljfmt-0.16.2-linux-amd64-static.tar.gz"),
        (Platform.linux_arm64, "cljfmt-0.16.2-linux-aarch64.tar.gz"),
        (Platform.macos_arm64, "cljfmt-0.16.2-darwin-aarch64.tar.gz"),
    ],
)
def test_download_url_names_the_asset_that_cljfmt_publishes(platform: Platform, asset: str) -> None:
    assert _cljfmt().generate_url(platform) == f"https://github.com/weavejester/cljfmt/releases/download/0.16.2/{asset}"


def test_every_platform_with_a_download_has_a_known_version_and_the_other_way_round() -> None:
    """A platform that can be mapped to an asset but has no checksum here could never be used."""
    with_a_url = set()
    for platform in Platform:
        try:
            _cljfmt().generate_url(platform)
        except ExternalToolError:
            continue
        with_a_url.add(platform.value)

    assert with_a_url == _platforms_with_a_known_version()


def test_platform_without_a_cljfmt_binary_is_refused_and_told_why() -> None:
    """cljfmt publishes no binary for Intel Macs."""
    with pytest.raises(ExternalToolError) as raised:
        _cljfmt().generate_url(Platform.macos_x86_64)

    message = str(raised.value)
    assert "macos_x86_64" in message
    assert "no cljfmt binary" in message
    assert "linux_x86_64, linux_arm64, macos_arm64" in message
