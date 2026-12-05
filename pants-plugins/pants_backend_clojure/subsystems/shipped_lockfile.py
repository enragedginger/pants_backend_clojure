"""JVM tools whose lockfile comes with the plugin.

A JVM tool as Pants has them is made of the JARs of a lockfile, each with its checksum, and not
of whatever a resolve of the day comes to. The lockfile for a tool's default version is shipped
with the plugin, as a resource of this package.
"""

from __future__ import annotations

from pants.core.goals.generate_lockfiles import DEFAULT_TOOL_LOCKFILE
from pants.jvm.resolve.coursier_fetch import ToolClasspathRequest
from pants.jvm.resolve.jvm_tool import GenerateJvmLockfileFromTool, JvmToolBase
from pants.util.strutil import softwrap

_REPOSITORY = "https://github.com/enragedginger/pants_backend_clojure"

# The package the lockfiles are resources of: `default_lockfile_resource = (SHIPPED_LOCKFILES, <file name>)`.
SHIPPED_LOCKFILES = "pants_backend_clojure.subsystems"


def shipped_lockfile_url(file_name: str) -> str:
    """What the help of a tool's `lockfile` option links to, for the lockfile of that name in this
    package. Pants' own would look for the file in Pants."""
    return f"{_REPOSITORY}/blob/main/pants-plugins/pants_backend_clojure/subsystems/{file_name}"


def classpath_request_of(tool: JvmToolBase) -> ToolClasspathRequest:
    """The request for a tool's JARs, as its lockfile has them.

    The lockfile shipped with the plugin is for the default version. With another version and no
    lockfile for it, Pants would say that the lockfile "was generated with different requirements
    than are currently set via `[<scope>].artifacts`", of an option the user never set. This says
    what was set and what to do.
    """
    scope = tool.options_scope
    # What the tool is called: each of the plugin's tools has a `name`, which `JvmToolBase` does not declare.
    name = getattr(tool, "name", scope)
    if tool.lockfile == DEFAULT_TOOL_LOCKFILE and tool.version != tool.default_version:
        raise ValueError(
            softwrap(
                f"""
                `[{scope}].version` is set to {tool.version}, and the lockfile that comes with the
                plugin is for {name} {tool.default_version}. A lockfile is what says which JARs
                {name} is made of, so another version needs one of its own.

                Set `[{scope}].lockfile` to a path in the repository, such as `locks/{scope}.lock`,
                and run `pants generate-lockfiles --resolve={scope}`. Or leave `version` unset to
                use {tool.default_version}.
                """
            )
        )
    return ToolClasspathRequest(lockfile=GenerateJvmLockfileFromTool.create(tool))
