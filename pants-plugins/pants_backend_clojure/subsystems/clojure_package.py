"""Options for building a `clojure_deploy_jar`."""

from __future__ import annotations

from pants.option.option_types import IntOption, StrListOption
from pants.option.subsystem import Subsystem
from pants.util.strutil import softwrap


class ClojurePackageSubsystem(Subsystem):
    options_scope = "clojure-package"
    help = "Building a `clojure_deploy_jar`: compiling the application ahead of time, and putting the jar together."

    jvm_options = StrListOption(
        help=softwrap(
            """
            List of JVM options for the JVM that builds a `clojure_deploy_jar`, such as `-Xmx4g` or
            `-Xss4m`. They are added to those of `[jvm].global_options`.

            Compiling a large application takes memory. The heap of this JVM is not set by
            `[GLOBAL].process_per_child_memory_usage`, as that of others that Pants starts: set it here,
            with `-Xmx`. Without it the JVM takes its own default, a quarter of the memory of the machine, or
            of the container.

            Clojure's own compiler options are not set this way: a `-Dclojure.compiler...` property
            has no effect on the jar. For direct linking there is the `direct_linking` field of the target.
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
