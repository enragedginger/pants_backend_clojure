"""What several goals need of a JVM resolve: which targets are in it, and its lockfile."""

from __future__ import annotations

from dataclasses import dataclass

from pants.engine.fs import EMPTY_DIGEST, PathGlobs
from pants.engine.intrinsics import path_globs_to_digest
from pants.engine.rules import collect_rules, rule
from pants.engine.target import Target
from pants.jvm.resolve.coursier_fetch import CoursierResolvedLockfile, get_coursier_lockfile_for_resolve
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmResolveField


def in_resolve(target: Target, jvm: JvmSubsystem, resolve: str) -> bool:
    return target.has_field(JvmResolveField) and target[JvmResolveField].normalized_value(jvm) == resolve


class ResolveLockfileError(Exception):
    """The lockfile of a resolve is missing or cannot be read. The message says what to do about it."""


@dataclass(frozen=True)
class ResolveLockfileRequest:
    resolve: str  # One of `[jvm].resolves`.


@dataclass(frozen=True)
class ResolveLockfile:
    path: str
    lockfile: CoursierResolvedLockfile


@rule
async def load_lockfile_of_resolve(request: ResolveLockfileRequest, jvm: JvmSubsystem) -> ResolveLockfile:
    path = jvm.resolves[request.resolve]
    described = f"The lockfile `{path}` of the resolve `{request.resolve}`"
    generate = f"Run `pants generate-lockfiles --resolve={request.resolve}`"
    digest = await path_globs_to_digest(PathGlobs([path]))
    if digest == EMPTY_DIGEST:
        raise ResolveLockfileError(f"{described} does not exist. {generate} to generate it.")
    try:
        return ResolveLockfile(path, await get_coursier_lockfile_for_resolve(CoursierResolveKey(request.resolve, path, digest)))
    except Exception as e:
        raise ResolveLockfileError(f"{described} cannot be read ({type(e).__name__}: {e}). {generate} to generate it again.") from e


def rules():
    return collect_rules()
