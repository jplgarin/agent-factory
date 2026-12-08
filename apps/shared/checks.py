from pathlib import Path

import asyncpg
from temporalio.client import Client

from apps.shared.health import Check
from apps.shared.space_config import ConfigFileError, load_space_config
from core.domain.space import Space

_ROLE_QUERY = """
SELECT current_user AS role, r.rolsuper, r.rolbypassrls
FROM pg_roles r WHERE r.rolname = current_user
"""


class DatabaseRoleError(RuntimeError):
    pass


def database_check(dsn: str, expected_role: str) -> Check:
    """Ready only when logged in as `expected_role`, which must be subject to RLS (ADR 0002)."""

    async def check() -> None:
        conn = await asyncpg.connect(dsn, timeout=5)
        try:
            row = await conn.fetchrow(_ROLE_QUERY)
        except BaseException:
            conn.terminate()
            raise
        await conn.close(timeout=2)
        if row is None or row["role"] != expected_role:
            raise DatabaseRoleError(f"connected as the wrong role, expected {expected_role}")
        if row["rolsuper"] or row["rolbypassrls"]:
            raise DatabaseRoleError(f"role {expected_role} bypasses row-level security")

    return check


def temporal_check(client: Client) -> Check:
    async def check() -> None:
        if not await client.service_client.check_health():
            raise RuntimeError("temporal reported not serving")

    return check


def configuration_problem(config_dir: Path, space: Space) -> str | None:
    """What is wrong with the space's folder of the private configuration, or None.

    A space needs its profile and its preferences for anything it does. A folder without
    them is almost always a wrong path: Docker makes an empty folder for a mount whose
    source does not exist, and says nothing. The answer names a file and a field, never a
    value from one."""
    try:
        load_space_config(config_dir, space)
    except ConfigFileError as error:
        return str(error)
    return None


def configuration_check(config_dir: Path, space: Space) -> Check:
    """Ready only while the space's profile and preferences can be read. They are read
    again each time, because the folder is the source of truth and can change."""

    async def check() -> None:
        problem = configuration_problem(config_dir, space)
        if problem is not None:
            raise ConfigFileError(problem)

    return check
