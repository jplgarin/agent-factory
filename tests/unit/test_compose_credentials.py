"""ADR 0002: no app container receives the Postgres superuser credentials."""

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "infra" / "docker-compose.yml"
APP_IMAGE = "agent-factory:dev"
SUPERUSER_VARS = {"POSTGRES_USER", "POSTGRES_PASSWORD"}
SUPERUSER_SERVICES = {"postgres", "db-roles", "temporal-schema", "temporal"}
DB_PASSWORDS = {
    "AF_OWNER_DB_PASSWORD",
    "AF_PERSONAL_DB_PASSWORD",
    "AF_SYNAPTION_DB_PASSWORD",
    "AF_GATEWAY_PERSONAL_DB_PASSWORD",
    "AF_GATEWAY_SYNAPTION_DB_PASSWORD",
    "AF_RETENTION_DB_PASSWORD",
}
# Which role passwords each app container may receive.
ALLOWED_DB_PASSWORDS = {
    "db-migrate": {"AF_OWNER_DB_PASSWORD"},
    # The gateway never holds a worker's password: it cannot write as a worker, and a
    # worker cannot record the owner's decision on an approval (docs/DATABASE.md).
    "gateway": {"AF_GATEWAY_PERSONAL_DB_PASSWORD", "AF_GATEWAY_SYNAPTION_DB_PASSWORD"},
    "worker-personal": {"AF_PERSONAL_DB_PASSWORD"},
    "worker-synaption": {"AF_SYNAPTION_DB_PASSWORD"},
    # The retention job holds the one password that is worth nothing but a sweep, and no
    # other container holds it (docs/RETENTION.md).
    "retention": {"AF_RETENTION_DB_PASSWORD"},
}
# Which Anthropic key each app container may receive: a worker its own space's, and the
# gateway and the migration job none (docs/ORCHESTRATION.md).
MODEL_KEYS = {"AF_ANTHROPIC_API_KEY_PERSONAL", "AF_ANTHROPIC_API_KEY_SYNAPTION"}
ALLOWED_MODEL_KEYS = {
    "worker-personal": {"AF_ANTHROPIC_API_KEY_PERSONAL"},
    "worker-synaption": {"AF_ANTHROPIC_API_KEY_SYNAPTION"},
}
# The owner's tokens are checked by the gateway and reach no other container. A worker that
# held one could act as the owner.
GATEWAY_TOKENS = {"AF_GATEWAY_TOKEN_PERSONAL", "AF_GATEWAY_TOKEN_SYNAPTION"}
# A space's key for stored secrets, its Google client and the password of its iCloud
# mailbox reach that space's worker only. The gateway holds none of them: it could then
# read a stored token, exchange a code or log in to a mailbox itself.
SPACE_SECRETS = {
    space: {
        f"AF_KEK_{space}",
        f"AF_GOOGLE_CLIENT_ID_{space}",
        f"AF_GOOGLE_CLIENT_SECRET_{space}",
        f"AF_ICLOUD_APP_PASSWORD_{space}",
    }
    for space in ("PERSONAL", "SYNAPTION")
}
# What each of them is called inside a worker's container.
IN_A_WORKER = {
    "AF_KEK": "AF_KEK_",
    "AF_GOOGLE_CLIENT_ID": "AF_GOOGLE_CLIENT_ID_",
    "AF_GOOGLE_CLIENT_SECRET": "AF_GOOGLE_CLIENT_SECRET_",
    "AF_ICLOUD_APP_PASSWORD": "AF_ICLOUD_APP_PASSWORD_",
}
ALLOWED_SPACE_SECRETS = {
    "worker-personal": SPACE_SECRETS["PERSONAL"],
    "worker-synaption": SPACE_SECRETS["SYNAPTION"],
}
# The only part of the private configuration each container may see.
CONFIG_MOUNTS = {
    "worker-personal": [
        "${AF_CONFIG_DIR_HOST:-./config.example}/spaces/personal:/config/spaces/personal:ro",
        # The one folder a container of the app can write into: the owner's reports.
        "${AF_REPORTS_DIR_HOST:-reports-personal}:/reports",
    ],
    "worker-synaption": [
        "${AF_CONFIG_DIR_HOST:-./config.example}/spaces/synaption:/config/spaces/synaption:ro"
    ],
}
_VAR = re.compile(r"\$\{([A-Z0-9_]+)")
_URL_USER = re.compile(r"postgresql://([^:@/]+)")


def _services() -> dict[str, Any]:
    return yaml.safe_load(COMPOSE.read_text())["services"]


def _strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [str(value)]


def _variables(service: dict[str, Any]) -> set[str]:
    text = " ".join(_strings({k: service.get(k) for k in ("environment", "command", "entrypoint")}))
    return set(_VAR.findall(text))


def test_app_services_are_known() -> None:
    apps = {name for name, s in _services().items() if s.get("image") == APP_IMAGE}
    assert apps == set(ALLOWED_DB_PASSWORDS)


def test_only_infrastructure_receives_superuser_credentials() -> None:
    holders = {name for name, s in _services().items() if _variables(s) & SUPERUSER_VARS}
    assert holders <= SUPERUSER_SERVICES
    assert "db-roles" in holders


def test_each_app_container_gets_only_its_own_role() -> None:
    for name, service in _services().items():
        granted = _variables(service) & DB_PASSWORDS
        if name == "db-roles":
            assert granted == DB_PASSWORDS
        else:
            assert granted == ALLOWED_DB_PASSWORDS.get(name, set()), name


def test_database_urls_log_in_as_the_matching_role() -> None:
    expected = {
        "db-migrate": {"af_owner"},
        "gateway": {"af_gateway_personal", "af_gateway_synaption"},
        "retention": {"af_retention"},
        "worker-personal": {"af_personal"},
        "worker-synaption": {"af_synaption"},
    }
    for name, roles in expected.items():
        urls = _strings(_services()[name].get("environment"))
        assert {user for url in urls for user in _URL_USER.findall(url)} == roles, name


def test_each_worker_gets_only_its_own_model_key() -> None:
    for name, service in _services().items():
        assert _variables(service) & MODEL_KEYS == ALLOWED_MODEL_KEYS.get(name, set()), name


def test_each_worker_sees_only_its_own_folder_of_the_private_configuration() -> None:
    """The personal worker cannot read the synaption profile, and the gateway and the
    migration job read no private configuration at all."""
    for name, service in _services().items():
        if service.get("image") != APP_IMAGE:
            continue
        mounts = [str(volume) for volume in service.get("volumes", [])]
        assert mounts == CONFIG_MOUNTS.get(name, []), name
        expected = "/config" if name in CONFIG_MOUNTS else None
        assert (service.get("environment") or {}).get("AF_CONFIG_DIR") == expected, name
        # Only the personal space has reports, and it writes them nowhere else.
        expected = "/reports" if name == "worker-personal" else None
        assert (service.get("environment") or {}).get("AF_REPORTS_DIR") == expected, name


def test_only_the_gateway_receives_the_owners_tokens() -> None:
    for name, service in _services().items():
        expected = GATEWAY_TOKENS if name == "gateway" else set()
        assert _variables(service) & GATEWAY_TOKENS == expected, name


def test_each_worker_gets_only_its_own_key_for_secrets_and_its_own_google_client() -> None:
    every = SPACE_SECRETS["PERSONAL"] | SPACE_SECRETS["SYNAPTION"]
    for name, service in _services().items():
        assert _variables(service) & every == ALLOWED_SPACE_SECRETS.get(name, set()), name
    for name, allowed in ALLOWED_SPACE_SECRETS.items():
        environment = _services()[name]["environment"]
        # Inside the container the names carry no space: a worker knows one space only.
        assert set(IN_A_WORKER) <= set(environment)
        space = name.removeprefix("worker-").upper()
        for inside, outside in IN_A_WORKER.items():
            # Each is filled from its own space's variable and from nothing else.
            assert _VAR.findall(environment[inside]) == [f"{outside}{space}"], inside
            assert f"{outside}{space}" in allowed


def test_the_retention_job_is_given_the_database_and_nothing_else() -> None:
    """No model key, no mailbox secret, no token of the owner's, no folder and no port:
    it calls one database function once a day (docs/RETENTION.md)."""
    service = _services()["retention"]
    assert set(service["environment"]) == {"AF_ENV", "AF_LOG_LEVEL", "AF_RETENTION_DATABASE_URL"}
    assert service.get("volumes") is None
    assert service.get("ports") is None
    assert service["command"] == ["python", "-m", "apps.retention"]
    assert (service["read_only"], service["cap_drop"]) == (True, ["ALL"])
