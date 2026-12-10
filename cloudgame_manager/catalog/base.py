"""Abstract GameAdapter and declarative GameSpec for cloud game engines."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from cloudgame_manager.models import GameInstanceRecord, ManagerSettings, QueuedTask


@dataclass(frozen=True)
class GameSpec:
    """Static catalog descriptor for a supported cloud-game backend."""

    id: str
    name: str
    game_name: str
    description: str
    default_repo_url: str
    default_branch: str = "main"
    default_port: int = 15074
    health_path: str = "/api/health"
    supports_cdp: bool = True
    supports_webui_proxy: bool = True
    tags: list[str] = field(default_factory=list)
    capabilities: list[str] = field(default_factory=list)
    submodule_paths: list[str] = field(default_factory=list)
    runtime_type: str = "python"  # "python" | "dotnet" | "binary"
    docs_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class GameAdapter(ABC):
    """Per-game integration contract for installation, launch, and queued task execution."""

    spec: GameSpec

    @abstractmethod
    def build_install_commands(
        self,
        *,
        repo_dir: Path,
        venv_python: Path,
        use_uv: bool,
        pypi_index_url: str = "",
    ) -> list[tuple[str, list[str]]]:
        """Return ordered (stage_label, command_argv) steps to install dependencies."""

    def build_runtime_install_commands(
        self,
        *,
        game_dir: Path,
        repo_dir: Path,
        venv_python: Path,
        use_uv: bool,
        pypi_index_url: str = "",
        git_mirror_prefix: str = "",
    ) -> list[tuple[str, list[str]]]:
        """Extended install hook with access to game_dir and git_mirror_prefix (used by non-Python runtimes)."""
        return self.build_install_commands(
            repo_dir=repo_dir,
            venv_python=venv_python,
            use_uv=use_uv,
            pypi_index_url=pypi_index_url,
        )

    def post_install(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        browser_profiles_dir: Path,
    ) -> None:
        """Optional idempotent setup hook run after dependencies are installed."""

    @abstractmethod
    def build_launch_command(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        venv_python: Path,
    ) -> list[str]:
        """Return command argv to start the game's HTTP server on 127.0.0.1."""

    @abstractmethod
    def build_launch_env(
        self,
        *,
        instance: GameInstanceRecord,
        game_dir: Path,
        repo_dir: Path,
        settings: ManagerSettings,
        browser_cdp_url: str,
        browser_profiles_dir: Path,
    ) -> dict[str, str]:
        """Return environment variables injected into the game subprocess."""

    def auth_headers(self, instance: GameInstanceRecord) -> dict[str, str]:
        if not instance.internal_token:
            return {}
        return {"Authorization": f"Bearer {instance.internal_token}"}

    @abstractmethod
    async def execute_queued_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
        task: QueuedTask,
        stop_event: asyncio.Event,
    ) -> dict[str, Any]:
        """Dispatch a queued task to the running game backend and wait until completion."""

    @abstractmethod
    async def abort_running_task(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        instance: GameInstanceRecord,
    ) -> None:
        """Request immediate stop of the currently running task on the game backend."""
