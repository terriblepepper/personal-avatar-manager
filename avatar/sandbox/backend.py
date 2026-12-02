"""Application contract for a single authorized Python execution."""
from collections.abc import Callable
from dataclasses import dataclass
from typing import BinaryIO, Protocol
from avatar.core.resource_budget import SandboxBudget


@dataclass(frozen=True)
class VerifiedInput:
    size: int
    read: Callable[[BinaryIO | bool], bytes | None]

    def __call__(self):
        return self.read(True)


class SandboxExecutionError(RuntimeError):
    """The operation has a known failure outcome."""


class SandboxUnavailable(SandboxExecutionError):
    def __init__(self):
        super().__init__('服务器的 Python 沙箱运行环境尚未就绪，请联系管理员检查 OpenSandbox。')


class PythonSandboxBackend(Protocol):
    @property
    def policy(self) -> SandboxBudget: ...
    def configure(self, policy: SandboxBudget) -> None: ...
    async def execute(self, user_id: str, resources: dict[str, bytes | Callable[[], bytes]],
                      script: str, args: list[str], *, timeout: float | None = None,
                      https_inputs: list[str] | None = None, authorize: Callable[[], None] | None = None) -> dict: ...
    async def healthcheck(self) -> dict: ...
    async def aclose(self) -> None: ...
