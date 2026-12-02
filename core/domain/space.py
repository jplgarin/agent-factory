from enum import StrEnum


class Space(StrEnum):
    """An isolated tenant. Every resource belongs to exactly one space."""

    PERSONAL = "personal"
    SYNAPTION = "synaption"

    @property
    def temporal_namespace(self) -> str:
        return f"af-{self.value}"

    @property
    def task_queue(self) -> str:
        return f"af-{self.value}"

    @property
    def db_role(self) -> str:
        """The Postgres login role that sees only this space's rows (ADR 0002)."""
        return f"af_{self.value}"

    @property
    def gateway_db_role(self) -> str:
        """The role the gateway uses for this space. It reads what the owner may see and is
        the only role that can record the owner's decision on an approval."""
        return f"af_gateway_{self.value}"
