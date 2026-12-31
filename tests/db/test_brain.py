"""The brain with a real database (docs/BRAIN.md, ADR 0010).

What is held down here: that a line is kept sealed and comes back as he typed it, that a
worker changes nothing without an order the gateway's role wrote for exactly that
request, that a line taken back stays so, what each role can and cannot do to the two
tables, and that the bot's answer leaves none of his lines in the record of the
conversation.
"""

import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import asyncpg
import pytest
import structlog
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio.exceptions import ApplicationError

from apps.shared.brain import Brain
from apps.shared.conversation import Conversation
from apps.shared.messaging import Messaging
from apps.shared.space_config import ConfigFileError
from apps.worker.brain import ORDER_OPEN_FOR, BrainActivities
from apps.worker.brain_messages import (
    BrainState,
    ForgetEntry,
    ForgetOutcome,
    KeepEntry,
    KeepOutcome,
    ShowBrain,
    seal_of,
)
from apps.worker.conversation import Answers
from apps.worker.jobs import JobTrackerActivities
from apps.worker.mail_digest import MailDigestActivities
from apps.worker.markets import MarketsActivities
from apps.worker.messaging import NOT_KEPT
from apps.worker.news import NewsActivities
from apps.worker.spend import SpendActivities
from core.brain import words_es as words
from core.brain.models import Area, Kind
from core.brain.rules import Problem
from core.domain.space import Space
from core.messaging.inbound import Command, Incoming
from core.messaging.models import Reply
from db.brain import ENTRIES_TABLE, FORGET, KEEP, rewrap_brain, use_order
from db.engine import create_engine
from integrations.crypto.envelope import KeyRing
from tests.db import seeds
from tests.db.catalog import sqlstate
from tests.db.conftest import Database
from tests.db.test_conversation import OWNER, Canned, Phone, listening, written

OWN, OTHER = Space.PERSONAL, Space.SYNAPTION
NOW = datetime(2026, 12, 31, 9, 0, tzinfo=UTC)
CHECK, DENIED, USED = "23514", "42501", "55000"
# A column the database fills in by itself was given a value.
GENERATED = "428C9"
SIGNS = "Firmo siempre como Alex."
ROWS = (
    "SELECT id, kind, areas, retired_at, ciphertext FROM brain_entries"
    " WHERE space = 'personal' ORDER BY seq"
)


@pytest.fixture
async def engine(database: Database) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database.space_url(OWN))
    yield engine
    await engine.dispose()


@pytest.fixture
async def worker(database: Database) -> AsyncIterator[asyncpg.Connection]:
    conn = await database.connect(OWN.db_role)
    yield conn
    await conn.close()


@pytest.fixture
async def gateway(database: Database) -> AsyncIterator[asyncpg.Connection]:
    """The space's gateway role: the only one that can write an order of the owner's."""
    conn = await database.connect(OWN.gateway_db_role)
    yield conn
    await conn.close()


@pytest.fixture(autouse=True)
async def _an_empty_brain(superuser: asyncpg.Connection) -> None:
    """The database is shared by every test, and an entry is numbered by its place among
    the ones that stand. So each test here begins with none."""
    await superuser.execute("DELETE FROM brain_entries")
    await superuser.execute("DELETE FROM brain_orders")


def ring(versions: int = 1) -> KeyRing:
    return KeyRing(OWN, {n: os.urandom(32) for n in range(1, versions + 1)})


def brain(
    engine: AsyncEngine,
    keys: KeyRing | None = None,
    *,
    enabled: bool = True,
    key: bool = True,
) -> BrainActivities:
    return BrainActivities(
        space=OWN,
        engine=engine,
        keys=(keys or ring()) if key else None,
        settings=lambda: Brain(enabled=enabled),
        now=lambda: NOW,
    )


def line(
    text: str = SIGNS,
    *areas: Area,
    kind: Kind = Kind.PREFERENCE,
    why: str | None = None,
    space: Space = OWN,
) -> KeepEntry:
    return KeepEntry(
        space=space,
        entry_id=uuid.uuid4(),
        kind=kind,
        areas=areas or (Area.MAIL_WRITING,),
        text=text,
        why=why,
        requested_by="owner",
        nonce=os.urandom(32).hex(),
    )


def taking_back(entry_id: uuid.UUID) -> ForgetEntry:
    return ForgetEntry(
        space=OWN, entry_id=entry_id, requested_by="owner", nonce=os.urandom(32).hex()
    )


async def order(gateway: asyncpg.Connection, request: KeepEntry | ForgetEntry) -> uuid.UUID:
    """What the gateway does before it asks the worker: write the owner's order down."""
    action = KEEP if isinstance(request, KeepEntry) else FORGET
    return await seeds.brain_order(
        gateway, request.space, request.entry_id, action, seal_of(request)
    )


async def kept(desk: BrainActivities, gateway: asyncpg.Connection, request: KeepEntry) -> Any:
    await order(gateway, request)
    return await desk.keep(request)


async def forgotten(desk: BrainActivities, gateway: asyncpg.Connection, entry_id: uuid.UUID) -> Any:
    request = taking_back(entry_id)
    await order(gateway, request)
    return await desk.forget(request)


async def shown(desk: BrainActivities) -> list[tuple[int, str | None]]:
    answer = await desk.show(ShowBrain(space=OWN))
    assert answer.state is BrainState.ON
    return [(entry.number, entry.text) for entry in answer.entries]


async def refused(conn: asyncpg.Connection, sql: str, *args: object) -> str | None:
    """The SQLSTATE with which Postgres refuses `sql`, or None if it ran."""
    try:
        async with conn.transaction():
            await conn.execute(sql, *args)
    except asyncpg.PostgresError as error:
        return sqlstate(error)
    return None


# Keeping and showing


async def test_a_line_is_kept_sealed_and_comes_back_as_he_typed_it(
    engine: AsyncEngine, gateway: asyncpg.Connection, worker: asyncpg.Connection
) -> None:
    desk = brain(engine)
    request = line(
        "  Trabajo a   turnos de doce horas ",
        Area.JOBS,
        Area.MAIL,
        kind=Kind.ABOUT,
        why=" para que nadie espere respuesta en el día ",
    )
    answer = await kept(desk, gateway, request)
    assert (answer.outcome, answer.number, answer.problems) == (KeepOutcome.KEPT, 1, ())
    (entry,) = (await desk.show(ShowBrain(space=OWN))).entries
    assert (entry.number, entry.id, entry.kind) == (1, request.entry_id, Kind.ABOUT)
    # Tidied, and nothing else changed. The areas are in the order of the list.
    assert entry.text == "Trabajo a turnos de doce horas"
    assert entry.why == "para que nadie espere respuesta en el día"
    assert entry.areas == (Area.MAIL, Area.JOBS)
    # In the database, what kind of thing it is and what it is for can be read. What it
    # says cannot.
    (row,) = await worker.fetch(ROWS)
    assert (row["id"], row["kind"], row["areas"]) == (request.entry_id, "about", ["mail", "jobs"])
    assert row["retired_at"] is None
    assert b"turnos" not in row["ciphertext"]
    assert b"espere" not in row["ciphertext"]


async def test_entries_are_numbered_in_the_order_they_were_kept(
    engine: AsyncEngine, gateway: asyncpg.Connection
) -> None:
    desk = brain(engine)
    for n, text in enumerate(("uno", "dos", "tres"), start=1):
        assert (await kept(desk, gateway, line(text))).number == n
    assert await shown(desk) == [(1, "uno"), (2, "dos"), (3, "tres")]


async def test_a_line_asked_for_twice_is_kept_once(
    engine: AsyncEngine, gateway: asyncpg.Connection, worker: asyncpg.Connection
) -> None:
    """An activity may run twice: the first answer can be lost on its way back. The
    second run finds the entry under its id and says what the first one did."""
    desk = brain(engine)
    await kept(desk, gateway, line("antes"))
    request = line()
    first = await kept(desk, gateway, request)
    again = await desk.keep(request)
    assert (first.outcome, first.number) == (again.outcome, again.number) == (KeepOutcome.KEPT, 2)
    assert len(await worker.fetch(ROWS)) == 2
    events = await worker.fetchval(
        "SELECT count(*) FROM audit_events WHERE event_type = 'brain'"
        " AND payload::jsonb ->> 'entry_id' = $1",
        str(request.entry_id),
    )
    assert events == 1


async def test_a_line_that_breaks_a_rule_is_refused_and_says_which(
    engine: AsyncEngine, gateway: asyncpg.Connection, worker: asyncpg.Connection
) -> None:
    desk = brain(engine)
    link = await kept(desk, gateway, line("Mira https://ejemplo.example antes de contestar"))
    assert (link.outcome, link.problems) == (KeepOutcome.REFUSED, (Problem.LINK,))
    about = await kept(desk, gateway, line("Trabajo a turnos", Area.FACTS, kind=Kind.ABOUT))
    assert about.problems == (Problem.NOT_TOLD_ABOUT_HIM,)
    long = await kept(desk, gateway, line("x" * 300))
    assert long.problems == (Problem.TOO_LONG,)
    assert await worker.fetch(ROWS) == []
    # Each order was for that request and is spent with it.
    assert await worker.fetchval("SELECT count(*) FROM brain_orders WHERE used_at IS NULL") == 0


async def test_an_area_takes_so_many_lines_and_no_more(
    engine: AsyncEngine, gateway: asyncpg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("apps.worker.brain.MAX_ACTIVE_PER_AREA", 2)
    desk = brain(engine)
    first = line("uno", Area.MAIL)
    await kept(desk, gateway, first)
    await kept(desk, gateway, line("dos", Area.MAIL, Area.JOBS))
    full = await kept(desk, gateway, line("tres", Area.TASKS, Area.MAIL))
    assert (full.outcome, full.full, full.number) == (KeepOutcome.FULL, (Area.MAIL,), None)
    # Another area has room, and so does this one once a line is taken back.
    assert (await kept(desk, gateway, line("tres", Area.TASKS))).outcome is KeepOutcome.KEPT
    await forgotten(desk, gateway, first.entry_id)
    assert (await kept(desk, gateway, line("cuatro", Area.MAIL))).outcome is KeepOutcome.KEPT
    assert [text for _, text in await shown(desk)] == ["dos", "tres", "cuatro"]


@pytest.mark.parametrize(
    ("enabled", "key", "state"),
    [(False, True, BrainState.OFF), (True, False, BrainState.NO_KEY)],
)
async def test_a_space_without_a_brain_keeps_and_shows_nothing(
    engine: AsyncEngine,
    gateway: asyncpg.Connection,
    worker: asyncpg.Connection,
    enabled: bool,
    key: bool,
    state: BrainState,
) -> None:
    await kept(brain(engine), gateway, line("de antes"))
    desk = brain(engine, enabled=enabled, key=key)
    answer = await desk.show(ShowBrain(space=OWN))
    assert (answer.state, answer.entries) == (state, ())
    assert (await kept(desk, gateway, line())).outcome.value == state.value
    assert len(await worker.fetch(ROWS)) == 1


async def test_a_file_that_cannot_be_read_is_said_and_names_no_value(engine: AsyncEngine) -> None:
    def unreadable() -> Brain:
        raise ConfigFileError("spaces/personal/brain.yaml: enabled: not a boolean")

    desk = BrainActivities(space=OWN, engine=engine, keys=ring(), settings=unreadable)
    with structlog.testing.capture_logs() as logs:
        answer = await desk.show(ShowBrain(space=OWN))
    assert answer.state is BrainState.NOT_CONFIGURED
    assert [log["event"] for log in logs] == ["brain_unreadable"]
    assert (await desk.answer()) == Reply(lines=words.OFF)


# Whose order it is


async def test_nothing_is_kept_without_an_order_of_the_gateways(
    engine: AsyncEngine,
    gateway: asyncpg.Connection,
    worker: asyncpg.Connection,
    superuser: asyncpg.Connection,
    database: Database,
) -> None:
    """Anything that reaches Temporal can start a workflow that says the owner asked.
    The worker believes what the gateway's role wrote in the database, and nothing else."""
    desk = brain(engine)
    request = line()
    with structlog.testing.capture_logs() as logs:
        unasked = await desk.keep(request)
    assert unasked.outcome is KeepOutcome.NOT_ORDERED
    assert [log["event"] for log in logs] == ["brain_change_not_ordered"]
    assert "Alex" not in str(logs)
    # Whoever asks without an order learns nothing about the line either.
    bad = await desk.keep(line("https://ejemplo.example " + "x" * 400))
    assert (bad.outcome, bad.problems) == (KeepOutcome.NOT_ORDERED, ())

    # An order for the same entry and other words is no order for these.
    other_words = request.model_copy(update={"text": "Firmo siempre como otro."})
    await order(gateway, other_words)
    assert (await desk.keep(request)).outcome is KeepOutcome.NOT_ORDERED
    # Nor is one for other areas, another kind, or the same words under another number.
    for changed in (
        {"areas": (Area.MAIL,)},
        {"kind": Kind.ABOUT},
        {"why": "porque sí"},
        {"nonce": os.urandom(32).hex()},
        {"requested_by": "somebody"},
    ):
        await order(gateway, request.model_copy(update=changed))
        assert (await desk.keep(request)).outcome is KeepOutcome.NOT_ORDERED, changed
    # An order to take it back is not an order to keep it.
    await seeds.brain_order(gateway, OWN, request.entry_id, FORGET, seal_of(request))
    assert (await desk.keep(request)).outcome is KeepOutcome.NOT_ORDERED

    # An order of the other space's gateway is for the other space.
    theirs = await database.connect(OTHER.gateway_db_role)
    try:
        await seeds.brain_order(theirs, OTHER, request.entry_id, KEEP, seal_of(request))
    finally:
        await theirs.close()
    assert (await desk.keep(request)).outcome is KeepOutcome.NOT_ORDERED

    # An order stands for a few minutes. The gateway asks in the same breath.
    await superuser.execute(
        "INSERT INTO brain_orders (id, space, entry_id, action, seal, asked_by, asked_at)"
        " VALUES (gen_random_uuid(), 'personal', $1, 'keep', $2, 'owner', now() - $3::interval)",
        request.entry_id,
        seal_of(request),
        ORDER_OPEN_FOR + timedelta(seconds=5),
    )
    assert (await desk.keep(request)).outcome is KeepOutcome.NOT_ORDERED
    assert await worker.fetch(ROWS) == []

    # And with the order that is for exactly this, it is kept.
    assert (await kept(desk, gateway, request)).outcome is KeepOutcome.KEPT
    assert await shown(desk) == [(1, SIGNS)]


async def test_an_order_is_used_once(
    engine: AsyncEngine, gateway: asyncpg.Connection, worker: asyncpg.Connection
) -> None:
    request = line()
    made = await order(gateway, request)
    found = {
        "entry_id": request.entry_id,
        "action": KEEP,
        "seal": seal_of(request),
        "open_for": ORDER_OPEN_FOR,
    }
    async with engine.begin() as conn:
        assert await use_order(conn, OWN, **found) == "owner"
        assert await use_order(conn, OWN, **found) is None
    async with engine.begin() as conn:
        assert await use_order(conn, OWN, **found) is None
    # When it was used is the database's to say, and a used order stays used.
    used_at = await worker.fetchval("SELECT used_at FROM brain_orders WHERE id = $1", made)
    assert used_at is not None
    for change in ("used_at = NULL", "used_at = now()"):
        assert (
            await refused(worker, f"UPDATE brain_orders SET {change} WHERE id = $1", made) == USED
        )


async def test_only_a_gateway_writes_an_order_and_only_for_its_own_space(
    gateway: asyncpg.Connection, worker: asyncpg.Connection
) -> None:
    write = (
        "INSERT INTO brain_orders (id, space, entry_id, action, seal, asked_by)"
        " VALUES (gen_random_uuid(), $1::space, gen_random_uuid(), $2, $3, 'owner')"
    )
    seal = "a" * 64
    assert await refused(gateway, write, "personal", "keep", seal) is None
    assert await refused(gateway, write, "synaption", "keep", seal) == DENIED
    assert await refused(worker, write, "personal", "keep", seal) == DENIED
    # An order is to keep or to take back, and its seal is a hash.
    assert await refused(gateway, write, "personal", "change", seal) == CHECK
    assert await refused(gateway, write, "personal", "keep", "Firmo siempre como Alex.") == CHECK
    # It begins now and unused: neither is the gateway's to choose.
    for column, value in (("used_at", "now()"), ("asked_at", "now() - interval '1 hour'")):
        chosen = (
            f"INSERT INTO brain_orders (id, space, entry_id, action, seal, asked_by, {column})"
            f" VALUES (gen_random_uuid(), 'personal', gen_random_uuid(), 'keep', $1, 'x', {value})"
        )
        assert await refused(gateway, chosen, seal) == DENIED, column
    # The gateway writes orders and reads nothing of the brain, its own orders included.
    for sql in (
        "SELECT count(*) FROM brain_orders",
        "UPDATE brain_orders SET used_at = now()",
        "DELETE FROM brain_orders",
        "SELECT count(*) FROM brain_entries",
        "DELETE FROM brain_entries",
        f"INSERT INTO brain_entries (space, id, kind, areas, {seeds.ENVELOPE_COLUMNS})"
        " VALUES ('personal', gen_random_uuid(), 'preference', '{mail}', 1, ''::bytea,"
        " ''::bytea, ''::bytea)",
    ):
        assert await refused(gateway, sql) == DENIED, sql
    # A worker uses an order. It cannot change one in any other way, or remove one.
    for sql in (
        "UPDATE brain_orders SET seal = repeat('b', 64)",
        "UPDATE brain_orders SET asked_at = now()",
        "UPDATE brain_orders SET entry_id = gen_random_uuid()",
        "DELETE FROM brain_orders",
        "TRUNCATE brain_orders",
    ):
        assert await refused(worker, sql) == DENIED, sql


# Taking back


async def test_a_line_taken_back_is_in_nothing_from_then_on_and_stays_in_the_table(
    engine: AsyncEngine, gateway: asyncpg.Connection, worker: asyncpg.Connection
) -> None:
    desk = brain(engine)
    requests = [line(text) for text in ("uno", "dos", "tres")]
    for request in requests:
        await kept(desk, gateway, request)
    second = requests[1].entry_id
    assert (await forgotten(desk, gateway, second)).outcome is ForgetOutcome.FORGOTTEN
    # The ones that stand close up: a number is a place, not a name.
    assert await shown(desk) == [(1, "uno"), (2, "tres")]
    rows = await worker.fetch(ROWS)
    assert [row["retired_at"] for row in rows] == [None, NOW, None]
    # Asked again, it says what is so, and changes nothing.
    assert (await forgotten(desk, gateway, second)).outcome is ForgetOutcome.FORGOTTEN
    assert (await worker.fetch(ROWS))[1]["retired_at"] == NOW
    # A line kept after it takes the next number, and not the one that was freed.
    assert (await kept(desk, gateway, line("cuatro"))).number == 3


async def test_nothing_is_taken_back_without_an_order_of_the_gateways(
    engine: AsyncEngine, gateway: asyncpg.Connection, worker: asyncpg.Connection
) -> None:
    desk = brain(engine)
    request = line()
    await kept(desk, gateway, request)
    assert (await desk.forget(taking_back(request.entry_id))).outcome is ForgetOutcome.NOT_ORDERED
    # The order that kept it is spent, and an order for another entry is for another.
    other = taking_back(uuid.uuid4())
    await order(gateway, other)
    assert (await desk.forget(taking_back(request.entry_id))).outcome is ForgetOutcome.NOT_ORDERED
    assert await shown(desk) == [(1, SIGNS)]
    # An entry nobody has is said, under an order or not.
    assert (await desk.forget(other)).outcome is ForgetOutcome.NOT_FOUND


@pytest.mark.parametrize(("enabled", "key"), [(False, True), (True, False)])
async def test_taking_back_works_with_the_brain_off_and_with_no_key(
    engine: AsyncEngine,
    gateway: asyncpg.Connection,
    worker: asyncpg.Connection,
    enabled: bool,
    key: bool,
) -> None:
    """Taking something back must never be the thing that cannot be done."""
    request = line()
    await kept(brain(engine), gateway, request)
    desk = brain(engine, enabled=enabled, key=key)
    assert (await forgotten(desk, gateway, request.entry_id)).outcome is ForgetOutcome.FORGOTTEN
    assert (await worker.fetch(ROWS))[0]["retired_at"] == NOW


async def test_an_entry_is_written_once_and_its_mark_is_set_once(
    engine: AsyncEngine, gateway: asyncpg.Connection, worker: asyncpg.Connection
) -> None:
    desk = brain(engine)
    standing, taken = line("se queda"), line("se va")
    for request in (standing, taken):
        await kept(desk, gateway, request)
    await forgotten(desk, gateway, taken.entry_id)
    # What a line says, what it is and what it is for are written once.
    for change in (
        "kind = 'about'",
        "areas = '{tasks}'",
        "ciphertext = repeat('x', 20)::bytea",
        "nonce = repeat('x', 12)::bytea",
        "created_at = now()",
        "id = gen_random_uuid()",
    ):
        assert await refused(worker, f"UPDATE brain_entries SET {change}") == DENIED, change
    # Its place in the order is the database's to give, at the start and for good.
    assert await refused(worker, "UPDATE brain_entries SET seq = 1") == GENERATED
    given = (
        f"INSERT INTO brain_entries (space, id, seq, kind, areas, {seeds.ENVELOPE_COLUMNS})"
        " VALUES ('personal', gen_random_uuid(), 1, 'preference', '{mail}', $1, $2, $3, $4)"
    )
    assert await refused(worker, given, *seeds.envelope_values()) == GENERATED
    for sql in ("DELETE FROM brain_entries", "TRUNCATE brain_entries"):
        assert await refused(worker, sql) == DENIED, sql
    # A line taken back is not brought back, and the day it was taken back is not moved:
    # the 30 days are counted from it.
    one = "UPDATE brain_entries SET retired_at = {} WHERE id = $1"
    assert await refused(worker, one.format("NULL"), taken.entry_id) == DENIED
    assert await refused(worker, one.format("now()"), taken.entry_id) == DENIED
    assert await refused(worker, one.format("now()"), standing.entry_id) is None
    # A row is a kind and at least one area, and each is a word of the right shape.
    insert = (
        f"INSERT INTO brain_entries (space, id, kind, areas, {seeds.ENVELOPE_COLUMNS})"
        " VALUES ('personal', gen_random_uuid(), $1, $2::text[], $3, $4, $5, $6)"
    )
    envelope = seeds.envelope_values()
    assert await refused(worker, insert, "preference", ["mail"], *envelope) is None
    for kind, areas in (
        ("rule", ["mail"]),
        ("preference", []),
        ("preference", ["Mail"]),
        ("preference", ["mail", "a b"]),
        ("preference", ["mail,jobs; DROP"]),
    ):
        assert await refused(worker, insert, kind, areas, *envelope) == CHECK, (kind, areas)
    theirs = insert.replace("'personal'", "'synaption'")
    assert await refused(worker, theirs, "preference", ["mail"], *envelope) == DENIED


# Whose it is, and under which key


async def test_the_other_space_sees_nothing_of_it(
    engine: AsyncEngine, gateway: asyncpg.Connection, database: Database
) -> None:
    desk = brain(engine)
    await kept(desk, gateway, line())
    with pytest.raises(ApplicationError, match="wrong_space"):
        await desk.show(ShowBrain(space=OTHER))
    with pytest.raises(ApplicationError, match="wrong_space"):
        await desk.keep(line(space=OTHER))
    other_engine = create_engine(database.space_url(OTHER))
    try:
        theirs = BrainActivities(
            space=OTHER,
            engine=other_engine,
            keys=KeyRing(OTHER, {1: os.urandom(32)}),
            settings=lambda: Brain(enabled=True),
        )
        assert (await theirs.show(ShowBrain(space=OTHER))).entries == ()
    finally:
        await other_engine.dispose()
    conn = await database.connect(OTHER.db_role)
    try:
        assert await conn.fetchval("SELECT count(*) FROM brain_entries") == 0
        assert await conn.fetchval("SELECT count(*) FROM brain_orders") == 0
    finally:
        await conn.close()


async def test_a_line_that_does_not_open_is_listed_without_its_words(
    engine: AsyncEngine, gateway: asyncpg.Connection
) -> None:
    """A wrong key must not take the whole list with it: the rest is still shown, and
    the line that does not open can still be taken back."""
    request = line()
    await kept(brain(engine), gateway, request)
    desk = brain(engine, ring())
    with structlog.testing.capture_logs() as logs:
        (entry,) = (await desk.show(ShowBrain(space=OWN))).entries
    assert (entry.number, entry.id, entry.text, entry.why) == (1, request.entry_id, None, None)
    assert [log["event"] for log in logs] == ["brain_entry_not_opened"]
    said = await desk.answer()
    assert said.lines[1] == f"1. {words.SEALED} (preferencia; redacción de correos)"
    assert (await forgotten(desk, gateway, request.entry_id)).outcome is ForgetOutcome.FORGOTTEN


async def test_a_line_opens_only_as_the_row_it_was_sealed_for(
    engine: AsyncEngine, gateway: asyncpg.Connection, superuser: asyncpg.Connection
) -> None:
    keys = ring()
    desk = brain(engine, keys)
    first, second = line("uno"), line("dos")
    for request in (first, second):
        await kept(desk, gateway, request)
    # The sealed words of one row put under the other row's id.
    await superuser.execute(
        "UPDATE brain_entries a SET wrapped_key = b.wrapped_key, nonce = b.nonce,"
        " ciphertext = b.ciphertext FROM brain_entries b WHERE a.id = $1 AND b.id = $2",
        first.entry_id,
        second.entry_id,
    )
    assert await shown(desk) == [(1, None), (2, "dos")]


async def test_rotating_the_key_rewraps_every_line_and_opens_none(
    engine: AsyncEngine, gateway: asyncpg.Connection, worker: asyncpg.Connection
) -> None:
    old = ring()
    desk = brain(engine, old)
    standing, taken = line("se queda"), line("se va")
    for request in (standing, taken):
        await kept(desk, gateway, request)
    await forgotten(desk, gateway, taken.entry_id)
    before = [bytes(row["ciphertext"]) for row in await worker.fetch(ROWS)]
    new_key = os.urandom(32)
    both = KeyRing(OWN, {1: old._keys[1], 2: new_key})  # pyright: ignore[reportPrivateUsage]
    async with engine.begin() as conn:
        # The one that was taken back is re-wrapped too, for as long as it is there.
        assert await rewrap_brain(conn, both) == 2
        assert await rewrap_brain(conn, both) == 0
    versions = await worker.fetch("SELECT key_version FROM brain_entries WHERE space = 'personal'")
    assert {row["key_version"] for row in versions} == {2}
    # What is sealed was not touched, and the old key is no longer needed.
    assert [bytes(row["ciphertext"]) for row in await worker.fetch(ROWS)] == before
    assert await shown(brain(engine, KeyRing(OWN, {2: new_key}))) == [(1, "se queda")]
    assert ENTRIES_TABLE == "brain_entries"


# What is left on record


async def test_each_change_is_in_the_audit_log_and_the_line_is_not(
    engine: AsyncEngine, gateway: asyncpg.Connection, worker: asyncpg.Connection
) -> None:
    desk = brain(engine)
    request = line("Trabajo a turnos", Area.MAIL, Area.JOBS, kind=Kind.ABOUT, why="por horarios")
    await kept(desk, gateway, request)
    await forgotten(desk, gateway, request.entry_id)
    rows = await worker.fetch(
        "SELECT actor, payload FROM audit_events WHERE event_type = 'brain'"
        " AND payload::jsonb ->> 'entry_id' = $1 ORDER BY seq",
        str(request.entry_id),
    )
    assert [row["actor"] for row in rows] == ["owner", "owner"]
    assert [json.loads(row["payload"]) for row in rows] == [
        {
            "change": "kept",
            "entry_id": str(request.entry_id),
            "via": "terminal",
            "kind": "about",
            "areas": ["mail", "jobs"],
        },
        {"change": "retired", "entry_id": str(request.entry_id), "via": "terminal"},
    ]
    assert not any("turnos" in row["payload"] or "horarios" in row["payload"] for row in rows)


async def test_what_is_logged_names_the_entry_and_never_what_it_says(
    engine: AsyncEngine, gateway: asyncpg.Connection
) -> None:
    desk = brain(engine)
    request = line(why="así me conocen")
    with structlog.testing.capture_logs() as logs:
        await kept(desk, gateway, request)
        await desk.show(ShowBrain(space=OWN))
        await desk.answer()
        await forgotten(desk, gateway, request.entry_id)
    assert [log["event"] for log in logs] == ["brain_entry_kept", "brain_entry_retired"]
    assert "Alex" not in str(logs)
    assert "conocen" not in str(logs)


# Through the bot


def answers(engine: AsyncEngine, desk: BrainActivities | None) -> Answers:
    return Answers(
        space=OWN,
        engine=engine,
        digests=cast(MailDigestActivities, None),
        spend=cast(SpendActivities, None),
        news=cast(NewsActivities, None),
        markets=cast(MarketsActivities, None),
        jobs=cast(JobTrackerActivities, None),
        channel=lambda: Messaging(enabled=True, to=OWNER),
        conversation=lambda: Conversation(enabled=True, shadow=False),
        brain=desk,
    )


async def record(worker: asyncpg.Connection, incoming: Incoming) -> tuple[Any, ...]:
    row = await worker.fetchrow(
        "SELECT i.text, i.command, i.outcome, o.text AS answer, o.outcome AS said"
        " FROM inbound_messages i LEFT JOIN outbound_messages o ON o.space = i.space"
        " AND o.kind = 'reply' AND o.covers = i.day AND o.slot = i.seq WHERE i.update_id = $1",
        incoming.update_id,
    )
    assert row is not None
    return tuple(row.values())


@pytest.mark.parametrize("word", ["cerebro", "Cerebro", "brain", "/brain"])
async def test_the_bot_shows_his_brain_and_writes_none_of_it_down(
    engine: AsyncEngine, gateway: asyncpg.Connection, worker: asyncpg.Connection, word: str
) -> None:
    desk = brain(engine)
    await kept(desk, gateway, line("Trabajo a turnos", Area.MAIL, kind=Kind.ABOUT))
    await kept(desk, gateway, line())
    asked = written(word)
    phone = Phone([asked])
    # The real answers, where the tests of the listening itself use canned ones.
    real = cast(Canned, answers(engine, desk))
    await listening(engine, phone, answers=real).step()
    (said,) = phone.carried
    assert said == Reply(
        lines=(
            "Tu cerebro: 2 anotaciones.",
            "1. Trabajo a turnos (sobre ti; correo)",
            f"2. {SIGNS} (preferencia; redacción de correos)",
            words.NOT_USED_YET,
        ),
        private=True,
    )
    # That he asked, and that he was answered, is on record. The lines are his own, and
    # they are in one place only: sealed, in the brain's table.
    assert await record(worker, asked) == (word, "brain", "answered", NOT_KEPT, "sent")


async def test_the_bot_says_so_where_there_is_no_brain(engine: AsyncEngine) -> None:
    assert await answers(engine, None).to(Command.BRAIN) == Reply(lines=words.OFF)
    assert await answers(engine, brain(engine, enabled=False)).to(Command.BRAIN) == Reply(
        lines=words.OFF
    )
    no_key = await answers(engine, brain(engine, key=False)).to(Command.BRAIN)
    assert no_key == Reply(lines=words.NO_KEY)
    empty = await answers(engine, brain(engine)).to(Command.BRAIN)
    assert empty == Reply(lines=(*words.EMPTY, words.NOT_USED_YET), private=True)
