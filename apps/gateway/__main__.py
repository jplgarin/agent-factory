import asyncio

import uvicorn
from temporalio.client import Client

from apps.gateway.api import SpaceGateway
from apps.gateway.app import create_app
from apps.gateway.auth import TokenAuth
from apps.gateway.runs import TemporalRuns
from apps.shared.agent_specs import load_agent_specs
from apps.shared.checks import database_check, temporal_check
from apps.shared.health import Check
from apps.shared.logging import configure_logging
from apps.shared.settings import GatewaySettings
from apps.worker.worker import DATA_CONVERTER
from core.domain.space import Space
from core.orchestration.registry import AgentRegistry
from db.engine import create_engine

DB_POOL_SIZE = 3


async def serve(settings: GatewaySettings) -> None:
    specs = load_agent_specs()
    urls = settings.database_urls()
    gateways: dict[Space, SpaceGateway] = {}
    checks: dict[str, Check] = {}
    for space, url in urls.items():
        # One client per space, each bound to that space's namespace (ADR 0001).
        client = await Client.connect(
            settings.temporal_address,
            namespace=space.temporal_namespace,
            data_converter=DATA_CONVERTER,
            lazy=True,
        )
        gateways[space] = SpaceGateway(
            space=space,
            engine=create_engine(
                url.get_secret_value(), pool_size=DB_POOL_SIZE, pool_pre_ping=True
            ),
            # The gateway needs to know which agents exist, not what they may touch.
            agents=AgentRegistry(space, specs),
            runs=TemporalRuns(client, space),
        )
        checks[f"database_{space.value}"] = database_check(
            url.get_secret_value(), space.gateway_db_role
        )
        checks.setdefault("temporal", temporal_check(client))
    app = create_app(checks, settings.check_timeout_s, gateways, TokenAuth(settings.tokens()))
    config = uvicorn.Config(app, host=settings.host, port=settings.port, log_config=None)
    try:
        await uvicorn.Server(config).serve()
    finally:
        for gateway in gateways.values():
            await gateway.engine.dispose()


def main() -> None:
    settings = GatewaySettings()  # pyright: ignore[reportCallIssue]
    configure_logging(settings.log_level, service="gateway")
    asyncio.run(serve(settings))


if __name__ == "__main__":
    main()
