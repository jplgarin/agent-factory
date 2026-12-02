"""What a worker process is built from (apps/worker/assembly.py)."""

from pathlib import Path

import pytest
import structlog
from pydantic import SecretStr

from apps.shared.settings import WorkerSettings
from apps.worker.activities import LogChannel, RunActivities
from apps.worker.assembly import (
    LazyEmbeddings,
    MissingModel,
    build_activities,
    build_catalog,
    build_engine,
    build_llm,
)
from core.domain.approval import Approval
from core.domain.space import Space
from core.llm.models import LLMRequest, Message
from core.llm.provider import LLMError
from core.memory.embedding import FakeEmbeddingProvider
from integrations.embeddings.models import DEFAULT_MODEL
from integrations.llm.anthropic.provider import AnthropicProvider
from tests.unit.runtime_fakes import RUN_ID, T0, TASK_ID

EXAMPLE = Path(__file__).resolve().parents[2] / "config.example"


def _settings(space: Space = Space.PERSONAL, **more: object) -> WorkerSettings:
    data: dict[str, object] = {
        "space": space,
        "database_url": SecretStr(f"postgresql://{space.db_role}:pw@127.0.0.1:1/af"),
        "redis_url": SecretStr("redis://:pw@127.0.0.1:1/0"),
        "config_dir": EXAMPLE,
    }
    return WorkerSettings.model_validate(data | more)


@pytest.mark.parametrize("space", list(Space))
def test_a_workers_catalog_holds_its_own_spaces_agents(space: Space) -> None:
    catalog = build_catalog(space, EXAMPLE)
    assert catalog.space is space
    assert [agent.id for agent in catalog.agents.instances()] == [
        f"orchestrator_{space.value}.{space.value}"
    ]
    assert catalog.tools.names() == ()
    assert list(catalog.outputs) == ["agents.outputs:Report"]
    other = next(s for s in Space if s is not space)
    assert catalog.agents.get(f"orchestrator_{other.value}.{other.value}") is None


async def test_a_worker_without_a_key_has_a_model_that_refuses() -> None:
    model = build_llm(_settings())
    assert isinstance(model, MissingModel)
    request = LLMRequest(
        model="claude-haiku-5-5", system="", messages=(Message.user("x"),), max_output_tokens=1
    )
    with pytest.raises(LLMError) as error:
        await model.complete(request)
    assert (error.value.kind, error.value.retryable) == ("not_configured", False)


def test_a_worker_with_a_key_talks_to_anthropic() -> None:
    model = build_llm(_settings(anthropic_api_key=SecretStr("test-key")))
    assert isinstance(model, AnthropicProvider)


def test_the_embedding_model_is_loaded_on_first_use_and_once() -> None:
    loads: list[int] = []

    def load() -> FakeEmbeddingProvider:
        loads.append(1)
        return FakeEmbeddingProvider()

    embeddings = LazyEmbeddings(DEFAULT_MODEL, load)
    assert (embeddings.model_id, embeddings.dim) == (DEFAULT_MODEL.model_id, DEFAULT_MODEL.dim)
    assert loads == []
    assert len(embeddings.embed_query("hello")) == DEFAULT_MODEL.dim
    assert len(embeddings.embed_documents(["a", "b"])) == 2
    assert loads == [1]


async def test_the_activities_of_a_worker_are_built_from_its_settings() -> None:
    settings = _settings(embedding_models_dir=Path("/nonexistent"))
    engine = build_engine(settings)
    try:
        activities = build_activities(settings, build_catalog(settings.space, EXAMPLE), engine)
        assert isinstance(activities, RunActivities)
        # Building them loads no model and opens no connection.
        assert engine.url.username == "af_personal"
    finally:
        await engine.dispose()


async def test_the_default_channel_announces_in_the_log() -> None:
    approval = Approval.request(
        space=Space.PERSONAL, task_id=TASK_ID, run_id=RUN_ID, payload={"tool": "x.y"}, at=T0
    )
    with structlog.testing.capture_logs() as logs:
        await LogChannel().announce(approval)
    assert logs == [
        {
            "event": "approval_requested",
            "approval_id": str(approval.id),
            "run_id": str(RUN_ID),
            "log_level": "info",
        }
    ]
