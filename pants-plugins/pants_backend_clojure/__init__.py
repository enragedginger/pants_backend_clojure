"""Clojure backend for Pants."""

from pants.version import PANTS_SEMVER

# The oldest Pants the plugin runs on. It is checked here, in the package's `__init__`, because
# that runs before any other module of the plugin is imported: on an older Pants those imports
# fail first, on a name that Pants did not have yet, and say nothing of the cause.
MINIMUM_PANTS = (2, 33)


def unsupported_pants_message(pants_release: tuple[int, ...]) -> str | None:
    """What to tell the user of a Pants with this release number, or None if it is new enough."""
    if tuple(pants_release[:2]) >= MINIMUM_PANTS:
        return None
    running = ".".join(str(part) for part in pants_release)
    minimum = ".".join(str(part) for part in MINIMUM_PANTS)
    return (
        f"pants-backend-clojure needs Pants {minimum} or newer, and this is Pants {running}. Set `pants_version` "
        f"under `[GLOBAL]` in pants.toml to {minimum}.0 or newer, or use a release of the plugin from before 0.3.0."
    )


if _message := unsupported_pants_message(PANTS_SEMVER.release):
    raise ImportError(_message)
