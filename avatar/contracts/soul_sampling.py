"""Conversation sampling consumed by private Soul builds and style learning."""
from typing import Protocol

from avatar.contracts.db import DbSession


class SoulSamplingPort(Protocol):
    def owned_conversation(self, db: DbSession, owner: str, identifier: str) -> dict | None: ...
    def available(self, db: DbSession, owner: str, identifiers: list[str]) -> set[str]: ...
    def samples(self, db: DbSession, owner: str, cursors: dict[str, int], limit: int) -> list[dict]: ...
