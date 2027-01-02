"""The form check, with a stand-in for the provider. The live run is manual
(`make forms-live`)."""

from collections.abc import Mapping

import pytest
from pydantic import JsonValue

from apps.shared.agent_specs import load_agent_specs, load_output_models
from core.llm.provider import LLMError
from core.trainer.reading import DAY_AGENT, PROFILE_AGENT
from integrations.llm.anthropic.provider import MAX_FORM_FIELDS
from scripts import form_check
from scripts.form_check import NOT_ASKED, OK, REFUSED, Form, Verdict

TOO_LARGE = "The compiled grammar is too large, which would cause performance issues."


class Provider:
    """Takes every form but the ones it is told to refuse or to fail on."""

    def __init__(
        self,
        *,
        refuses: Mapping[str, str] | None = None,
        fails: Mapping[str, LLMError] | None = None,
    ) -> None:
        self._refuses = dict(refuses or {})
        self._fails = dict(fails or {})
        self.asked: list[tuple[str, str]] = []

    async def ask(self, model: str, schema: Mapping[str, JsonValue]) -> str | None:
        title = str(schema["title"])
        self.asked.append((model, title))
        if title in self._fails:
            raise self._fails[title]
        return self._refuses.get(title)


def shipped() -> tuple[Form, ...]:
    specs = load_agent_specs()
    return form_check.forms(specs, load_output_models(specs))


def test_every_agents_form_is_shown_once_for_each_model_it_is_used_on() -> None:
    specs = load_agent_specs()
    shown = shipped()
    # Every agent is somewhere, and no form is asked about twice on the same model.
    assert sorted(agent for form in shown for agent in form.agents) == [s.id for s in specs]
    assert len({(form.model, form.name) for form in shown}) == len(shown)
    by_agent = {agent: form for form in shown for agent in form.agents}
    # The two orchestrators answer with one form on one model: one question.
    assert by_agent["orchestrator_personal"] is by_agent["orchestrator_synaption"]
    # What is asked about is the form a run sends, and with the model the agent runs on.
    for spec in specs:
        form = by_agent[spec.id]
        assert (form.model, form.name) == (spec.model, spec.output_schema)
    assert by_agent[PROFILE_AGENT].schema["title"] == "TrainerProfileReading"
    assert (by_agent[PROFILE_AGENT].fields, by_agent[DAY_AGENT].fields) == (28, 17)


async def test_forms_the_provider_takes_pass_and_each_is_asked_about_once() -> None:
    provider = Provider()
    shown = shipped()
    verdicts = await form_check.check(shown, provider.ask)
    assert [verdict.outcome for verdict in verdicts] == [OK] * len(shown)
    assert form_check.passed(verdicts)
    assert len(provider.asked) == len(shown)
    said = form_check.report(verdicts)
    assert f"{len(shown)} of {len(shown)} forms taken by the provider." in said
    assert "trainer_profile_reader: TrainerProfileReading on claude-sonnet-5-5, 28 fields" in said
    assert "message_reader: MessageRead on claude-haiku-5-5, 2 fields\n" in said
    assert "REFUSED" not in said


async def test_a_form_the_provider_refuses_fails_the_check_with_what_it_said() -> None:
    provider = Provider(refuses={"TrainerProfileReading": TOO_LARGE})
    shown = shipped()
    verdicts = await form_check.check(shown, provider.ask)
    refused = [verdict for verdict in verdicts if verdict.outcome == REFUSED]
    assert [verdict.form.agents for verdict in refused] == [(PROFILE_AGENT,)]
    assert not form_check.passed(verdicts)
    # The others were still asked about: one refusal does not hide another.
    assert len(provider.asked) == len(shown)
    said = form_check.report(verdicts)
    assert f"the provider said: {TOO_LARGE}" in said
    assert f"{len(shown) - 1} of {len(shown)} forms taken by the provider." in said


@pytest.mark.parametrize(
    ("kind", "hint"),
    [
        ("unauthorized", "The API rejected the key."),
        ("timeout", "run it again"),
        ("something_new", "The call failed before the form was judged."),
    ],
)
async def test_a_form_that_could_not_be_asked_about_is_not_passed_and_not_called_refused(
    kind: str, hint: str
) -> None:
    provider = Provider(fails={"TrainerDayReading": LLMError(kind, retryable=False)})
    verdicts = await form_check.check(shipped(), provider.ask)
    (unasked,) = [verdict for verdict in verdicts if verdict.outcome == NOT_ASKED]
    assert (unasked.form.agents, unasked.why) == ((DAY_AGENT,), kind)
    assert not form_check.passed(verdicts)
    said = form_check.report(verdicts)
    assert f"{kind}: " in said
    assert hint in said
    assert "REFUSED" not in said


def test_a_form_over_what_we_allow_is_said_to_be_even_when_the_provider_takes_it() -> None:
    fields: dict[str, JsonValue] = {
        f"f{n}": {"type": "integer"} for n in range(MAX_FORM_FIELDS + 1)
    }
    large = Form(
        model="claude-sonnet-5-5",
        name="agents.outputs:Large",
        agents=("someone",),
        schema={"title": "Large", "type": "object", "properties": fields},
    )
    said = form_check.report([Verdict(large, OK)])
    assert f"{MAX_FORM_FIELDS + 1} fields (over the {MAX_FORM_FIELDS} we allow)" in said


def test_no_forms_is_not_a_pass() -> None:
    assert not form_check.passed(())


def test_without_a_key_nothing_is_asked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AF_ANTHROPIC_API_KEY", raising=False)
    assert form_check.main() == 2
    assert "make forms-live" in capsys.readouterr().err
