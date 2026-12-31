"""How the listening is put together for a space (docs/CONVERSATION.md)."""

from pathlib import Path
from typing import cast

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio.client import Client

from apps.shared.settings import WorkerSettings
from apps.worker.assembly import build_listening
from apps.worker.brain import BrainActivities
from apps.worker.conversation import IDLE_S, Listening
from apps.worker.jobs import JobTrackerActivities
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.markets import MarketsActivities
from apps.worker.messaging import MessagingActivities
from apps.worker.news import NewsActivities
from apps.worker.spend import SpendActivities
from core.domain.space import Space
from core.messaging.models import Channel

TOKEN = "1234567890:a-token-that-is-not-one"


def built(config_dir: Path, token: str | None) -> Listening:
    settings = WorkerSettings(
        space=Space.PERSONAL,
        database_url=SecretStr("postgresql://nobody@127.0.0.1:1/none"),
        redis_url=SecretStr("redis://127.0.0.1:1/0"),
        config_dir=config_dir,
        telegram_token=None if token is None else SecretStr(token),
    )
    return build_listening(
        settings,
        cast(AsyncEngine, None),
        messaging=cast(MessagingActivities, None),
        digests=cast(MailDigestActivities, None),
        spend=cast(SpendActivities, None),
        news=cast(NewsActivities, None),
        markets=cast(MarketsActivities, None),
        jobs=cast(JobTrackerActivities, None),
        brain=cast(BrainActivities, None),
        client=cast(Client, None),
    )


def listeners(listening: Listening) -> list[Channel]:
    return list(listening._listeners)  # pyright: ignore[reportPrivateUsage]


def test_a_space_with_no_token_has_nothing_to_listen_with(tmp_path: Path) -> None:
    assert listeners(built(tmp_path, None)) == []


async def test_a_space_with_a_token_still_listens_to_nothing_until_its_owner_says_so(
    tmp_path: Path,
) -> None:
    listening = built(tmp_path, TOKEN)
    assert listeners(listening) == [Channel.TELEGRAM]
    # No conversation.yaml and no messaging.yaml: the provider is not asked anything.
    assert await listening.step() == IDLE_S
    folder = tmp_path / "spaces" / "personal"
    folder.mkdir(parents=True)
    (folder / "conversation.yaml").write_text("enabled: true\n", encoding="utf-8")
    # Listening is on and the channel itself is not: still nothing is asked.
    assert await listening.step() == IDLE_S
