from avatar.core.config import Settings
from avatar.sandbox.backend import SandboxBackend
from avatar.sandbox.opensandbox_backend import OpenSandboxBackend


def create_sandbox_backend(settings: Settings) -> SandboxBackend:
    return OpenSandboxBackend(settings)
