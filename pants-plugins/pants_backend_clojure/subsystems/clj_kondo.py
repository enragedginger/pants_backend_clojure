"""clj-kondo subsystem for linting Clojure code."""

from __future__ import annotations

from pants.core.util_rules.external_tool import ExternalTool
from pants.engine.platform import Platform
from pants.option.option_types import ArgsListOption, BoolOption, SkipOption
from pants.util.frozendict import FrozenDict

# The environment for every clj-kondo process.
#
# Besides the `.clj-kondo/` directory it runs in, clj-kondo reads a configuration of the
# user's own, from `$XDG_CONFIG_HOME/clj-kondo` or else from `.config/clj-kondo` in the home
# directory, which it finds without the help of `$HOME`. A process's result must not depend
# on a file in somebody's home directory: Pants caches it, and may share it. The variable is
# therefore set, to a directory that does not exist.
CLJ_KONDO_ENV = FrozenDict({"XDG_CONFIG_HOME": "__no_clj_kondo_config_home"})


class CljKondo(ExternalTool):
    """Clojure linter (clj-kondo).

    clj-kondo is a linter for Clojure code that sparks joy. It performs
    static analysis on Clojure, ClojureScript, and EDN to detect potential
    errors without executing code.

    Homepage: https://github.com/clj-kondo/clj-kondo
    """

    options_scope = "clj-kondo"
    name = "clj-kondo"
    help = "Lint Clojure code using clj-kondo."

    default_version = "2026.01.19"
    default_known_versions = [
        "2026.01.19|linux_x86_64|4a4e7bde622b0bd8c4fd368d3a8584690faa007f3ce72255ae63d4090f0e7c92|19754577",
        "2026.01.19|linux_arm64|49b96cfe3d27528b50074226d10b3327412345e5b58d838157177bba45243f3a|19676029",
        "2026.01.19|macos_x86_64|9b89f0265ccf8c6cdcb083708a07af5b4a29047ecae4d322646871dccd5640f5|18114413",
        "2026.01.19|macos_arm64|911f3803be075d59172cb92f0d39aea077fc7550dcdc4e8c946d61552fa51a12|18433094",
    ]

    skip = SkipOption("lint")

    config_discovery = BoolOption(
        default=True,
        help=(
            "If true, clj-kondo runs with the repository's `.clj-kondo/` directory: its "
            "`config.edn`, its hooks, and any library configuration committed there, and with the "
            "directories in the repository that `:config-paths` in its `config.edn` names. Where a "
            "library's configuration is committed, that copy is used and not the one the "
            "library ships.\n\n"
            "Note: You must tell Pants to include `.clj-kondo` directories by "
            'adding `"!.clj-kondo/"` to `[GLOBAL].pants_ignore.add` in your '
            "`pants.toml`, since Pants ignores dotfile directories by default. Until you do, "
            "your own configuration is not seen, and linting runs with clj-kondo's defaults "
            "and with what the libraries ship."
        ),
    )

    nearest_config = BoolOption(
        default=True,
        help=(
            "If true, each file is linted with the nearest `.clj-kondo/config.edn` above it, so that a "
            "module can have a configuration of its own. The configurations further up do not count for "
            "it. To share one, name its directory in `:config-paths`. If false, all files are linted with "
            "the configuration at the root of the repository.\n\n"
            'Pants only sees the configuration of modules if `[GLOBAL].pants_ignore.add` has `"!.clj-kondo/"`. '
            'With `"!/.clj-kondo/"`, it only sees that of the root.\n\n'
            "Has no effect if `config_discovery` is false, or if `args` has `--config-dir`."
        ),
    )

    args = ArgsListOption(
        example="--fail-level error",
        extra_help=(
            "Options that would keep clj-kondo from linting, or from the cache Pants gives it, are refused: "
            "`--dependencies`, `--skip-lint`, `--cache` and `--cache-dir`."
        ),
    )

    use_classpath = BoolOption(
        default=True,
        advanced=True,
        help=(
            "Let clj-kondo know the third-party dependencies of the code it lints. Before "
            "linting, every JAR in the resolve's lockfile is analysed. A call into a library is "
            "then checked against the library (the number of arguments, whether the var exists "
            "or is private), and the clj-kondo configuration that libraries ship for their own "
            "macros takes effect.\n\n"
            "The JARs are analysed again only when the lockfile, your `.clj-kondo/` directory "
            "or the clj-kondo version changes; Pants caches the result. It takes a few seconds "
            "for a small resolve and under a minute for a thousand JARs.\n\n"
            "If false, files are linted with no knowledge of dependencies: calls into them are "
            "not checked, and macros that need a library's configuration are not understood. "
            "Calls between your own namespaces are checked either way."
        ),
    )

    library_configs_only = BoolOption(
        default=False,
        advanced=True,
        help=(
            "If true, `use_classpath` takes from the JARs only the clj-kondo configuration that "
            "libraries ship, and does not analyse their code. Macros that need a library's "
            "configuration are then understood, but calls into libraries are not checked. That is "
            "what a project gets that runs `clj-kondo --copy-configs --skip-lint` on its classpath "
            "and then lints its own code, so it helps to match such a setup when moving to Pants.\n\n"
            "Has no effect if `use_classpath` is false."
        ),
    )

    single_analysis_pass = BoolOption(
        default=False,
        advanced=True,
        help=(
            "Makes linting after an edit faster in a large repository whose macros have clj-kondo "
            "configuration in their metadata (`:clj-kondo/lint-as` and the like). Without such "
            "macros, this has no effect.\n\n"
            "clj-kondo applies such configuration only from its next run on, so by default Pants has it "
            "analyse all first-party files twice before linting. If this is true, only the few files "
            "with such macros are analysed first, and then all files, usually once.\n\n"
            "The second pass has another use, which gets lost: it knows what the first one found out "
            "about other namespaces. Do not turn this on if a `.clj` file has, or a hook generates, a "
            "`:refer :all` or a `use` of one of your own namespaces, if `:lint-as` has clj-kondo read a macro as "
            "`clojure.core/use`, or if a hook generates definitions from what `ns-analysis` returns. "
            "Pants does not check this, and findings can then be wrong or missing. Hooks that only use "
            "`ns-analysis` to report findings are fine."
        ),
    )

    @property
    def uses_nearest_config(self) -> bool:
        config_dir_is_given = any(arg.split("=")[0] == "--config-dir" for arg in self.args)
        return self.config_discovery and self.nearest_config and not config_dir_is_given

    def generate_url(self, plat: Platform) -> str:
        """Generate download URL for clj-kondo binary."""
        platform_mapping = {
            "linux_x86_64": "linux-amd64",
            "linux_arm64": "linux-aarch64",
            "macos_x86_64": "macos-amd64",
            "macos_arm64": "macos-aarch64",
        }
        platform_str = platform_mapping.get(plat.value)
        if not platform_str:
            raise ValueError(f"Unsupported platform: {plat.value}")

        version = self.version
        return f"https://github.com/clj-kondo/clj-kondo/releases/download/v{version}/clj-kondo-{version}-{platform_str}.zip"

    def generate_exe(self, _plat: Platform) -> str:
        """The path to the executable after extraction.

        Returned with a "./" prefix (the Pants convention for external tools) so
        that argv[0] resolves relative to the sandbox working directory. Pants runs
        the process with PATH="" (see process_execution local runner), so a bare
        name would be subject to platform-dependent PATH resolution and can fail to
        start the binary under local execution on some platforms.
        """
        return "./clj-kondo"
