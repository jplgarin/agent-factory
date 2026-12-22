"""What a workflow shares with the process it runs in (apps/worker/worker.py).

Workflow code is loaded again for every run, inside a sandbox, except for the modules
named in `PASSTHROUGH_MODULES`. A module of messages that is left off that list still
works, so nothing fails on the day one is forgotten: it is loaded again for each run and
is a different class inside a workflow than outside it. Two were forgotten that way. This
holds the list to the files that exist, and every workflow to the modules it may share.
"""

import ast
from pathlib import Path

from apps.worker.worker import PASSTHROUGH_MODULES, WORKFLOWS

WORKER = Path(__file__).resolve().parents[2] / "apps" / "worker"


def test_every_module_of_messages_is_shared_with_the_workflows() -> None:
    written = {f"apps.worker.{path.stem}" for path in WORKER.glob("*messages.py")}
    # The glob is doing its work: these two are the oldest and the newest of them.
    assert {"apps.worker.messages", "apps.worker.spend_messages"} <= written
    assert written <= set(PASSTHROUGH_MODULES)


def test_nothing_is_shared_that_is_no_longer_there() -> None:
    ours = [name for name in PASSTHROUGH_MODULES if name.startswith("apps.worker.")]
    assert ours
    for name in ours:
        assert (WORKER / f"{name.rsplit('.', 1)[1]}.py").is_file(), name


def test_a_workflow_imports_nothing_of_this_project_that_is_not_shared() -> None:
    """A module of workflows is what the sandbox loads again. Whatever it imports from
    this project has to be on the list, or be another module of workflows."""
    modules = {workflow.__module__ for workflow in WORKFLOWS}
    shared = tuple(PASSTHROUGH_MODULES)
    for module in sorted(modules):
        tree = ast.parse((WORKER / f"{module.rsplit('.', 1)[1]}.py").read_text())
        imported: set[str] = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            if node.module == "apps.worker":
                # `from apps.worker import catalog` names the module by its last part.
                imported |= {f"apps.worker.{alias.name}" for alias in node.names}
            else:
                imported.add(node.module)
        for name in sorted(imported):
            if not name.startswith(("apps.", "core", "db", "integrations")):
                continue
            is_shared = any(name == one or name.startswith(f"{one}.") for one in shared)
            assert is_shared or name in modules, f"{module} imports {name}"
