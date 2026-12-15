from avatar.core.config import Settings
from avatar.sandbox.backend import SandboxBackend
from avatar.sandbox.docker_backend import DockerBackend


def create_sandbox_backend(settings: Settings) -> SandboxBackend:
    return DockerBackend(settings)
