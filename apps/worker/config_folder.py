"""Whether the space's folder of the private configuration is still there.

Docker Desktop on Windows starts the containers before the folders of the owner's machine
are ready, after it or the machine was restarted. The worker is then given an empty folder
and keeps it for as long as it lives, whatever the owner has in his. It read "no file" as
"switched off", took away the schedules of the morning and said that nothing was wrong.

An empty folder is never what the owner wrote: every space has a profile. So a worker that
is given one does no work and ends, and Docker starts it again, which is what gives it the
folder as it is by then.
"""

import asyncio
from pathlib import Path

from core.domain.space import Space

# How long a worker that was given an empty folder stays, not ready, before it ends. Longer
# than Docker takes to call it unhealthy (infra/docker-compose.yml), so that `make up` with
# a wrong path still fails and does not wait for ever on a worker that comes and goes.
STAYS_S = 180.0
# How often a worker that runs looks, and how many times in a row it has to find nothing:
# a folder that is being written again is empty for a moment.
LOOKS_EVERY_S = 20.0
LOOKS = 2


class FolderLostError(Exception):
    """The worker has no configuration to work by, and has to be started again."""


def folder_is_lost(config_dir: Path, space: Space) -> bool:
    """Whether the space's folder is not there, is empty or cannot be listed. A folder with
    a file missing or a mistake in one is there, and is the owner's to put right."""
    try:
        return next((config_dir / "spaces" / space.value).iterdir(), None) is None
    except OSError:
        return True


async def until_lost(
    config_dir: Path, space: Space, *, every_s: float = LOOKS_EVERY_S, looks: int = LOOKS
) -> None:
    """Returns when the folder was found lost `looks` times in a row."""
    found = 0
    while found < looks:
        await asyncio.sleep(every_s)
        found = found + 1 if folder_is_lost(config_dir, space) else 0
