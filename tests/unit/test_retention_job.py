"""The retention job's start (docs/RETENTION.md). What a sweep does is tested against a
database in tests/db/test_retention.py."""

from typing import Any

import pytest

from apps.retention import __main__ as job


def test_without_its_database_the_job_says_so_and_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(job.URL_VARIABLE, raising=False)
    assert job.main() == 2
    monkeypatch.setenv(job.URL_VARIABLE, "")
    assert job.main() == 2


def test_the_job_sweeps_with_one_connection_as_the_role_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[tuple[str, dict[str, Any]]] = []
    swept: list[Any] = []

    def engine(url: str, **options: Any) -> str:
        made.append((url, options))
        return "the engine"

    async def keep_sweeping(given: Any) -> None:
        swept.append(given)

    monkeypatch.setenv(job.URL_VARIABLE, "postgresql://af_retention:pw@db.example/agent_factory")
    monkeypatch.setattr(job, "create_engine", engine)
    monkeypatch.setattr(job, "keep_sweeping", keep_sweeping)
    assert job.main() == 0
    assert made == [
        (
            "postgresql://af_retention:pw@db.example/agent_factory",
            {"pool_size": 1, "max_overflow": 0},
        )
    ]
    assert swept == ["the engine"]


def test_a_day_between_sweeps_and_ten_minutes_after_one_that_failed() -> None:
    assert (job.EVERY_S, job.AGAIN_AFTER_FAILURE_S) == (86400, 600)
