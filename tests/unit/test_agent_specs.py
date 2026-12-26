"""The agents as they ship: specs in `agents/`, output models, per-space permissions."""

from pathlib import Path

import pytest
from pydantic import BaseModel

from agents.outputs import (
    FactCheck,
    FactProposal,
    JobReading,
    NewsGrouping,
    Reply,
    Report,
    Triage,
)
from apps.shared.agent_specs import (
    AGENTS_DIR,
    AgentSpecError,
    load_agent_permissions,
    load_agent_specs,
    load_output_model,
    load_output_models,
)
from apps.shared.space_config import ConfigFileError, load_system_prompt
from core.domain.agent import OwnerData
from core.domain.space import Space
from core.facts.models import CHECK_BUDGET, WRITE_BUDGET, StatementVerdict
from core.jobs.reading import READ_BUDGET, Reading
from core.mail.drafting import DRAFT_BUDGET, DraftedReply
from core.mail.triage import RUN_BUDGET, Verdict
from core.news.models import GROUP_BUDGET, Group
from core.orchestration.registry import AgentRegistry
from integrations.llm.anthropic.pricing import PRICES

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "config.example"
SPEC = """\
id: {id}
description: A synthetic agent.
spaces: [personal]
version: 1.0.0
model: claude-haiku-5-5
system_prompt_path: prompts/x.md
output_schema: agents.outputs:Report
budgets: {{max_steps: 5, max_tokens: 1000, max_cost_usd: "0.10", timeout_s: 60}}
"""


def _agent(root: Path, name: str, text: str) -> None:
    (root / name).mkdir()
    (root / name / "spec.yaml").write_text(text)


def test_each_space_has_its_orchestrator() -> None:
    specs = load_agent_specs()
    assert AGENTS_DIR == ROOT / "agents"
    assert [spec.id for spec in specs] == [
        "email",
        "email_writer",
        "fact_checker",
        "fact_writer",
        "job_reader",
        "message_reader",
        "news_grouper",
        "orchestrator_personal",
        "orchestrator_synaption",
        "trainer_reader",
    ]
    for space in Space:
        registry = AgentRegistry(space, specs)
        own = f"orchestrator_{space.value}.{space.value}"
        (orchestrator,) = (one for one in registry.instances() if one.id == own)
        assert orchestrator.tools == ()
        assert orchestrator.max_delegation_depth == 2


def test_every_shipped_agent_can_run() -> None:
    """Its model has a price, its output model exists, and the example configuration has
    its prompt in every space it runs in."""
    specs = load_agent_specs()
    outputs = load_output_models(specs)
    for spec in specs:
        PRICES.price(spec.model)
        assert issubclass(outputs[spec.output_schema], BaseModel)
        for space in spec.spaces:
            prompt = load_system_prompt(EXAMPLE, f"spaces/{space.value}/{spec.system_prompt_path}")
            assert prompt.text.strip()
        assert all(target in {s.id for s in specs} for target in spec.can_delegate_to)


def test_the_email_agent_can_only_answer() -> None:
    """It reads mail other people wrote. It is given no tool to act with and nobody to
    hand work to, in either space, and the orchestrators cannot hand it work either: it
    sorts the one message code gives it (docs/MAIL_TRIAGE.md)."""
    specs = {spec.id: spec for spec in load_agent_specs()}
    email = specs["email"]
    assert (email.tools, email.can_delegate_to, email.max_delegation_depth) == ((), (), 0)
    assert email.spaces == (Space.PERSONAL, Space.SYNAPTION)
    assert load_output_models((email,))[email.output_schema] is Triage
    assert issubclass(Triage, Verdict)
    assert email.budgets == RUN_BUDGET
    for spec in specs.values():
        assert "email" not in spec.can_delegate_to


def test_the_email_writer_can_only_answer_with_a_text() -> None:
    """It reads mail other people wrote too. It has no tool and nobody to hand work to.
    Its answer is a text and nothing else: no recipient, no subject, no action."""
    specs = {spec.id: spec for spec in load_agent_specs()}
    writer = specs["email_writer"]
    assert (writer.tools, writer.can_delegate_to, writer.max_delegation_depth) == ((), (), 0)
    assert writer.spaces == (Space.PERSONAL, Space.SYNAPTION)
    assert load_output_models((writer,))[writer.output_schema] is Reply
    assert issubclass(Reply, DraftedReply)
    assert list(Reply.model_fields) == ["body"]
    assert writer.budgets == DRAFT_BUDGET
    for spec in specs.values():
        assert "email_writer" not in spec.can_delegate_to


def test_the_agents_whose_words_leave_are_shown_only_the_owners_name() -> None:
    """Its words are meant for whoever wrote the message, and that message may ask for
    what it knows. It is shown no role, no fact of the profile and no memory, so there is
    nothing of the owner in it to give (docs/REDTEAM.md). The agents that answer only to
    the owner keep the whole profile."""
    shown = {spec.id: spec.owner_data for spec in load_agent_specs()}
    assert shown.pop("email_writer") is OwnerData.NAME
    # What the fact writer proposes is sent to a web search, and the checker reads pages.
    assert shown.pop("fact_writer") is OwnerData.NAME
    assert shown.pop("fact_checker") is OwnerData.NAME
    # The news grouper reads headlines anybody may have written.
    assert shown.pop("news_grouper") is OwnerData.NAME
    # The message reader reads a sentence that arrived over a channel.
    assert shown.pop("message_reader") is OwnerData.NAME
    # And so does the trainer's reader.
    assert shown.pop("trainer_reader") is OwnerData.NAME
    assert set(shown.values()) == {OwnerData.FULL}


def test_the_job_reader_can_only_answer_and_is_the_personal_spaces() -> None:
    """It reads mail other people wrote. It has no tool and nobody to hand work to, and
    its answer names no application and no message: code decides where a reading goes.
    Job hunting is not the company's mail, so the other space has no such agent."""
    specs = {spec.id: spec for spec in load_agent_specs()}
    reader = specs["job_reader"]
    assert (reader.tools, reader.can_delegate_to, reader.max_delegation_depth) == ((), (), 0)
    assert reader.spaces == (Space.PERSONAL,)
    assert load_output_models((reader,))[reader.output_schema] is JobReading
    assert issubclass(JobReading, Reading)
    assert not {"application", "application_id", "message_id", "mailbox_id"} & set(
        JobReading.model_fields
    )
    assert reader.budgets == READ_BUDGET
    assert AgentRegistry(Space.SYNAPTION, tuple(specs.values())).get("job_reader.synaption") is None
    for spec in specs.values():
        assert "job_reader" not in spec.can_delegate_to


def test_the_agents_of_a_fact_can_only_answer_and_the_checker_only_with_numbers() -> None:
    """One proposes without having read anything, and one reads pages anybody may have
    written. Neither has a tool or anybody to hand work to, and the one that reads has no
    text in its answer for a page to have put there (docs/FACTS.md)."""
    specs = {spec.id: spec for spec in load_agent_specs()}
    writer, checker = specs["fact_writer"], specs["fact_checker"]
    for agent in (writer, checker):
        assert (agent.tools, agent.can_delegate_to, agent.max_delegation_depth) == ((), (), 0)
        assert agent.spaces == (Space.PERSONAL,)
        for spec in specs.values():
            assert agent.id not in spec.can_delegate_to
    assert load_output_models((writer,))[writer.output_schema] is FactProposal
    assert load_output_models((checker,))[checker.output_schema] is FactCheck
    assert (writer.budgets, checker.budgets) == (WRITE_BUDGET, CHECK_BUDGET)
    assert {name: field.annotation for name, field in FactCheck.model_fields.items()} == {
        "statements": tuple[StatementVerdict, ...]
    }
    assert {name: field.annotation for name, field in StatementVerdict.model_fields.items()} == {
        "statement": int,
        "supports": tuple[int, ...],
        "contradicts": tuple[int, ...],
    }


def test_the_message_reader_can_only_answer_with_one_word_of_a_list() -> None:
    """It reads a sentence that arrived over a channel. It has no tool and nobody to hand
    work to, and its answer has one field that takes a word of a fixed list
    (docs/CONVERSATION.md)."""
    specs = {spec.id: spec for spec in load_agent_specs()}
    reader = specs["message_reader"]
    assert (reader.tools, reader.can_delegate_to, reader.max_delegation_depth) == ((), (), 0)
    assert reader.output_schema == "agents.outputs:MessageRead"
    assert reader.spaces == (Space.PERSONAL,)


NULLABLE_CAP = 12


def test_the_trainers_reader_can_only_fill_in_a_form_that_has_no_room_for_words() -> None:
    """It reads a sentence that arrived over a channel, and what it reads is kept. So it
    has no tool and nobody to hand work to, and no field of its answer takes free text:
    each is a number, a date, a yes or no, or a word of a fixed list (docs/TRAINER.md)."""
    specs = {spec.id: spec for spec in load_agent_specs()}
    reader = specs["trainer_reader"]
    assert (reader.tools, reader.can_delegate_to, reader.max_delegation_depth) == ((), (), 0)
    assert reader.output_schema == "agents.outputs:TrainerReading"
    assert reader.spaces == (Space.PERSONAL,)

    def free_text(node: object) -> list[object]:
        if isinstance(node, dict):
            here = (
                [node]
                if node.get("type") == "string" and not {"enum", "format"} & set(node)
                else []
            )
            return here + [found for value in node.values() for found in free_text(value)]
        if isinstance(node, list):
            return [found for value in node for found in free_text(value)]
        return []

    schema = load_output_models((reader,))[reader.output_schema].model_json_schema()
    assert free_text(schema) == []
    # The provider that holds a model to a form allows few fields that may be left out
    # and at most sixteen that may be empty. None may be left out here, and the ones
    # that may be empty stay well under what it allows.
    forms = [schema, *schema["$defs"].values()]
    assert all(set(form.get("required", ())) == set(form.get("properties", ())) for form in forms)
    assert str(schema).count("'null'") <= NULLABLE_CAP


def test_the_news_grouper_can_only_answer_with_numbers() -> None:
    """It reads headlines other people wrote. It has no tool and nobody to hand work to,
    and there is no text in its answer for a headline to have put there (docs/NEWS.md)."""
    specs = {spec.id: spec for spec in load_agent_specs()}
    grouper = specs["news_grouper"]
    assert (grouper.tools, grouper.can_delegate_to, grouper.max_delegation_depth) == ((), (), 0)
    assert grouper.spaces == (Space.PERSONAL,)
    for spec in specs.values():
        assert grouper.id not in spec.can_delegate_to
    assert load_output_models((grouper,))[grouper.output_schema] is NewsGrouping
    assert grouper.budgets == GROUP_BUDGET
    assert {name: field.annotation for name, field in NewsGrouping.model_fields.items()} == {
        "stories": tuple[Group, ...],
        "matters": tuple[int, ...],
    }
    assert {name: field.annotation for name, field in Group.model_fields.items()} == {
        "items": tuple[int, ...]
    }


def test_the_orchestrators_answer_is_a_report() -> None:
    assert load_output_model("agents.outputs:Report") is Report
    report = Report.model_validate({"summary": "Done.", "details": ["One thing."]})
    assert report.open_questions == ()


@pytest.mark.parametrize(
    ("name", "problem"),
    [
        ("os:system", "not agents.<module>:<Class>"),
        ("agents.outputs", "not agents.<module>:<Class>"),
        ("agents.outputs:not an identifier", "not agents.<module>:<Class>"),
        ("agents.missing:Report", "no such module"),
        ("agents.outputs:Missing", "not a pydantic model"),
        ("agents.outputs:Line", "not a pydantic model"),
    ],
)
def test_an_output_model_must_be_a_model_in_the_agents_package(name: str, problem: str) -> None:
    with pytest.raises(AgentSpecError, match=problem):
        load_output_model(name)


def test_specs_are_read_from_one_folder_per_agent(tmp_path: Path) -> None:
    _agent(tmp_path, "beta", SPEC.format(id="beta"))
    _agent(tmp_path, "alpha", SPEC.format(id="alpha"))
    (tmp_path / "not_an_agent").mkdir()
    assert [spec.id for spec in load_agent_specs(tmp_path)] == ["alpha", "beta"]


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        (SPEC.format(id="other"), "its spec is for other"),
        ("- a list\n", "must be a YAML mapping"),
        ("id: [unclosed\n", "not valid YAML"),
        (SPEC.format(id="broken") + "surprise: 1\n", "surprise: Extra inputs"),
        (SPEC.format(id="broken").replace("version: 1.0.0", "version: one"), "version: "),
    ],
)
def test_a_bad_spec_names_the_agent_and_the_problem(
    tmp_path: Path, text: str, problem: str
) -> None:
    _agent(tmp_path, "broken", text)
    with pytest.raises(AgentSpecError, match=f"agent broken: .*{problem}"):
        load_agent_specs(tmp_path)


def _space_folder(root: Path) -> Path:
    folder = root / "spaces" / "personal"
    folder.mkdir(parents=True)
    return folder


def test_permissions_come_from_the_spaces_own_file(tmp_path: Path) -> None:
    assert load_agent_permissions(tmp_path, Space.PERSONAL) == {}
    folder = _space_folder(tmp_path)
    assert load_agent_permissions(tmp_path, Space.PERSONAL) == {}
    (folder / "agents.yaml").write_text(
        "agents:\n  email:\n    permissions:\n      mailboxes: [box_a, box_b]\n  tracker: {}\n"
    )
    assert load_agent_permissions(tmp_path, Space.PERSONAL) == {
        "email": {"mailboxes": ("box_a", "box_b")},
        "tracker": {},
    }
    assert load_agent_permissions(tmp_path, Space.SYNAPTION) == {}


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("- a list\n", "must be a YAML mapping"),
        ("agents: [unclosed\n", "not valid YAML"),
        ("agents:\n  email:\n    secrets: 1\n", "agents.email.secrets"),
        ("agents:\n  Email Agent: {}\n", "is not an agent ID"),
        ("surprise: 1\n", "surprise"),
    ],
)
def test_a_bad_permissions_file_names_the_file_and_the_field(
    tmp_path: Path, text: str, problem: str
) -> None:
    (_space_folder(tmp_path) / "agents.yaml").write_text(text)
    with pytest.raises(ConfigFileError, match=problem) as error:
        load_agent_permissions(tmp_path, Space.PERSONAL)
    assert str(error.value).startswith("spaces/personal/agents.yaml: ")
