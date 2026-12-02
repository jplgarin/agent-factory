from collections.abc import Mapping

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from apps.gateway.api import SpaceGateway, install
from apps.gateway.auth import TokenAuth
from apps.shared.health import Check, readiness_body, run_checks
from core.domain.space import Space


def create_app(
    checks: Mapping[str, Check],
    check_timeout_s: float,
    gateways: Mapping[Space, SpaceGateway] | None = None,
    auth: TokenAuth | None = None,
) -> FastAPI:
    """The gateway. The health routes are open; everything else needs a space's token."""
    app = FastAPI(title="Agent Factory gateway", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:  # pyright: ignore[reportUnusedFunction]
        status_code, body = readiness_body(await run_checks(checks, check_timeout_s))
        return JSONResponse(body, status_code=status_code)

    if gateways is not None and auth is not None:
        install(app, gateways, auth)
    return app
