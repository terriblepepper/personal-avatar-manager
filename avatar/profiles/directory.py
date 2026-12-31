"""Unified avatar directory query service backed by narrow public SQL projections."""
from __future__ import annotations

from avatar.contracts.directory import (
    AvatarDirectoryQuery,
    DirectoryMatch,
    match_directory,
)
from avatar.profiles.data_dictionaries import DataDictionaries
from avatar.profiles.repository import ProfileRepository


class AvatarDirectoryService:
    def __init__(self, database, *, data_dictionaries=None, system_settings=None):
        self.database = database
        self.data_dictionaries = data_dictionaries or (
            DataDictionaries(database, system_settings) if system_settings is not None else None
        )

    def enabled_teams(self) -> tuple[str, ...]:
        if self.data_dictionaries is None:
            return ()
        return tuple(self.data_dictionaries.enabled_options('teacher_team'))

    def search(
        self,
        query: AvatarDirectoryQuery,
        *,
        include_demo: bool = False,
        exclude_aic: str = '',
        db=None,
        rows=None,
        enabled_teams=None,
    ) -> DirectoryMatch:
        source_rows = rows if rows is not None else ProfileRepository(self.database).directory_catalog(include_demo, db=db)
        teams = tuple(enabled_teams) if enabled_teams is not None else self.enabled_teams()
        return match_directory(source_rows, query, enabled_teams=teams, exclude_aic=exclude_aic)
