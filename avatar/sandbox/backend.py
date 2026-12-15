"""Application contracts for authorized, run-scoped code execution."""
from collections.abc import Callable
from dataclasses import dataclass
from typing import BinaryIO, Protocol
from avatar.core.resource_budget import SandboxBudget


@dataclass(frozen=True)
class VerifiedInput:
    size: int
    read: Callable[[BinaryIO | bool], bytes | None]
    digest: str | None = None

    def __call__(self):
        return self.read(True)


class SandboxExecutionError(RuntimeError):
    """The operation has a known failure outcome."""


class ImageMismatch(SandboxExecutionError):
    """A configuration error that cannot be fixed by retrying a warm refill."""


class SandboxUnavailable(SandboxExecutionError):
    def __init__(self):
        super().__init__('服务器的代码与命令沙箱运行环境尚未就绪，请联系管理员检查 Docker。')


class SandboxSession(Protocol):
    async def sync_inputs(self, resources, https_inputs=None) -> None: ...
    async def run_python(self, script, args, *, timeout=None, authorize=None, on_start=None) -> dict: ...
    async def run_bash(self, command, *, workdir='.', timeout=None, authorize=None, on_start=None) -> dict: ...
    async def aclose(self, *, completed: bool = True) -> None: ...


class SandboxBackend(Protocol):
    async def start(self, pressure_provider=None) -> None: ...
    async def open_session(self, user_id: str, run_id: str) -> SandboxSession: ...
    @property
    def policy(self) -> SandboxBudget: ...
    def configure(self, policy: SandboxBudget) -> None: ...
    async def execute(self, user_id: str, resources: dict[str, bytes | Callable[[], bytes]],
                      script: str, args: list[str], *, timeout: float | None = None,
                      https_inputs: list[str] | None = None, authorize: Callable[[], None] | None = None) -> dict: ...
    async def stats(self) -> dict: ...
    async def healthcheck(self) -> dict: ...
    async def aclose(self) -> None: ...
