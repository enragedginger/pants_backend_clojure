"""Formatter for Clojure code using cljfmt."""

from __future__ import annotations

from pants.core.goals.fmt import FmtResult, FmtTargetsRequest
from pants.core.util_rules.config_files import ConfigFilesRequest, find_config_file
from pants.core.util_rules.external_tool import (
    download_external_tool,
)
from pants.core.util_rules.partitions import PartitionerType
from pants.engine.fs import MergeDigests
from pants.engine.intrinsics import merge_digests
from pants.engine.platform import Platform
from pants.engine.process import Process, execute_process_or_raise
from pants.engine.rules import collect_rules, implicitly, rule
from pants.util.logging import LogLevel
from pants.util.strutil import pluralize

from pants_backend_clojure.subsystems.cljfmt import Cljfmt
from pants_backend_clojure.target_types import CljfmtFieldSet


class CljfmtRequest(FmtTargetsRequest):
    field_set_type = CljfmtFieldSet
    tool_subsystem = Cljfmt
    partitioner_type = PartitionerType.DEFAULT_SINGLE_PARTITION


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
            check_existence=[".cljfmt.edn", ".cljfmt.clj", "cljfmt.edn", "cljfmt.clj"],
        ),
    )

    # Merge all input files: source files + cljfmt binary + config files
    input_digest = await merge_digests(
        MergeDigests(
            [
                request.snapshot.digest,
                downloaded_cljfmt.digest,
                config_files.snapshot.digest,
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

    return await FmtResult.create(request, result)


def rules():
    return [
        *collect_rules(),
        *CljfmtRequest.rules(),
    ]
