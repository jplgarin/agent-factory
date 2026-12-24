"""A worker that is given an empty folder does no work and ends, so that Docker starts it
again with the owner's own (apps/worker/config_folder.py)."""

import asyncio
import os
import shutil
import signal
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from pydantic import SecretStr

from apps.shared.settings import WorkerSettings
from apps.worker import __main__ as worker
from apps.worker.config_folder import STAYS_S, FolderLostError, folder_is_lost, until_lost
from core.domain.space import Space

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "config.example"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    folder = tmp_path / "spaces" / "personal"
    shutil.copytree(EXAMPLE / "spaces" / "personal", folder)
    return folder


def empty(folder: Path) -> None:
    shutil.rmtree(folder)
    folder.mkdir()


def settings(config_dir: Path) -> WorkerSettings:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return WorkerSettings(
        space=Space.PERSONAL,
        database_url=SecretStr("postgresql://nobody@127.0.0.1:1/none"),
        redis_url=SecretStr("redis://127.0.0.1:1/0"),
        config_dir=config_dir,
        health_port=port,
    )


def test_an_empty_folder_is_lost_and_so_is_one_that_is_not_there(
    tmp_path: Path, folder: Path
) -> None:
    assert not folder_is_lost(tmp_path, Space.PERSONAL)
    empty(folder)
    assert folder_is_lost(tmp_path, Space.PERSONAL)
    # The other space's was never there.
    assert folder_is_lost(tmp_path, Space.SYNAPTION)


def test_a_folder_with_a_mistake_in_it_is_the_owners_and_not_lost(
    tmp_path: Path, folder: Path
) -> None:
    (folder / "profile.yaml").unlink()
    (folder / "messaging.yaml").write_text("not: [valid")
    assert not folder_is_lost(tmp_path, Space.PERSONAL)


async def test_it_is_lost_when_it_is_found_so_twice_and_not_while_it_is_written_again(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looks = iter([False, True, False, True, True])
    seen: list[bool] = []

    def look(*_: object) -> bool:
        seen.append(next(looks))
        return seen[-1]

    monkeypatch.setattr("apps.worker.config_folder.folder_is_lost", look)
    await until_lost(tmp_path, Space.PERSONAL, every_s=0)
    assert seen == [False, True, False, True, True]


async def test_a_worker_with_an_empty_folder_starts_nothing(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What it did the first time: it took away the schedules of the morning."""

    def started(*_: object) -> None:
        raise AssertionError("the worker went on without its configuration")

    async def stays(given: WorkerSettings) -> None:
        assert given.config_dir == tmp_path
        raise FolderLostError

    empty(folder)
    monkeypatch.setattr(worker, "build_engine", started)
    monkeypatch.setattr(worker, "stay_not_ready", stays)
    with pytest.raises(FolderLostError):
        await worker.run(settings(tmp_path))


async def test_it_says_it_is_not_ready_and_then_ends(tmp_path: Path, folder: Path) -> None:
    empty(folder)
    given = settings(tmp_path)
    staying = asyncio.create_task(worker.stay_not_ready(given, stays_s=0.5))
    await asyncio.sleep(0.1)
    async with httpx.AsyncClient() as http:
        answer = await http.get(f"http://127.0.0.1:{given.health_port}/readyz")
    assert answer.status_code == 503
    with pytest.raises(FolderLostError):
        await staying


async def test_told_to_stop_it_stops_and_nothing_is_wrong(tmp_path: Path, folder: Path) -> None:
    empty(folder)
    staying = asyncio.create_task(worker.stay_not_ready(settings(tmp_path), stays_s=30))
    await asyncio.sleep(0.1)
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(staying, timeout=5)


def test_it_ends_as_a_failure_so_that_docker_starts_it_again(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def lost(_: WorkerSettings) -> None:
        raise FolderLostError

    monkeypatch.setattr(worker, "WorkerSettings", lambda: settings(tmp_path))
    monkeypatch.setattr(worker, "configure_logging", lambda *_, **__: None)
    monkeypatch.setattr(worker, "run", lost)
    with pytest.raises(SystemExit) as ended:
        worker.main()
    assert ended.value.code == 1


@pytest.mark.parametrize("name", ["worker-personal", "worker-synaption"])
def test_docker_starts_a_worker_again_and_calls_it_unhealthy_before_it_ends(name: str) -> None:
    """Otherwise `make up` with a wrong path would wait for ever."""
    compose: dict[str, Any] = yaml.safe_load(
        (ROOT / "infra" / "docker-compose.yml").read_text(encoding="utf-8")
    )
    service = compose["services"][name]
    assert service["restart"] == "unless-stopped"
    health = service["healthcheck"]
    seconds = {key: int(health[key].removesuffix("s")) for key in ("interval", "start_period")}
    assert seconds["start_period"] + health["retries"] * seconds["interval"] + 30 < STAYS_S
