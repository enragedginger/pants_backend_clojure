"""Subsystem for Clojure tools.build integration."""

from __future__ import annotations

from dataclasses import dataclass

from pants.core.goals.generate_lockfiles import DEFAULT_TOOL_LOCKFILE
from pants.core.goals.resolves import ExportableTool
from pants.engine.rules import collect_rules, rule
from pants.engine.unions import UnionRule
from pants.jvm.resolve import jvm_tool
from pants.jvm.resolve.coursier_fetch import (
    ToolClasspath,
    ToolClasspathRequest,
    materialize_classpath_for_tool,
)
from pants.jvm.resolve.jvm_tool import GenerateJvmLockfileFromTool, JvmToolBase
from pants.option.option_types import IntOption, StrListOption
from pants.util.meta import classproperty
from pants.util.strutil import softwrap

_REPOSITORY = "https://github.com/enragedginger/pants_backend_clojure"


class ToolsBuildSubsystem(JvmToolBase):
    """Configuration for Clojure tools.build.

    A JVM tool as Pants has them: its JARs are those of a lockfile, each with its checksum, and
    not whatever a resolve of the day comes to. The lockfile for the default version is shipped
    with the plugin.
    """

    options_scope = "clojure-tools-build"
    name = "tools.build"
    help = softwrap(
        """
        Configuration for Clojure tools.build, which is used for AOT compilation
        and uberjar creation.

        tools.build is the official Clojure build library that handles AOT compilation
        and uberjar packaging. This backend delegates to tools.build for these tasks,
        ensuring correct handling of complex AOT scenarios like protocol classes,
        macro-generated classes, and transitive compilation.
        """
    )

    default_version = "0.10.11"
    default_artifacts = ("io.github.clojure:tools.build:{version}",)
    default_lockfile_resource = ("pants_backend_clojure.subsystems", "tools_build.lock")

    @classproperty
    def default_lockfile_url(cls) -> str:
        # What the help of `lockfile` links to. Pants' own would look for the file in Pants.
        return f"{_REPOSITORY}/blob/main/pants-plugins/pants_backend_clojure/subsystems/{cls.default_lockfile_resource[1]}"

    compile_jvm_options = StrListOption(
        help=softwrap(
            """
            List of JVM options for the JVM that compiles a `clojure_deploy_jar` ahead of time, such
            as `-Xmx4g` or `-Xss4m`.

            There are two JVMs in a build. tools.build runs in one, which Pants starts: its
            options are `[clojure-tools-build].jvm_options`, and its heap is set by
            `[GLOBAL].process_per_child_memory_usage`. To compile, tools.build starts another, with
            the application's classpath. That one is not Pants' to size, and compiling a large
            application is what needs memory: set its heap here, with `-Xmx`. Without it the JVM
            takes its own default, a quarter of the machine's memory (of the container's, in one).

            Options set here are added to those set in `[jvm].global_options`.

            Clojure's own compiler options are not set this way: tools.build gives the compiler
            its options itself, and a `-Dclojure.compiler...` property is not looked at. For
            direct linking there is the `direct_linking` field of the target.
            """
        ),
        advanced=True,
    )

    timeout = IntOption(
        default=600,
        help=softwrap(
            """
            The number of seconds a `clojure_deploy_jar` may take to build: compiling the
            application ahead of time, and putting the jar together. A build that takes
            longer is stopped and fails.

            Compiling loads every namespace the application requires, so a form at the top
            level of one of them that never returns (one that starts a server, say) is what
            this guards against. Raise it for an application that is simply large; 0 means
            no limit.
            """
        ),
    )


@dataclass(frozen=True)
class ToolsBuildClasspathRequest:
    """Request to get the tools.build classpath."""

    pass


@rule(desc="Fetch tools.build classpath")
async def get_tools_build_classpath(
    request: ToolsBuildClasspathRequest,
    tools_build: ToolsBuildSubsystem,
) -> ToolClasspath:
    """The JARs of tools.build, as its lockfile has them."""
    # The lockfile shipped with the plugin is for the default version. With another version and
    # no lockfile for it, Pants would say that the lockfile "was generated with different
    # requirements than are currently set via `[clojure-tools-build].artifacts`", of an option
    # the user never set. This says what was set and what to do.
    if tools_build.lockfile == DEFAULT_TOOL_LOCKFILE and tools_build.version != tools_build.default_version:
        raise ValueError(
            softwrap(
                f"""
                `[clojure-tools-build].version` is set to {tools_build.version}, and the lockfile that
                comes with the plugin is for tools.build {tools_build.default_version}. A lockfile is what
                says which JARs tools.build is made of, so another version needs one of its own.

                Set `[clojure-tools-build].lockfile` to a path in the repository, such as
                `locks/tools-build.lock`, and run `pants generate-lockfiles --resolve=clojure-tools-build`.
                Or leave `version` unset to use {tools_build.default_version}.
                """
            )
        )
    return await materialize_classpath_for_tool(ToolClasspathRequest(lockfile=GenerateJvmLockfileFromTool.create(tools_build)))


def rules():
    return [
        *collect_rules(),
        *jvm_tool.rules(),
        UnionRule(ExportableTool, ToolsBuildSubsystem),
    ]
