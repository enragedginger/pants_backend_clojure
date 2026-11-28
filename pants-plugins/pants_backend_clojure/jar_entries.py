"""Listing the entries of a JAR.

Which namespaces a JAR provides is read from its entry paths (see `utils.jar_analyzer`).
Dependency inference needs that for the JARs of a resolve, and packaging for the JARs that
`provided` leaves out.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass

from pants.core.util_rules.system_binaries import UnzipBinary
from pants.engine.fs import Digest
from pants.engine.intrinsics import execute_process, get_digest_contents
from pants.engine.process import Process
from pants.engine.rules import collect_rules, implicitly, rule
from pants.util.logging import LogLevel


@dataclass(frozen=True)
class JarEntriesRequest:
    """Request for the entry paths of the JAR `filename` in `digest`."""

    digest: Digest
    filename: str


@dataclass(frozen=True)
class JarEntries:
    """The entry paths of a JAR, or why they could not be read."""

    entries: tuple[str, ...]
    error: str | None = None


@rule(desc="List the entries of a JAR", level=LogLevel.DEBUG)
async def list_jar_entries(request: JarEntriesRequest, unzip: UnzipBinary) -> JarEntries:
    """List a JAR's entries with `unzip`, in a process, so that the list is cached like any other.

    A process result is kept across pantsd restarts, keyed here by the JAR's digest, and the JAR
    itself never has to be loaded into this Python process. A JAR is listed again only when it
    changes.
    """
    result = await execute_process(
        Process(
            # -Z1: zipinfo mode, one entry name per line and nothing else.
            argv=[unzip.path, "-Z1", request.filename],
            input_digest=request.digest,
            description=f"List the entries of {request.filename}",
            level=LogLevel.DEBUG,
        ),
        **implicitly(),
    )
    if result.exit_code == 0:
        # One name per line. Not `splitlines`, which would also split a name at other characters.
        return JarEntries(tuple(name for name in result.stdout.decode(errors="replace").split("\n") if name))

    # `unzip` also fails on a JAR with no entries, which is a valid JAR, and an `unzip` built
    # without zipinfo mode cannot list anything. So read the file here before calling it broken.
    # Pants does not cache a failed process, so this path is taken again after a restart.
    contents = await get_digest_contents(request.digest)
    try:
        # The digest may hold other files beside the JAR: take the one that was asked about.
        [content] = [file.content for file in contents if file.path == request.filename]
        with zipfile.ZipFile(io.BytesIO(content)) as jar:
            return JarEntries(tuple(jar.namelist()))
    except Exception as e:
        # Whatever is wrong with the file, the outcome is a warning about this one artifact;
        # it must not stop inference for the rest of the resolve.
        return JarEntries((), error=str(e) or type(e).__name__)


def rules():
    return collect_rules()
