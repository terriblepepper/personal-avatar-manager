"""Attach a private disk-backed workspace without granting the workload mount privileges."""
from pathlib import Path
from fastapi import HTTPException
from opensandbox_server import cli
from opensandbox_server.services import factory
from opensandbox_server.services.docker import DockerSandboxService
from opensandbox_server.services.docker.runtime import OPENSANDBOX_DIR
from disk import RunDisks


class AvatarDockerService(DockerSandboxService):
    def __init__(self, config=None):
        self.disks = RunDisks(Path.cwd())
        super().__init__(config)

    def _restore_existing_sandboxes(self):
        self.disks.recover(self.docker_client)
        super()._restore_existing_sandboxes()

    async def create_sandbox(self, request):
        if request.volumes:
            raise HTTPException(400, '托管沙箱由控制端独占分配磁盘')
        return await super().create_sandbox(request)

    def _base_host_config_kwargs(self, mem_limit, nano_cpus, network_mode, gpu_count=None, disk_quota=None):
        config = super()._base_host_config_kwargs(mem_limit, nano_cpus, network_mode, gpu_count)
        config.update(read_only=True, ipc_mode='none', avatar_disk_bytes=disk_quota)
        return config

    def _create_and_start_container(self, sandbox_id, image_uri, bootstrap_command, labels, environment,
                                    host_config_kwargs, exposed_ports, platform, unconfine_system_paths=False):
        size = host_config_kwargs.pop('avatar_disk_bytes')
        account = labels.get('avatar-account', '') + labels.get('avatar-account-suffix', '')
        parent = self.disks.create(sandbox_id, account, size)
        # Only the FUSE submount is writable. Neither its image nor the host staging tree is exposed.
        host_config_kwargs['mounts'] = [{'Type': 'bind', 'Source': str(parent), 'Target': '/mnt/avatar-disk',
                                         'ReadOnly': True, 'BindOptions': {'ReadOnlyNonRecursive': True}}]
        return super()._create_and_start_container(sandbox_id, image_uri, bootstrap_command, labels, environment,
                                                   host_config_kwargs, exposed_ports, platform, unconfine_system_paths)

    def _cleanup_managed_volumes(self, sandbox_id, volume_names):
        super()._cleanup_managed_volumes(sandbox_id, volume_names)
        self.disks.release(sandbox_id)

    def _ensure_directory(self, container, path, sandbox_id=None):
        # The egress runtime volume supplies this mountpoint before upstream injects execd.
        if path != OPENSANDBOX_DIR:
            super()._ensure_directory(container, path, sandbox_id)


if __name__ == '__main__':
    factory.DockerSandboxService = AvatarDockerService
    cli.main()
