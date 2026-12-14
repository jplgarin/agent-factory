"""What `scripts/backup.sh` and `scripts/collation.sh` need to run for real against a
Postgres server, with a stand-in for Docker.

The scripts talk to Docker. Here a stand-in called `docker` runs the same commands on
this machine: the sealing command with this Python, and what a script runs "inside the
Postgres container" inside the test database's own container, or, where that database is
not a container, with the Postgres tools of this machine.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.db.conftest import ROOT, SUPERUSER, Database, Server

PASSPHRASE = "a passphrase for the tests, long enough"
SERVER_MAJOR = "16"


def _tools() -> Path | None:
    """Where this machine has the Postgres tools of the server's own version. A newer
    `pg_dump` writes a dump an older server cannot restore, which is not what happens in
    the stack: there the tools are the Postgres container's own."""
    for folder in (Path(f"/usr/lib/postgresql/{SERVER_MAJOR}/bin"), None):
        dump = folder / "pg_dump" if folder else shutil.which("pg_dump")
        if not dump or not Path(dump).exists():
            continue
        version = subprocess.run(  # noqa: S603
            [str(dump), "--version"], capture_output=True, text=True, check=False
        ).stdout
        if f" {SERVER_MAJOR}." in version:
            return Path(dump).parent
    return None


TOOLS = _tools()

DOCKER = """#!/bin/sh
# Stands in for Docker in tests/db/test_backup_script.py.
echo "$@" >> "$AF_TEST_DOCKER_LOG"
if [ "$1" = run ]; then
    while [ "$1" != "agent-factory:dev" ]; do shift; done
    shift
    if [ "$4" = seal ] && [ -n "$AF_TEST_BROKEN_SEAL" ]; then
        cat > /dev/null
        printf 'AFBK1 and then nothing that opens'
        exit 0
    fi
    exec "$AF_TEST_PYTHON" -m apps.backup "$4"
elif [ "$1 $2 $3 $4" = "compose exec -T postgres" ]; then
    if [ -n "$AF_TEST_PG_CONTAINER" ]; then
        exec "$AF_TEST_REAL_DOCKER" exec -i "$AF_TEST_PG_CONTAINER" sh -c "$7"
    fi
    exec sh -c "$7"
elif [ "$1 $2" = "compose stop" ] || [ "$1 $2" = "compose start" ]; then
    exit 0
fi
echo "unexpected: $*" >&2
exit 64
"""


class Bench:
    def __init__(self, root: Path, backups: Path, env: dict[str, str]) -> None:
        self.root, self.backups, self.env = root, backups, env

    def run(self, *arguments: str, **changes: str) -> subprocess.CompletedProcess[str]:
        return self.script("backup.sh", *arguments, **changes)

    def script(
        self, name: str, *arguments: str, **changes: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            ["bash", str(self.root / "scripts" / name), *arguments],  # noqa: S607
            env=self.env | changes,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def files(self) -> list[str]:
        """The backups in the folder, and whatever was left half written."""
        return sorted(p.name for p in self.backups.iterdir() if ".afbk" in p.name)

    def anchors(self) -> list[list[str]]:
        file = self.backups / "audit-anchors.log"
        return [line.split() for line in file.read_text().splitlines()] if file.exists() else []

    def docker_calls(self) -> list[str]:
        return Path(self.env["AF_TEST_DOCKER_LOG"]).read_text().splitlines()


def bench(tmp_path: Path, server: Server, database: Database) -> Bench:
    """A copy of the scripts in a folder of their own, with an `.env` and a configuration
    next to it as on the owner's machine."""
    # Where the test database is a real container, what the script runs "inside the
    # Postgres container" runs inside that one, with its own tools. Otherwise with the
    # tools of this machine, if it has the server's version of them.
    container = getattr(server.container.get_wrapped_container(), "id", None)
    real_docker = shutil.which("docker")
    in_container = bool(container and real_docker)
    if not in_container and TOOLS is None:
        pytest.skip(f"no Postgres {SERVER_MAJOR} tools here, and the database is no container")
    root, backups, shim = tmp_path / "root", tmp_path / "backups", tmp_path / "bin"
    for folder in (root / "scripts", root / "config" / "spaces" / "personal", backups, shim):
        folder.mkdir(parents=True)
    for script in ("backup.sh", "collation.sh"):
        shutil.copy(ROOT / "scripts" / script, root / "scripts" / script)
    (root / "config" / "spaces" / "personal" / "mailboxes.yaml").write_text("mailboxes: []\n")
    (root / "config" / ".git").mkdir()
    (root / "config" / ".git" / "objects").write_text("not part of a backup")
    (root / ".env").write_text(
        f"AF_KEK_PERSONAL=1:the-key-that-opens-the-tokens\nAF_BACKUP_PASSWORD={PASSPHRASE}\n"
        f"AF_BACKUP_DIR_HOST={backups}\nAF_CONFIG_DIR_HOST=./config\n"
    )
    docker = shim / "docker"
    docker.write_text(DOCKER)
    docker.chmod(0o755)
    env = {
        "PATH": f"{shim}:{TOOLS or shim}:{os.environ['PATH']}",
        "AF_TEST_PG_CONTAINER": str(container) if in_container else "",
        "AF_TEST_REAL_DOCKER": real_docker or "",
        "HOME": str(tmp_path),
        "LC_ALL": "C.UTF-8",
        "PYTHONPATH": str(ROOT),
        "AF_TEST_PYTHON": sys.executable,
        "AF_TEST_DOCKER_LOG": str(tmp_path / "docker.log"),
        "AF_TEST_BROKEN_SEAL": "",
        # What the Postgres container has in its own environment.
        "POSTGRES_USER": SUPERUSER,
        "PGPASSWORD": server.passwords[SUPERUSER],
        "PGHOST": database.host,
        "PGPORT": str(database.port),
        "AF_BACKUP_DATABASE": database.name,
    }
    return Bench(root, backups, env)
