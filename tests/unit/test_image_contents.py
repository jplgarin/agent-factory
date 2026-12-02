"""The image is built from an allow-list of folders. A package that is added to the project
and not to that list would be missing from the image, and only the stack job would notice."""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _packages() -> list[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    return project["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"]


def test_every_package_of_the_project_reaches_the_image() -> None:
    packages = _packages()
    assert {"core", "apps", "db", "integrations", "agents"} <= set(packages)
    allowed = (ROOT / ".dockerignore").read_text().splitlines()
    dockerfile = (ROOT / "infra" / "Dockerfile").read_text()
    for package in packages:
        assert f"!{package}/" in allowed, f"{package} is not allowed through .dockerignore"
        assert f"COPY {package} ./{package}" in dockerfile, f"{package} is not copied"


def test_every_agent_folder_holds_a_spec() -> None:
    folders = [p for p in (ROOT / "agents").iterdir() if p.is_dir() and p.name != "__pycache__"]
    assert folders
    assert [p.name for p in folders if not (p / "spec.yaml").is_file()] == []
