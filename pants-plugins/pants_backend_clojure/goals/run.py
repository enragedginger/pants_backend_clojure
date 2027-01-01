"""`pants run` of a `clojure_deploy_jar`: package the jar, and start it with the JDK that Pants manages."""

from __future__ import annotations

from pants.core.goals.run import RunRequest
from pants.core.util_rules.system_binaries import BashBinary
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.jvm.jdk_rules import JdkRequest, prepare_jdk_environment
from pants.util.logging import LogLevel

from pants_backend_clojure.goals import package
from pants_backend_clojure.goals.package import ClojureDeployJarFieldSet, package_clojure_deploy_jar
from pants_backend_clojure.workspace_jvm import CHROOT, java_command, java_env


@rule(desc="Prepare to run Clojure deploy jar", level=LogLevel.DEBUG)
async def run_clojure_deploy_jar(field_set: ClojureDeployJarFieldSet, bash: BashBinary) -> RunRequest:
    """`java -jar` of the packaged jar. The arguments of the command line follow, which Pants adds.

    With `-jar`, the class to start is the one the jar's manifest names, and that is where the
    build put it: a `:gen-class` can give it any name. What runs here is what runs where the jar
    is deployed; things the target leaves out as `provided` are missing here as well.

    `[jvm].global_options` are given to the JVM. Its heap is left to the JVM, as it is for a REPL:
    the limit that Pants has for the processes of a build is not one for the application.
    """
    built, jdk = await concurrently(
        package_clojure_deploy_jar(field_set, **implicitly()),
        prepare_jdk_environment(**implicitly({JdkRequest.from_field(field_set.jdk): JdkRequest})),
    )
    [artifact] = built.artifacts
    return RunRequest(
        digest=built.digest,
        args=(*java_command(bash, jdk), *jdk.global_jvm_options, "-jar", f"{CHROOT}/{artifact.relpath}"),
        extra_env=java_env(jdk),
        immutable_input_digests=jdk.immutable_input_digests,
        append_only_caches=jdk.append_only_caches,
    )


def rules():
    return [
        *collect_rules(),
        *package.rules(),
        *ClojureDeployJarFieldSet.rules(),
    ]
