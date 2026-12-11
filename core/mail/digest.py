"""The day a mail digest covers (SPEC 5.2).

A digest is a view of what is on record about a space's mail for one day, from seven in
the morning to seven the next morning by the owner's clock. It is worked out when it is
asked for, so the digest of a day is the same whenever it is read.
"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

# The owner's clock, and the hour his day of mail begins and ends at (SPEC 5.2).
DIGEST_ZONE = "Europe/London"
DIGEST_HOUR = 7


def digest_window(
    now: datetime, *, until_now: bool = False, zone: str = DIGEST_ZONE, hour: int = DIGEST_HOUR
) -> tuple[datetime, datetime]:
    """The time a digest asked for at `now` covers.

    Ordinarily the last whole day that is over: from `hour` on one morning to `hour` on
    the next, the latest such morning that has come. With `until_now`, the day that is
    still going: from that morning until `now`. A day is a day on the clock of `zone`,
    so the one in which the clocks change is an hour shorter or longer."""
    if now.tzinfo is None:
        raise ValueError("a digest is asked for at a time with a zone")
    clock = ZoneInfo(zone)
    local = now.astimezone(clock)
    morning = datetime.combine(local.date(), time(hour), tzinfo=clock)
    if morning > local:
        morning = datetime.combine(local.date() - timedelta(days=1), time(hour), tzinfo=clock)
    if until_now:
        return morning, now
    before = datetime.combine(morning.date() - timedelta(days=1), time(hour), tzinfo=clock)
    return before, morning
