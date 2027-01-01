import asyncio
import signal
import sys
from contextlib import AsyncExitStack

import httpx
import structlog
from temporalio.client import Client

from apps.shared.checks import (
    configuration_check,
    configuration_problem,
    database_check,
    temporal_check,
)
from apps.shared.facts import load_facts
from apps.shared.logging import configure_logging
from apps.shared.mailboxes import load_mailboxes
from apps.shared.markets import load_markets
from apps.shared.messaging import Messaging, load_messaging
from apps.shared.news import load_news
from apps.shared.settings import WorkerSettings
from apps.worker import catalog as worker_catalog
from apps.worker.assembly import (
    GOOGLE_TIMEOUT_S,
    build_activities,
    build_brain,
    build_catalog,
    build_engine,
    build_facts,
    build_job_tracker,
    build_listening,
    build_mail_parts,
    build_mail_sending,
    build_mail_sync,
    build_mail_triage,
    build_mailbox_auth,
    build_markets,
    build_messaging,
    build_news,
    build_tool_servers,
    open_tools,
)
from apps.worker.config_folder import STAYS_S, FolderLostError, folder_is_lost, until_lost
from apps.worker.health_server import HealthServer
from apps.worker.lost_runs import LostRunActivities
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.schedules import (
    set_up_brief_schedule,
    set_up_fact_schedules,
    set_up_lost_runs_schedule,
    set_up_markets_schedule,
    set_up_news_schedules,
    set_up_sync_schedules,
)
from apps.worker.spend import SpendActivities
from apps.worker.worker import DATA_CONVERTER, build_worker

log = structlog.get_logger(__name__)


CONFIGURATION_HINT = (
    "the worker reads spaces/<space>/ of the folder that AF_CONFIG_DIR_HOST names;"
    " a folder without a profile usually means that path is wrong"
)


def told_to_stop() -> asyncio.Event:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    return stop


async def stay_not_ready(settings: WorkerSettings, stays_s: float = STAYS_S) -> None:
    """Do nothing for a while and end (apps/worker/config_folder.py). No schedule is
    touched and no mail is read by a worker that does not know what its owner wants."""
    space = settings.space
    log.error("configuration_folder_empty", space=space.value, hint=CONFIGURATION_HINT)
    stop = told_to_stop()
    health = HealthServer(
        {"configuration": configuration_check(settings.config_dir, space)},
        settings.check_timeout_s,
    )
    await health.start(settings.health_host, settings.health_port)
    try:
        async with asyncio.timeout(stays_s):
            await stop.wait()
    except TimeoutError:
        raise FolderLostError from None
    finally:
        await health.stop()


async def run(settings: WorkerSettings) -> None:
    space = settings.space
    if folder_is_lost(settings.config_dir, space):
        return await stay_not_ready(settings)
    problem = configuration_problem(settings.config_dir, space)
    if problem is not None:
        # The worker still starts, and reports itself as not ready until this is put
        # right: `docker compose ps` shows it as unhealthy, and `make up` fails.
        log.error("configuration_unusable", problem=problem, hint=CONFIGURATION_HINT)
    engine = build_engine(settings)
    google_http = httpx.AsyncClient(timeout=GOOGLE_TIMEOUT_S)
    mail = build_mail_parts(settings, engine, google_http)
    # A server that does not match this repository's definitions of its tools stops the
    # worker here, before any run.
    servers = AsyncExitStack()
    tools = await open_tools(servers, space, build_tool_servers(settings, engine, mail))
    catalog = build_catalog(space, settings.config_dir, tools=tools.definitions())
    worker_catalog.install(catalog)
    client = await Client.connect(
        settings.temporal_address,
        namespace=space.temporal_namespace,
        data_converter=DATA_CONVERTER,
    )
    mailbox_auth = build_mailbox_auth(settings, engine, google_http)
    mail_sync = build_mail_sync(settings, engine, google_http, mail)
    digests = MailDigestActivities(space=space, engine=engine, sync=mail_sync)

    def messaging() -> Messaging:
        return load_messaging(settings.config_dir, space)

    said = build_messaging(settings, engine, digests)
    jobs = build_job_tracker(settings, engine, mail)
    spend = SpendActivities(space=space, engine=engine)
    news = build_news(settings, engine)
    markets = build_markets(settings, engine)
    brain = build_brain(settings, engine)
    worker = build_worker(
        client,
        space,
        build_activities(settings, catalog, engine, tools, brain),
        mailbox_auth,
        mail_sync,
        build_mail_sending(settings, engine, mail),
        build_mail_triage(settings, engine, mail),
        digests,
        jobs,
        LostRunActivities(space=space, engine=engine, client=client),
        said,
        spend,
        build_facts(settings, engine),
        news,
        markets,
        brain,
    )
    listening = build_listening(
        settings,
        engine,
        messaging=said,
        digests=digests,
        spend=spend,
        news=news,
        markets=markets,
        jobs=jobs,
        brain=brain,
        client=client,
    )
    await set_up_lost_runs_schedule(client, space)
    await set_up_sync_schedules(client, space, lambda: load_mailboxes(settings.config_dir, space))
    await set_up_brief_schedule(client, space, messaging)
    await set_up_fact_schedules(client, space, lambda: load_facts(settings.config_dir, space))
    await set_up_news_schedules(client, space, lambda: load_news(settings.config_dir, space))
    await set_up_markets_schedule(client, space, lambda: load_markets(settings.config_dir, space))

    async def worker_running() -> None:
        if not worker.is_running:
            raise RuntimeError("worker not running")

    health = HealthServer(
        {
            "database": database_check(settings.database_url.get_secret_value(), space.db_role),
            "temporal": temporal_check(client),
            "worker": worker_running,
            "configuration": configuration_check(settings.config_dir, space),
        },
        settings.check_timeout_s,
    )
    port = await health.start(settings.health_host, settings.health_port)
    log.info(
        "worker_starting",
        task_queue=space.task_queue,
        health_port=port,
        agents=[agent.id for agent in catalog.agents.instances()],
        tools=list(catalog.tools.names()),
        model_configured=settings.anthropic_api_key is not None,
        secrets_key_configured=settings.kek is not None,
        google_client_configured=settings.google_client_id is not None,
    )

    stop = told_to_stop()
    worker_task = asyncio.create_task(worker.run())
    stop_task = asyncio.create_task(stop.wait())
    lost_task = asyncio.create_task(until_lost(settings.config_dir, space))
    # What the owner writes to the bot (docs/CONVERSATION.md). It ends when it is told to
    # and at no other time, so it is not one of the things waited for below.
    listen_task = asyncio.create_task(listening.run())
    try:
        await asyncio.wait({worker_task, stop_task, lost_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        lost = lost_task.done()
        if lost:
            log.error("configuration_folder_lost", hint=CONFIGURATION_HINT)
        log.info("worker_stopping")
        stop_task.cancel()
        lost_task.cancel()
        listen_task.cancel()
        await asyncio.gather(listen_task, return_exceptions=True)
        if not worker_task.done():
            await worker.shutdown()
        await health.stop()
        await servers.aclose()
        await google_http.aclose()
        await engine.dispose()
    await worker_task
    if lost:
        raise FolderLostError


def main() -> None:
    settings = WorkerSettings()  # pyright: ignore[reportCallIssue]
    configure_logging(settings.log_level, service="worker", space=settings.space.value)
    try:
        asyncio.run(run(settings))
    except FolderLostError:
        # Said in the log already. Docker starts the worker again (infra/docker-compose.yml).
        sys.exit(1)


if __name__ == "__main__":
    main()
