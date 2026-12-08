"""A worker says so when its space's folder of the private configuration cannot be used
(apps/shared/checks.py).

The first real set-up had one wrong character in the path of that folder. Docker makes an
empty folder for a mount whose source does not exist, so the worker started, found no
mailboxes file, and answered as if the space had no mailboxes.
"""

import re
import shutil
from pathlib import Path

import pytest

from apps.shared.checks import configuration_check, configuration_problem
from apps.shared.health import run_checks
from apps.shared.space_config import ConfigFileError
from core.domain.space import Space

EXAMPLE = Path(__file__).resolve().parents[2] / "config.example"


@pytest.mark.parametrize("space", list(Space))
async def test_the_example_configuration_is_usable(space: Space) -> None:
    assert configuration_problem(EXAMPLE, space) is None
    await configuration_check(EXAMPLE, space)()


@pytest.mark.parametrize("space", list(Space))
async def test_an_empty_folder_is_named_as_the_problem(tmp_path: Path, space: Space) -> None:
    # What Docker leaves behind for a mount whose source does not exist.
    (tmp_path / "spaces" / space.value).mkdir(parents=True)
    missing = f"spaces/{space.value}/profile.yaml: no such file"
    assert configuration_problem(tmp_path, space) == missing
    with pytest.raises(ConfigFileError, match=re.escape(missing)):
        await configuration_check(tmp_path, space)()


async def test_a_folder_with_one_of_the_two_files_missing_or_broken_is_not_usable(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "spaces" / "personal"
    shutil.copytree(EXAMPLE / "spaces" / "personal", folder)
    assert configuration_problem(tmp_path, Space.PERSONAL) is None
    (folder / "preferences.yaml").unlink()
    assert configuration_problem(tmp_path, Space.PERSONAL) == (
        "spaces/personal/preferences.yaml: no such file"
    )
    (folder / "preferences.yaml").write_text("not: [valid")
    problem = configuration_problem(tmp_path, Space.PERSONAL)
    assert problem is not None
    assert problem.startswith("spaces/personal/preferences.yaml: not valid YAML")


async def test_the_other_spaces_folder_does_not_make_up_for_ones_own(tmp_path: Path) -> None:
    shutil.copytree(EXAMPLE / "spaces" / "synaption", tmp_path / "spaces" / "synaption")
    assert configuration_problem(tmp_path, Space.SYNAPTION) is None
    assert configuration_problem(tmp_path, Space.PERSONAL) is not None


async def test_the_folder_is_read_again_at_every_check(tmp_path: Path) -> None:
    """It is the source of truth and can change while the worker runs: a worker becomes
    ready when the folder is put right, and stops being ready when it is taken away."""
    folder = tmp_path / "spaces" / "personal"
    folder.mkdir(parents=True)
    checks = {"configuration": configuration_check(tmp_path, Space.PERSONAL)}
    assert await run_checks(checks, 1.0) == {"configuration": "fail"}
    shutil.copytree(EXAMPLE / "spaces" / "personal", folder, dirs_exist_ok=True)
    assert await run_checks(checks, 1.0) == {"configuration": "ok"}
    (folder / "profile.yaml").unlink()
    assert await run_checks(checks, 1.0) == {"configuration": "fail"}


async def test_what_is_said_about_a_broken_file_holds_nothing_out_of_it(tmp_path: Path) -> None:
    folder = tmp_path / "spaces" / "personal"
    shutil.copytree(EXAMPLE / "spaces" / "personal", folder)
    (folder / "profile.yaml").write_text("name: Alex Example\nsecret_thing: [unclosed\n")
    problem = configuration_problem(tmp_path, Space.PERSONAL)
    assert problem is not None
    assert "Alex" not in problem
    assert "secret_thing" not in problem
