"""Declarative catalog registry of supported cloud game engines."""

from __future__ import annotations

from cloudgame_manager.catalog.base import GameAdapter, GameSpec
from cloudgame_manager.catalog.bgi import BgiAdapter
from cloudgame_manager.catalog.m7a import M7aAdapter
from cloudgame_manager.catalog.okef import OkefAdapter
from cloudgame_manager.catalog.oknte import OknteAdapter
from cloudgame_manager.catalog.okww import OkwwAdapter
from cloudgame_manager.catalog.zzz import ZzzAdapter


class GameCatalog:
    """In-memory registry of supported GameAdapter implementations."""

    def __init__(self, adapters: list[GameAdapter] | None = None):
        self._adapters: dict[str, GameAdapter] = {}
        for adapter in (
            adapters
            if adapters is not None
            else [OkwwAdapter(), M7aAdapter(), OkefAdapter(), OknteAdapter(), BgiAdapter(), ZzzAdapter()]
        ):
            self.register(adapter)

    def register(self, adapter: GameAdapter) -> None:
        self._adapters[adapter.spec.id] = adapter

    def get(self, game_id: str) -> GameAdapter | None:
        return self._adapters.get(game_id)

    def list_specs(self) -> list[GameSpec]:
        return [adapter.spec for adapter in self._adapters.values()]

    def list_ids(self) -> list[str]:
        return list(self._adapters.keys())
