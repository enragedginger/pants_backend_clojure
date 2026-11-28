"""Subsystem for cljfmt, the Clojure code formatter."""

from __future__ import annotations

from pants.core.util_rules.external_tool import ExternalTool, ExternalToolError
from pants.engine.platform import Platform
from pants.option.option_types import ArgsListOption, BoolOption, SkipOption


class Cljfmt(ExternalTool):
    """Clojure code formatter (cljfmt).

    cljfmt is a tool for formatting Clojure code idiomatically. It detects and fixes
    formatting errors in Clojure code based on the Clojure Style Guide.

    See https://github.com/weavejester/cljfmt for more information.
    """

    options_scope = "cljfmt"
    name = "cljfmt"
    help = "Format Clojure code using cljfmt."

    default_version = "0.16.2"
    default_known_versions = [
        # Linux amd64 (static build)
        "0.16.2|linux_x86_64|e653468a7d8e0f23b6344d0c4ea1446eb6072b46ff0f87675ccbe6f43b987cc6|10564293",
        # Linux aarch64
        "0.16.2|linux_arm64|89ee200174443ca1a3a1eb175c29e8b7676e7cbeb10912d013873af810c6868a|11261773",
        # macOS aarch64 (Apple Silicon)
        "0.16.2|macos_arm64|e59d2d0f3f62829b3f54ad302b34d39a363d447c10af9a09e90c4c27abb0d89d|10613688",
    ]

    skip = SkipOption("fmt", "lint")

    config_discovery = BoolOption(
        default=True,
        help=(
            "If true, cljfmt runs with the configuration file at the root of the repository: "
            "`.cljfmt.edn`, or else `cljfmt.edn`. A config written as code (`.cljfmt.clj`, "
            "`cljfmt.clj`) is not read by the cljfmt binary that Pants runs."
            "\n\n"
            "Only a file at the root is used, and it applies to every file that is formatted. "
            "A config file in a subdirectory is not given to cljfmt and has no effect, so there "
            "are no rules for one directory alone."
            "\n\n"
            "A config file whose name starts with a dot needs nothing in `[GLOBAL].pants_ignore`: "
            "Pants ignores directories whose names start with a dot, not files."
        ),
    )

    args = ArgsListOption(example="--sort-ns-references")

    def generate_url(self, plat: Platform) -> str:
        """Generate download URL for the cljfmt native binary.

        Args:
            plat: The platform to download for.

        Returns:
            The download URL for the specified platform.

        Raises:
            ValueError: If the platform is not supported.
        """
        # Map Pants platform names to cljfmt release artifact names. These are the platforms
        # cljfmt publishes a binary for; there is none for Intel Macs.
        platform_mapping = {
            "linux_x86_64": "linux-amd64-static",
            "linux_arm64": "linux-aarch64",
            "macos_arm64": "darwin-aarch64",
        }

        platform_str = platform_mapping.get(plat.value)
        if not platform_str:
            raise ExternalToolError(
                f"There is no cljfmt binary for the platform {plat.value}: cljfmt publishes one for "
                f"{', '.join(platform_mapping.keys())}. To leave formatting out on this platform, set `[cljfmt].skip = true`."
            )

        version = self.version
        return f"https://github.com/weavejester/cljfmt/releases/download/{version}/cljfmt-{version}-{platform_str}.tar.gz"

    def generate_exe(self, _plat: Platform) -> str:
        """Generate the path to the executable.

        The executable is always named 'cljfmt' after extraction from the tar.gz.
        It is returned with a "./" prefix (the Pants convention for external tools)
        so that argv[0] resolves relative to the sandbox working directory. Pants
        runs the process with PATH="" (see process_execution local runner), so a
        bare name would be subject to platform-dependent PATH resolution and can
        fail to start the binary under local execution on some platforms.

        Args:
            _plat: The platform (unused, executable name is the same for all platforms).

        Returns:
            The sandbox-relative path to the executable.
        """
        return "./cljfmt"
