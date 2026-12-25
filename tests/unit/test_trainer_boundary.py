"""The trainer is the one part of the conversation that writes. So what its code can
reach is held down here: its own rules, its own tables and the one run that reads a
sentence. Nothing of mail, of sending, or of any other part of the system
(docs/TRAINER.md, ADR 0009)."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TRAINER = sorted(
    [
        *(ROOT / "core" / "trainer").glob("*.py"),
        ROOT / "apps" / "worker" / "trainer.py",
        ROOT / "apps" / "shared" / "trainer.py",
        ROOT / "db" / "trainer.py",
    ]
)
# Every module of the project the trainer's code may import, and why it is here.
ALLOWED = {
    # Its own rules and words.
    "core.trainer",
    # The basic nouns of the system: a space, a budget, a task, an agent's name.
    "core.domain",
    # A run's brief and its result, and the fence around what a person wrote.
    "core.orchestration.brief",
    "core.runtime.state",
    "core.untrusted",
    # A reply as the channel carries it, and how a message is compared and cleaned. No
    # code that sends.
    "core.messaging.models",
    "core.messaging.inbound",
    # Its own tables, a sealed value as columns, and the sealing itself.
    "db.trainer",
    "db.models",
    "db.sealed",
    "integrations.crypto.envelope",
    # Its own settings file, and the one request that starts a run of its reader.
    "apps.shared.trainer",
    "apps.shared.space_config",
    "apps.worker.messages",
}


def imported(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            # `from db import trainer` names the module `db.trainer`.
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def own(name: str) -> bool:
    return name.split(".")[0] in {"core", "apps", "db", "integrations", "agents"}


def allowed(name: str) -> bool:
    return any(name == module or name.startswith(f"{module}.") for module in ALLOWED) or any(
        module.startswith(f"{name}.") for module in ALLOWED
    )


def test_the_trainers_code_is_all_here() -> None:
    assert len(TRAINER) >= 11
    assert all(path.is_file() for path in TRAINER)


def test_the_trainer_reaches_only_its_own_rules_its_own_tables_and_its_reader() -> None:
    beyond = {
        str(path.relative_to(ROOT)): sorted(
            name for name in imported(path) if own(name) and not allowed(name)
        )
        for path in TRAINER
    }
    assert {path: names for path, names in beyond.items() if names} == {}


def test_the_check_would_see_mail_and_sending() -> None:
    for name in (
        "apps.worker.messaging",
        "apps.worker.mail_sending",
        "core.mail.reply",
        "db.mail_sends",
        "db.messaging",
        "integrations.messaging.telegram",
        "integrations.mail.tools",
        "core.messaging.render",
    ):
        assert own(name)
        assert not allowed(name)
