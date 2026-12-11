from pathlib import Path

import pytest
from pydantic import ValidationError

from apps.shared.settings import GatewaySettings, WorkerSettings
from core.domain.space import Space


@pytest.fixture
def base_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("AF_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AF_DATABASE_URL", "postgresql://u:hunter2@db:5432/x")
    monkeypatch.setenv("AF_DATABASE_URL_PERSONAL", "postgresql://p:hunter2@db:5432/x")
    monkeypatch.setenv("AF_DATABASE_URL_SYNAPTION", "postgresql://s:hunter2@db:5432/x")
    monkeypatch.setenv("AF_REDIS_URL", "redis://:hunter2@redis:6379/0")
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", "hunter2" + "p" * 30)
    monkeypatch.setenv("AF_GATEWAY_TOKEN_SYNAPTION", "hunter2" + "s" * 30)
    return tmp_path


def test_gateway_defaults_bind_loopback(base_env: Path) -> None:
    settings = GatewaySettings()  # pyright: ignore[reportCallIssue]
    assert settings.host == "127.0.0.1"
    # The gateway reads nothing of the private configuration.
    assert not hasattr(settings, "config_dir")


def test_secrets_never_appear_in_repr(base_env: Path) -> None:
    settings = GatewaySettings()  # pyright: ignore[reportCallIssue]
    assert "hunter2" not in repr(settings)
    assert "hunter2" not in str(settings.model_dump())


def test_missing_config_dir_is_rejected(base_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_SPACE", "personal")
    assert WorkerSettings().config_dir == base_env  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("AF_CONFIG_DIR", str(base_env / "missing"))
    with pytest.raises(ValidationError):
        WorkerSettings()  # pyright: ignore[reportCallIssue]
    GatewaySettings()  # pyright: ignore[reportCallIssue]


def test_a_worker_may_have_no_model_key(base_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AF_SPACE", "personal")
    assert WorkerSettings().anthropic_api_key is None  # pyright: ignore[reportCallIssue]
    # Compose passes an unset key on as an empty variable.
    for empty in ("", "   "):
        monkeypatch.setenv("AF_ANTHROPIC_API_KEY", empty)
        assert WorkerSettings().anthropic_api_key is None  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("AF_ANTHROPIC_API_KEY", "test-key-hunter2")
    settings = WorkerSettings()  # pyright: ignore[reportCallIssue]
    assert settings.anthropic_api_key is not None
    assert settings.anthropic_api_key.get_secret_value() == "test-key-hunter2"
    assert "hunter2" not in repr(settings)


def test_worker_requires_a_known_space(base_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError):
        WorkerSettings()  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("AF_SPACE", "other")
    with pytest.raises(ValidationError):
        WorkerSettings()  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("AF_SPACE", "synaption")
    settings = WorkerSettings()  # pyright: ignore[reportCallIssue]
    assert settings.space is Space.SYNAPTION
    assert settings.embedding_models_dir == Path("/opt/af/models")
    monkeypatch.setenv("AF_EMBEDDING_MODELS_DIR", "/srv/models")
    assert WorkerSettings().embedding_models_dir == Path("/srv/models")  # pyright: ignore[reportCallIssue]


def test_the_gateway_holds_one_token_per_space(
    base_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens = GatewaySettings().tokens()  # pyright: ignore[reportCallIssue]
    assert set(tokens) == set(Space)
    assert tokens[Space.PERSONAL].get_secret_value() == "hunter2" + "p" * 30
    assert tokens[Space.SYNAPTION].get_secret_value() == "hunter2" + "s" * 30
    monkeypatch.setenv("AF_GATEWAY_TOKEN_PERSONAL", "too-short")
    with pytest.raises(ValidationError):
        GatewaySettings()  # pyright: ignore[reportCallIssue]
    monkeypatch.delenv("AF_GATEWAY_TOKEN_PERSONAL")
    with pytest.raises(ValidationError):
        GatewaySettings()  # pyright: ignore[reportCallIssue]


def test_space_maps_to_its_own_namespace_and_queue() -> None:
    assert Space.PERSONAL.temporal_namespace == "af-personal"
    assert Space.SYNAPTION.task_queue == "af-synaption"


def test_gateway_holds_one_url_per_space(base_env: Path) -> None:
    urls = GatewaySettings().database_urls()  # pyright: ignore[reportCallIssue]
    assert set(urls) == set(Space)
    assert urls[Space.PERSONAL].get_secret_value().startswith("postgresql://p:")
    assert urls[Space.SYNAPTION].get_secret_value().startswith("postgresql://s:")


def test_space_maps_to_its_own_database_role() -> None:
    assert [space.db_role for space in Space] == ["af_personal", "af_synaption"]
    assert [space.gateway_db_role for space in Space] == [
        "af_gateway_personal",
        "af_gateway_synaption",
    ]


def test_a_worker_starts_without_a_key_for_secrets_or_a_google_client(
    base_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compose passes an unset value on as an empty variable. Either way the worker starts,
    and an authorisation is then refused as not configured."""
    monkeypatch.setenv("AF_SPACE", "personal")
    settings = WorkerSettings()  # pyright: ignore[reportCallIssue]
    assert (settings.kek, settings.google_client_id, settings.google_client_secret) == (
        None,
        None,
        None,
    )
    for name in ("AF_KEK", "AF_GOOGLE_CLIENT_ID", "AF_GOOGLE_CLIENT_SECRET"):
        monkeypatch.setenv(name, "  ")
    settings = WorkerSettings()  # pyright: ignore[reportCallIssue]
    assert (settings.kek, settings.google_client_id, settings.google_client_secret) == (
        None,
        None,
        None,
    )
    monkeypatch.setenv("AF_KEK", "1:hunter2" + "k" * 36)
    monkeypatch.setenv("AF_GOOGLE_CLIENT_ID", "client.apps.example")
    monkeypatch.setenv("AF_GOOGLE_CLIENT_SECRET", "hunter2" + "g" * 20)
    settings = WorkerSettings()  # pyright: ignore[reportCallIssue]
    assert settings.google_client_id == "client.apps.example"
    assert settings.kek is not None
    assert settings.google_client_secret is not None
    assert "hunter2" not in repr(settings)
    assert "hunter2" not in str(settings.model_dump())
    # The gateway has no such settings at all.
    assert not {"kek", "google_client_id", "google_client_secret"} & set(
        GatewaySettings.model_fields
    )


def test_a_worker_starts_without_an_icloud_password_and_never_shows_one(
    base_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AF_SPACE", "personal")
    assert WorkerSettings().icloud_app_password is None  # pyright: ignore[reportCallIssue]
    # Compose passes an unset value on as an empty variable.
    monkeypatch.setenv("AF_ICLOUD_APP_PASSWORD", " ")
    assert WorkerSettings().icloud_app_password is None  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("AF_ICLOUD_APP_PASSWORD", "abcd-efgh-ijkl-mnop")
    settings = WorkerSettings()  # pyright: ignore[reportCallIssue]
    assert settings.icloud_app_password is not None
    assert settings.icloud_app_password.get_secret_value() == "abcd-efgh-ijkl-mnop"
    assert "abcd-efgh" not in repr(settings)
    assert "abcd-efgh" not in str(settings.model_dump())
    assert "icloud_app_password" not in GatewaySettings.model_fields


def test_a_worker_writes_reports_only_into_a_folder_it_was_told_of(
    base_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AF_SPACE", "personal")
    assert WorkerSettings().reports_dir is None  # pyright: ignore[reportCallIssue]
    # An empty variable is no folder. It must never come to mean the folder the worker runs in.
    for empty in ("", "   "):
        monkeypatch.setenv("AF_REPORTS_DIR", empty)
        assert WorkerSettings().reports_dir is None  # pyright: ignore[reportCallIssue]
    monkeypatch.setenv("AF_REPORTS_DIR", "/reports")
    assert WorkerSettings().reports_dir == Path("/reports")  # pyright: ignore[reportCallIssue]
