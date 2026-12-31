"""A run is given the owner's lines for its agent's work (docs/BRAIN.md, ADR 0010).

The activity that begins a run is called directly, with a real database behind it and
no workflow server. What is held down: which lines an agent is given and which it never
is, that they stand with its instructions, and that the record of the run names them.
"""

import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import asyncpg
import pytest

from apps.shared.brain import Brain
from apps.worker.brain import BrainActivities
from apps.worker.brain_messages import ForgetEntry, KeepEntry, KeepOutcome, seal_of
from apps.worker.messages import BeginRun, RunPlan
from core.brain.models import Area, Kind
from core.context.builder import BRAIN_HEADING, BRAIN_NOTICE, BlockKind
from core.domain.agent import AgentSpec, OwnerData
from core.domain.space import Space
from core.orchestration.registry import AgentRegistry
from db.brain import FORGET, KEEP
from integrations.crypto.envelope import KeyRing
from tests.db import seeds
from tests.db.workflows.conftest import EMAIL, Bench
from tests.db.workflows.test_activities import NOW, _swap  # pyright: ignore[reportPrivateUsage]

SORTS = "Lo de mi gestoría es siempre importante."
SHIFTS = "Trabajo a turnos de doce horas."
SHORT = "Respuestas cortas y sin emojis."
LOOKING = "Busco trabajo de ingeniero en Londres."
OLD = "Los boletines van siempre a la papelera."


@pytest.fixture(autouse=True)
async def _an_empty_brain(superuser: asyncpg.Connection) -> None:
    await superuser.execute("DELETE FROM brain_entries")
    await superuser.execute("DELETE FROM brain_orders")


@pytest.fixture
async def gateway(bench: Bench) -> AsyncIterator[asyncpg.Connection]:
    conn = await bench.database.connect(bench.space.gateway_db_role)
    yield conn
    await conn.close()


class Owner:
    """The owner at his terminal: what he keeps and takes back, as the gateway and the
    worker carry it out."""

    def __init__(self, bench: Bench, gateway: asyncpg.Connection, *, enabled: bool = True) -> None:
        self.bench, self.gateway = bench, gateway
        self.settings = [Brain(enabled=enabled)]
        self.desk = BrainActivities(
            space=bench.space,
            engine=bench.engine,
            keys=KeyRing(bench.space, {1: os.urandom(32)}),
            settings=lambda: self.settings[0],
        )
        # The worker reads his brain when a run begins.
        object.__setattr__(bench.activities, "_brain", self.desk)

    async def keeps(self, text: str, *areas: Area, kind: Kind = Kind.PREFERENCE) -> uuid.UUID:
        request = KeepEntry(
            space=self.bench.space,
            entry_id=uuid.uuid4(),
            kind=kind,
            areas=areas,
            text=text,
            requested_by="owner",
            nonce=os.urandom(32).hex(),
        )
        await seeds.brain_order(
            self.gateway, request.space, request.entry_id, KEEP, seal_of(request)
        )
        assert (await self.desk.keep(request)).outcome is KeepOutcome.KEPT
        return request.entry_id

    async def takes_back(self, entry_id: uuid.UUID) -> None:
        request = ForgetEntry(
            space=self.bench.space,
            entry_id=entry_id,
            requested_by="owner",
            nonce=os.urandom(32).hex(),
        )
        await seeds.brain_order(self.gateway, request.space, entry_id, FORGET, seal_of(request))
        await self.desk.forget(request)


def with_areas(bench: Bench, *areas: Area, **changes: Any) -> AgentSpec:
    """The bench's email agent, as an agent of these areas of the brain."""
    spec = AgentSpec.model_validate(EMAIL.model_dump() | {"brain_areas": areas} | changes)
    _swap(bench, agents=AgentRegistry(bench.space, (spec,), {}))
    return spec


async def begun(bench: Bench, agent: AgentSpec) -> tuple[uuid.UUID, RunPlan]:
    run_id = uuid.uuid4()
    plan = await bench.activities.begin_run(
        BeginRun(request=bench.request(agent), run_id=run_id, started_at=NOW)
    )
    assert plan.refused is None, plan.refused
    return run_id, plan


def lines_of(plan: RunPlan) -> str:
    assert plan.context is not None
    return plan.context.block(BlockKind.BRAIN).text


async def test_a_run_is_given_the_lines_of_its_agents_area_and_the_record_names_them(
    bench: Bench, gateway: asyncpg.Connection
) -> None:
    owner = Owner(bench, gateway)
    sorts = await owner.keeps(SORTS, Area.MAIL)
    shifts = await owner.keeps(SHIFTS, Area.MAIL, Area.JOBS, kind=Kind.ABOUT)
    await owner.keeps(SHORT, Area.MAIL_WRITING)
    await owner.keeps(LOOKING, Area.JOBS, kind=Kind.ABOUT)
    old = await owner.keeps(OLD, Area.MAIL)
    await owner.takes_back(old)

    run_id, plan = await begun(bench, with_areas(bench, Area.MAIL))
    assert lines_of(plan) == (
        f"{BRAIN_HEADING}\n{BRAIN_NOTICE}\n"
        f"About him:\n- {SHIFTS}\n"
        f"How he wants things done:\n- {SORTS}"
    )
    # Nothing of another area, and nothing he took back.
    assert plan.context is not None
    shown = "\n".join(block.text for block in plan.context.blocks)
    for other in (SHORT, LOOKING, OLD):
        assert other not in shown

    # The record of the run says which lines the agent was given, by id, and holds none
    # of their words.
    event = await bench.row(
        "SELECT payload FROM audit_events WHERE run_id = $1 AND event_type = 'context_assembled'",
        run_id,
    )
    assert f'"id":"{sorts}"' in event["payload"]
    assert f'"id":"{shifts}"' in event["payload"]
    assert str(old) not in event["payload"]
    for words in ("gestoría", "turnos", "papelera"):
        assert words not in event["payload"]
    given = await bench.row(
        "SELECT jsonb_array_length(payload::jsonb -> 'brain') AS lines FROM audit_events"
        " WHERE run_id = $1 AND event_type = 'context_assembled'",
        run_id,
    )
    assert given["lines"] == 2


async def test_an_agent_shown_only_his_name_is_given_how_he_wants_it_and_nothing_of_him(
    bench: Bench, gateway: asyncpg.Connection, superuser: asyncpg.Connection
) -> None:
    """The writer of replies is such an agent. Its area takes no fact about him by rule.
    This puts one there all the same, behind the rule's back, and it is still not given:
    the worker checks the kind of each line, and so does the builder."""
    owner = Owner(bench, gateway)
    await owner.keeps(SHORT, Area.MAIL_WRITING)
    slipped = await owner.keeps(SHIFTS, Area.MAIL, kind=Kind.ABOUT)
    await superuser.execute(
        "UPDATE brain_entries SET areas = '{mail_writing}' WHERE id = $1", slipped
    )
    writer = with_areas(bench, Area.MAIL_WRITING, owner_data=OwnerData.NAME)
    _, plan = await begun(bench, writer)
    assert lines_of(plan) == (
        f"{BRAIN_HEADING}\n{BRAIN_NOTICE}\nHow he wants things done:\n- {SHORT}"
    )
    assert plan.context is not None
    assert "turnos" not in "\n".join(block.text for block in plan.context.blocks)
    assert [line.kind for line in plan.context.brain] == [Kind.PREFERENCE]


async def test_an_agent_with_no_area_and_a_space_with_no_brain_are_given_nothing(
    bench: Bench, gateway: asyncpg.Connection
) -> None:
    owner = Owner(bench, gateway)
    await owner.keeps(SORTS, Area.MAIL)
    _, plain = await begun(bench, with_areas(bench))
    assert lines_of(plain) == ""
    # Switched off, it is as if he had kept nothing: the run goes on without his lines.
    reads = with_areas(bench, Area.MAIL)
    assert SORTS in lines_of((await begun(bench, reads))[1])
    owner.settings[0] = Brain(enabled=False)
    run_id, off = await begun(bench, reads)
    assert lines_of(off) == ""
    assert off.context is not None
    assert off.context.brain == ()
    event = await bench.row(
        "SELECT payload::jsonb -> 'brain' AS brain FROM audit_events WHERE run_id = $1"
        " AND event_type = 'context_assembled'",
        run_id,
    )
    assert event["brain"] == "[]"


async def test_a_line_that_does_not_open_is_left_out_and_the_run_goes_on(
    bench: Bench, gateway: asyncpg.Connection
) -> None:
    owner = Owner(bench, gateway)
    await owner.keeps(SORTS, Area.MAIL)
    # Another key than the one his lines were sealed with.
    lost = BrainActivities(
        space=bench.space,
        engine=bench.engine,
        keys=KeyRing(bench.space, {1: os.urandom(32)}),
        settings=lambda: Brain(enabled=True),
    )
    object.__setattr__(bench.activities, "_brain", lost)
    _, plan = await begun(bench, with_areas(bench, Area.MAIL))
    assert lines_of(plan) == ""


async def test_the_worker_of_one_space_gives_nothing_to_an_agent_of_the_other(
    bench: Bench, gateway: asyncpg.Connection
) -> None:
    owner = Owner(bench, gateway)
    await owner.keeps(SORTS, Area.MAIL)
    other = Space.SYNAPTION if bench.space is Space.PERSONAL else Space.PERSONAL
    spec = AgentSpec.model_validate(
        EMAIL.model_dump() | {"brain_areas": (Area.MAIL,), "spaces": (other,)}
    )
    with pytest.raises(Exception, match="wrong_space"):
        await owner.desk.given(spec.instantiate(other))
