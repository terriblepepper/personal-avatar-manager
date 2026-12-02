"""Map the platform storage budget to the workload's private shared-memory mount."""
from opensandbox_server import cli
from opensandbox_server.services import factory
from opensandbox_server.services.docker import DockerSandboxService
from opensandbox_server.services.docker.runtime import OPENSANDBOX_DIR


class AvatarDockerService(DockerSandboxService):
    def _base_host_config_kwargs(self, mem_limit, nano_cpus, network_mode, gpu_count=None, disk_quota=None):
        if not disk_quota or not mem_limit or disk_quota > mem_limit:
            raise ValueError('A storage budget within container memory is required')
        config = super()._base_host_config_kwargs(mem_limit, nano_cpus, network_mode, gpu_count)
        config.update(shm_size=disk_quota, read_only=True)
        return config

    def _ensure_directory(self, container, path, sandbox_id=None):
        # The egress runtime volume supplies this mountpoint before upstream injects execd.
        if path != OPENSANDBOX_DIR:
            super()._ensure_directory(container, path, sandbox_id)


if __name__ == '__main__':
    factory.DockerSandboxService = AvatarDockerService
    cli.main()
