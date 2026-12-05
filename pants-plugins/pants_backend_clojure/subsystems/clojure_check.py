"""Subsystem for the Clojure check goal."""

from __future__ import annotations

from pants.option.option_types import BoolOption, IntOption, SkipOption, StrListOption
from pants.option.subsystem import Subsystem
from pants.util.strutil import softwrap


class ClojureCheckSubsystem(Subsystem):
    options_scope = "clojure-check"
    name = "Clojure check"
    help = softwrap(
        """
        Options for checking Clojure compilation via namespace loading.

        The check goal validates that Clojure source code compiles correctly without
        producing artifacts. It loads each target's code: a namespace is required, and a file
        with no `ns` form is loaded by its path. Loading runs top-level forms; see `timeout`
        and the `skip_clojure_check` field.
        """
    )

    skip = SkipOption("check")

    use_aot = BoolOption(
        default=False,
        help=softwrap(
            """
            Use AOT compilation instead of namespace loading for checking.

            Namespace loading (default) is faster and sufficient for most cases.
            AOT compilation is more thorough and validates :gen-class and other
            AOT-specific features, but is slower.
            """
        ),
    )

    fail_on_warnings = BoolOption(
        default=False,
        help=softwrap(
            """
            Treat Clojure compilation warnings as errors.

            When enabled, warnings such as reflection warnings will cause the check to fail.
            """
        ),
    )

    timeout = IntOption(
        default=None,
        help=softwrap(
            """
            The number of seconds a target may take to load before `check` stops it and
            reports a failure. The time includes starting the JVM and Clojure. By default,
            and with 0, there is no limit.

            Checking a target loads its code, which runs its top-level forms. A form that
            never returns (one that starts a server, waits for input or sleeps) would
            otherwise hang `pants check`. If a target is not meant to be loaded at all, set
            `skip_clojure_check=True` on it instead.
            """
        ),
    )

    jvm_options = StrListOption(
        help=softwrap(
            """
            List of JVM options to pass to the JVM that loads the code of a target, such as
            `-Dclojure.compiler.direct-linking=true`.

            Options set here will be added to those set in `[jvm].global_options`. Please
            check the documentation for the `jvm` subsystem to see what values are accepted here.
            """
        ),
        advanced=True,
    )
