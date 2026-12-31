"""The brain holds what agents will go by, so what its own code can reach is held down
here: its rules, its two tables, the sealing and the audit log. No model, no mail, no
sending and no memory (docs/BRAIN.md, ADR 0010)."""

from pathlib import Path

from tests.unit.test_trainer_boundary import imported, own

ROOT = Path(__file__).resolve().parents[2]
BRAIN = sorted(
    [
        *(ROOT / "core" / "brain").glob("*.py"),
        ROOT / "apps" / "worker" / "brain.py",
        ROOT / "apps" / "worker" / "brain_messages.py",
        ROOT / "apps" / "worker" / "brain_workflows.py",
        ROOT / "apps" / "shared" / "brain.py",
        ROOT / "db" / "brain.py",
    ]
)
# Every module of the project the brain's code may import, and why it is here.
ALLOWED = {
    # Its own rules and words.
    "core.brain",
    # The basic nouns of the system: a space.
    "core.domain",
    # A reply as the channel carries it. No code that sends.
    "core.messaging.models",
    # That a line was kept or taken back is written in the audit log.
    "core.audit.chain",
    "db.audit",
    # Its own tables, a sealed value as columns, and the sealing itself.
    "db.brain",
    "db.models",
    "db.sealed",
    "integrations.crypto.envelope",
    # Its own settings file and what its workflows carry.
    "apps.shared.brain",
    "apps.shared.space_config",
    "apps.worker.brain_messages",
}


def allowed(name: str) -> bool:
    return any(name == module or name.startswith(f"{module}.") for module in ALLOWED) or any(
        module.startswith(f"{name}.") for module in ALLOWED
    )


def test_the_brains_code_is_all_here() -> None:
    assert len(BRAIN) >= 9
    assert all(path.is_file() for path in BRAIN)


def test_the_brain_reaches_only_its_own_rules_its_own_tables_and_the_audit_log() -> None:
    beyond = {
        str(path.relative_to(ROOT)): sorted(
            name for name in imported(path) if own(name) and not allowed(name)
        )
        for path in BRAIN
    }
    assert {path: names for path, names in beyond.items() if names} == {}


def test_nothing_of_a_model_or_of_mail_is_within_its_reach() -> None:
    reached = {name for path in BRAIN for name in imported(path) if own(name)}
    for part in ("core.llm", "integrations.llm", "agents", "core.mail", "core.memory", "db.mail"):
        assert not any(name == part or name.startswith(f"{part}.") for name in reached), part
