"""Starting a JVM in the workspace: what `pants repl` and `pants run` have in common.

Such a process runs in the build root, not in a sandbox. What Pants provides for it (the JDK, the
JARs) is in another directory, which Pants names when it starts the process: until then it is
written `{chroot}`.
"""

from __future__ import annotations

from pants.core.util_rules.system_binaries import BashBinary
from pants.jvm.jdk_rules import JdkEnvironment

CHROOT = "{chroot}"


def java_command(bash: BashBinary, jdk: JdkEnvironment) -> tuple[str, ...]:
    """The start of the command line: the `java` of `jdk`, by the script that sets the JDK up."""
    return (bash.path, f"{CHROOT}/{jdk.jdk_preparation_script}", f"{CHROOT}/{jdk.java_home}/bin/java")


def java_env(jdk: JdkEnvironment) -> dict[str, str]:
    """The environment of the process: the JDK's, with what it says of Pants' directory made to fit.

    This follows `pants.jvm.run._post_process_jvm_process`.
    """
    env = {**jdk.env, "PANTS_INTERNAL_ABSOLUTE_PREFIX": f"{CHROOT}/"}
    for key, value in env.items():
        # Only the variables that name a place in Coursier's cache: `COURSIER_MAVEN_SETTINGS=false`
        # is no path.
        if key.startswith("COURSIER") and value.startswith(jdk.coursier.cache_dir):
            env[key] = f"{CHROOT}/{value}"
    return env
