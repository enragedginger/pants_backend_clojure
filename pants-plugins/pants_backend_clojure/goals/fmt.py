"""Formatter for Clojure code using cljfmt."""

from __future__ import annotations

from pants.core.goals.fmt import FmtResult, FmtTargetsRequest
from pants.core.util_rules.config_files import ConfigFilesRequest, find_config_file
from pants.core.util_rules.external_tool import (
    download_external_tool,
)
from pants.core.util_rules.partitions import PartitionerType
from pants.engine.fs import CreateDigest, FileContent, MergeDigests
from pants.engine.intrinsics import create_digest, merge_digests
from pants.engine.platform import Platform
from pants.engine.process import Process, execute_process_or_raise
from pants.engine.rules import collect_rules, implicitly, rule
from pants.util.logging import LogLevel
from pants.util.strutil import pluralize

from pants_backend_clojure.subsystems.cljfmt import Cljfmt
from pants_backend_clojure.target_types import CljfmtFieldSet


class CljfmtRequest(FmtTargetsRequest):
    field_set_type = CljfmtFieldSet
    tool_subsystem = Cljfmt  # type: ignore[assignment]
    partitioner_type = PartitionerType.DEFAULT_SINGLE_PARTITION


# The config files that cljfmt reads, in the order in which it prefers them. It knows two more
# names, `.cljfmt.clj` and `cljfmt.clj`, for a config that is code. The cljfmt binary run here
# does not read those, with or without `--read-clj-config-files`.
_CONFIG_FILES = (".cljfmt.edn", "cljfmt.edn")

# The config file that cljfmt is given when the repository has none: see `cljfmt_fmt`.
_NO_CONFIG = _CONFIG_FILES[0]

# How cljfmt's stdout begins when it has printed its usage text or its version.
_NOT_FORMATTING = ("Usage:", "cljfmt ")


@rule(desc="Format with cljfmt", level=LogLevel.DEBUG)
async def cljfmt_fmt(
    request: CljfmtRequest.Batch,
    cljfmt: Cljfmt,
    platform: Platform,
) -> FmtResult:
    """Format Clojure source files using cljfmt.

    This rule downloads the cljfmt native binary, finds any config files,
    and runs `cljfmt fix` on the source files.
    """
    # Download cljfmt binary
    downloaded_cljfmt = await download_external_tool(cljfmt.get_request(platform))

    # Find config files if discovery is enabled
    config_files = await find_config_file(
        ConfigFilesRequest(
            discovery=cljfmt.config_discovery,
            check_existence=list(_CONFIG_FILES),
        ),
    )

    # cljfmt looks for a config file in the directory it runs in, and failing that in every
    # directory above it. Above the directory this process runs in there is only the machine:
    # a config file there would format the same code differently from one machine to the next,
    # and Pants would keep the result as if it were the code's alone. So where the repository
    # gives no config, cljfmt is given an empty one, which is its defaults, and looks no further.
    config_digest = config_files.snapshot.digest
    if not config_files.snapshot.files:
        config_digest = await create_digest(CreateDigest([FileContent(_NO_CONFIG, b"{}\n")]))

    # Merge all input files: source files + cljfmt binary + config files
    input_digest = await merge_digests(
        MergeDigests(
            [
                request.snapshot.digest,
                downloaded_cljfmt.digest,
                config_digest,
            ]
        ),
    )

    # Build command line: cljfmt fix [args] [files]
    # The "fix" command modifies files in place
    argv = [
        downloaded_cljfmt.exe,
        "fix",
        *cljfmt.args,
        *request.snapshot.files,
    ]

    # Execute cljfmt, raising if it exits non-zero. As of cljfmt 0.16.2 it does so for a file it
    # cannot parse (exit 2), an argument it rejects and a config file it cannot read (exit 1).
    # A FmtResult cannot say "failed", and Pants treats every FmtResult as a success (see
    # `_do_fix` in pants.core.goals.fix), so without raising those cases would be reported as
    # "made no changes" by `fmt` and as a pass by `lint`. cljfmt does format the other files of a
    # batch that holds an unparseable one; raising gives that work up in order to report the file.
    result = await execute_process_or_raise(
        **implicitly(
            Process(
                argv=argv,
                input_digest=input_digest,
                output_files=request.snapshot.files,
                description=f"Run cljfmt on {pluralize(len(request.snapshot.files), 'file')}.",
                level=LogLevel.DEBUG,
            )
        )
    )

    # When it formats, cljfmt writes what it has to say to stderr. What it writes to stdout is
    # its usage text or its version, and then it has formatted nothing and exited 0.
    stdout = result.stdout.decode(errors="replace")
    if stdout.startswith(_NOT_FORMATTING):
        raise ValueError(
            f"cljfmt formatted nothing: it printed its version or usage text and stopped. `[cljfmt].args` is "
            f"{list(cljfmt.args)!r}; an option there that asks for exactly that, such as `--help` or `--version`, "
            "does it. Remove the option.\n\n"
            f"cljfmt's output:\n{stdout}"
        )

    return await FmtResult.create(request, result)


def rules():
    return [
        *collect_rules(),
        *CljfmtRequest.rules(),
    ]
