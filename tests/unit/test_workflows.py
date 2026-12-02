"""GitHub Actions workflows that hold a secret. The repository is public (SPEC 2.1): a workflow
with a secret must not be startable by a pull request, and nothing a person types when
starting it may be pasted into a shell script."""

import re
from pathlib import Path
from typing import Any

import yaml

from integrations.llm.anthropic.pricing import PRICES

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
SECRET = re.compile(r"\$\{\{\s*secrets\.([A-Za-z0-9_]+)\s*\}\}")
EXPRESSION = re.compile(r"\$\{\{")
# Triggers that run code from a pull request, or from anyone who can open one.
UNTRUSTED_TRIGGERS = {"pull_request", "pull_request_target", "issue_comment", "issues", "fork"}


def _workflows() -> dict[str, dict[Any, Any]]:
    found = {path.name: yaml.safe_load(path.read_text()) for path in WORKFLOWS.glob("*.y*ml")}
    assert found
    return found


def _on(workflow: dict[Any, Any]) -> Any:
    # YAML reads the bare key `on` as the boolean true.
    return workflow["on"] if "on" in workflow else workflow[True]


def _triggers(workflow: dict[Any, Any]) -> set[str]:
    on = _on(workflow)
    return {on} if isinstance(on, str) else set(on)


def _steps(workflow: dict[Any, Any]) -> list[dict[str, Any]]:
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


def _secrets(text: str) -> set[str]:
    return set(SECRET.findall(text)) - {"GITHUB_TOKEN"}


def test_a_workflow_with_a_secret_cannot_be_started_by_a_pull_request() -> None:
    with_secrets = {
        name: _triggers(workflow)
        for name, workflow in _workflows().items()
        if _secrets((WORKFLOWS / name).read_text())
    }
    assert with_secrets == {"llm-smoke.yml": {"workflow_dispatch"}}
    for triggers in with_secrets.values():
        assert triggers.isdisjoint(UNTRUSTED_TRIGGERS)


def test_a_secret_reaches_only_the_step_that_needs_it_as_an_environment_variable() -> None:
    workflow = _workflows()["llm-smoke.yml"]
    holders = [step for step in _steps(workflow) if _secrets(yaml.safe_dump(step))]
    assert [step["name"] for step in holders] == ["Run the smoke test"]
    (step,) = holders
    assert _secrets(str(step["env"]["AF_ANTHROPIC_API_KEY"])) == {"AF_ANTHROPIC_API_KEY"}
    assert not _secrets(step["run"])
    assert not _secrets(yaml.safe_dump({k: v for k, v in workflow.items() if k != "jobs"}))
    for job in workflow["jobs"].values():
        assert "env" not in job


def test_no_workflow_pastes_an_expression_into_a_shell_script() -> None:
    """`${{ ... }}` inside `run:` is replaced before the shell starts, so a crafted input or
    branch name would be run as code. Values go through `env:` instead."""
    pasted = [
        f"{name}: {step.get('name', step['run'].splitlines()[0])}"
        for name, workflow in _workflows().items()
        for step in _steps(workflow)
        if "run" in step and EXPRESSION.search(step["run"])
    ]
    assert pasted == []


def test_every_workflow_can_only_read_the_repository() -> None:
    for name, workflow in _workflows().items():
        assert workflow.get("permissions") == {"contents": "read"}, name


def test_the_smoke_test_offers_only_models_that_have_a_price() -> None:
    workflow = _workflows()["llm-smoke.yml"]
    model = _on(workflow)["workflow_dispatch"]["inputs"]["model"]
    assert model["type"] == "choice"
    assert set(model["options"]) == set(PRICES.prices)
    assert model["default"] in model["options"]
