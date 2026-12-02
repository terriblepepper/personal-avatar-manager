"""Managed Docker controller for private disks and a pinned, read-only runtime."""
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import errno
from io import BytesIO
from hashlib import file_digest, sha256
import logging
import os
from pathlib import Path
import re
import tarfile
from threading import local

from docker.errors import NotFound
from uuid import UUID

from fastapi import HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
import uvicorn
from opensandbox_server import cli
from opensandbox_server.services import factory
from opensandbox_server.services.docker import DockerSandboxService
from opensandbox_server.services.docker.docker_service import EGRESS_SIDECAR_LABEL, SANDBOX_ID_LABEL
from opensandbox_server.services.docker.metadata import DockerMetadataStore
from opensandbox_server.services.docker.runtime import OPENSANDBOX_DIR
from disk import RunDisks

logger = logging.getLogger(__name__)

CONTROLLER_LABEL = 'avatar.controller'
LEASE_FIELDS = {'avatar-account', 'avatar-account-suffix', 'avatar-run'}


class ScopedDockerAPI:
    """Scope upstream's daemon-wide list/recovery and tag both halves at creation."""

    def __init__(self, api, root, legacy_ids):
        self.api = api
        self.owner = sha256(os.fsencode(root)).hexdigest()
        self.legacy_ids = legacy_ids

    def __getattr__(self, name):
        return getattr(self.api, name)

    def owns(self, labels):
        if CONTROLLER_LABEL in labels:
            return labels[CONTROLLER_LABEL] == self.owner
        # Before controller labels existed, only a registered local disk proves ownership.
        return (labels.get(SANDBOX_ID_LABEL) or labels.get(EGRESS_SIDECAR_LABEL)) in self.legacy_ids

    def containers(self, *args, **kwargs):
        return [item for item in self.api.containers(*args, **kwargs) if self.owns(item.get('Labels') or {})]

    def create_volume(self, name=None, **kwargs):
        if name and name.startswith('opensandbox-runtime-'):
            kwargs['labels'] = {**(kwargs.get('labels') or {}), CONTROLLER_LABEL: self.owner}
        return self.api.create_volume(name, **kwargs)

    def inspect_volume(self, name):
        info = self.api.inspect_volume(name)
        if name.startswith('opensandbox-runtime-'):
            owner = (info.get('Labels') or {}).get(CONTROLLER_LABEL)
            if owner != self.owner and (owner or name.removeprefix('opensandbox-runtime-') not in self.legacy_ids):
                raise NotFound('Runtime volume belongs to a different controller')
        return info

    def create_container(self, *args, **kwargs):
        labels = kwargs.get('labels') or {}
        if SANDBOX_ID_LABEL in labels or EGRESS_SIDECAR_LABEL in labels:
            kwargs['labels'] = {**labels, CONTROLLER_LABEL: self.owner}
        return self.api.create_container(*args, **kwargs)


class PendingSidecar:
    """Docker can create an idle workload referring to a unique future container name."""

    def __init__(self, identifier, ready):
        self.id = 'sandbox-egress-' + identifier
        self.ready = ready

    def remove(self, *, force):
        try:
            container = self.ready.result()
        except Exception:
            # Upstream removes a partially created sidecar on its own failure path.
            return
        container.remove(force=force)


class AvatarDockerService(DockerSandboxService):
    def __init__(self, config=None):
        self.root = Path.cwd()
        self.disks = RunDisks(self.root)
        self.image_name = os.environ.get('AVATAR_SANDBOX_IMAGE', 'avatar-sandbox:2.0')
        super().__init__(config)
        image = self.docker_client.images.get(self.image_name)
        self.image_id = image.id
        self._verify_runner(image)
        self.baked = image.labels.get('avatar.execd.baked') == self.execd_image
        self.provision = local()
        version = self.docker_client.version()['Version'].split('.', 1)[0]
        self.sidecars = (ThreadPoolExecutor(max_workers=8, thread_name_prefix='sandbox-egress')
                         if self.baked and version.isdigit() and int(version) >= 29 else None)

    def _verify_runner(self, image):
        # Read bytes from a stopped container. No guest executable participates in attestation.
        probe = self.docker_client.containers.create(image.id, entrypoint=['/bin/true'], network_mode='none',
                                                      read_only=True, cap_drop=['ALL'])
        try:
            for name in ('runner.py', 'runner_limits.py', 'runner_metadata.py'):
                expected = Path(__file__).with_name(name).read_bytes()
                chunks, info = probe.get_archive('/opt/avatar/' + name)
                with BytesIO() as archive:
                    try:
                        if info['size'] != len(expected):
                            raise RuntimeError(f'沙箱镜像协议不匹配，请重建镜像（{name}）')
                        for chunk in chunks:
                            if archive.tell() + len(chunk) > len(expected) + 32768:
                                raise RuntimeError('镜像执行器的归档无效')
                            archive.write(chunk)
                    finally:
                        chunks.close()
                    archive.seek(0)
                    with tarfile.open(fileobj=archive) as tar:
                        member, = tar.getmembers()
                        if not member.isfile() or member.name != name or member.size != len(expected):
                            raise RuntimeError('沙箱镜像中的执行器不是预期的普通文件')
                        with tar.extractfile(member) as source:
                            if file_digest(source, 'sha256').digest() != sha256(expected).digest():
                                raise RuntimeError(f'沙箱镜像协议不匹配，请重建镜像（{name}）')
        except NotFound as exc:
            raise RuntimeError('沙箱镜像缺少当前版本的执行器，请重建镜像') from exc
        finally:
            probe.remove(v=True)

    def _restore_existing_sandboxes(self):
        self._metadata_store = DockerMetadataStore(self.root / 'metadata')
        self.disks.recover(self.docker_client)
        client = self.docker_client
        client.api = ScopedDockerAPI(client.api, self.root, frozenset(self.disks.runs))
        super()._restore_existing_sandboxes()

    def _get_container_by_sandbox_id(self, sandbox_id):
        container = super()._get_container_by_sandbox_id(sandbox_id)
        if not self.docker_client.api.owns(container.labels):
            raise HTTPException(404, '未找到属于本控制端的沙箱')
        return container

    def claim_lease(self, sandbox_id: UUID, patch: dict[str, str]):
        if (set(patch) != LEASE_FIELDS
                or not re.fullmatch('[0-9a-f]{48}', patch.get('avatar-account') or '')
                or not re.fullmatch('[0-9a-f]{16}', patch.get('avatar-account-suffix') or '')
                or not re.fullmatch('[0-9a-f]{48}', patch.get('avatar-run') or '')):
            raise HTTPException(400, '沙箱租约的账户或运行标识无效')
        account = patch['avatar-account'] + patch['avatar-account-suffix']
        identifier = str(sandbox_id)
        with self._sandbox_lifecycle_lock(identifier):
            try:
                self.disks.claim(identifier, account, patch['avatar-run'])
            except KeyError as exc:
                raise HTTPException(404, '本控制端未找到可认领的沙箱') from exc
            except ValueError as exc:
                raise HTTPException(409, '沙箱已认领或无法认领') from exc
            self._metadata_store.patch(identifier, {}, patch)
        return Response(status_code=204)

    async def write_code(self, sandbox_id: UUID, nonce: str, kind: str, request: Request):
        account = request.headers.get('X-Avatar-Account', '')
        run = request.headers.get('X-Avatar-Run', '')
        if (not re.fullmatch('[0-9a-f]{32}', nonce) or kind not in ('python', 'bash')
                or not re.fullmatch('[0-9a-f]{64}', account) or account == '0' * 64
                or not re.fullmatch('[0-9a-f]{48}', run)):
            raise HTTPException(400, '代码上传的运行标识无效')
        if request.headers.get('content-type') != 'application/octet-stream':
            raise HTTPException(415, '代码上传需要原始字节')
        length = request.headers.get('content-length', '')
        if not length.isascii() or not length.isdigit():
            raise HTTPException(411, '需要有效的内容长度')
        if len(length) > 8:
            raise HTTPException(413, '代码超过上传大小限制')
        size = int(length)
        if not 1 <= size <= 96 * 1024:
            raise HTTPException(413, '代码超过上传大小限制')
        body = bytearray()
        async for block in request.stream():
            if len(body) + len(block) > size:
                raise HTTPException(413, '代码超过声明的内容长度')
            body.extend(block)
        if len(body) != size:
            raise HTTPException(400, '上传数据长度不符')
        try:
            await run_in_threadpool(self.disks.write_code, str(sandbox_id), account, run, nonce, kind, bytes(body))
        except KeyError as exc:
            raise HTTPException(404, '本控制端未找到已绑定的沙箱') from exc
        except (ValueError, FileExistsError) as exc:
            raise HTTPException(409, '沙箱租约或代码文件冲突') from exc
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise HTTPException(507, '沙箱磁盘空间不足') from exc
            raise
        return Response(status_code=204)

    def patch_sandbox_metadata(self, sandbox_id, patch):
        if not LEASE_FIELDS.intersection(patch):
            return super().patch_sandbox_metadata(sandbox_id, patch)
        self.claim_lease(sandbox_id, patch)
        return self._container_to_sandbox(self._get_container_by_sandbox_id(sandbox_id), sandbox_id)

    async def create_sandbox(self, request):
        if not request.image or request.image.uri != self.image_name:
            raise HTTPException(400, '仅允许管理员配置的沙箱镜像')
        if request.volumes or request.extensions or request.credential_proxy or request.snapshot_id or request.template_id:
            raise HTTPException(400, '托管沙箱仅支持控制端配置的独占磁盘和隔离模式')
        if not request.network_policy or request.network_policy.default_action != 'deny' or request.network_policy.egress:
            raise HTTPException(400, '托管沙箱需要完全断网策略')
        return await super().create_sandbox(request)

    def _start_egress_sidecar(self, *, sandbox_id, **kwargs):
        if self.sidecars is None:
            return super()._start_egress_sidecar(sandbox_id=sandbox_id, **kwargs)
        future = self.sidecars.submit(super()._start_egress_sidecar, sandbox_id=sandbox_id, **kwargs)
        # OpenSandbox 1.3.0 runs each provisioning request on its own worker thread.
        self.provision.sidecar = PendingSidecar(sandbox_id, future)
        return self.provision.sidecar

    def _base_host_config_kwargs(self, mem_limit, nano_cpus, network_mode, gpu_count=None, disk_quota=None):
        config = super()._base_host_config_kwargs(mem_limit, nano_cpus, network_mode, gpu_count)
        config.update(read_only=True, ipc_mode='none', avatar_disk_bytes=disk_quota)
        return config

    def _create_and_start_container(self, sandbox_id, image_uri, bootstrap_command, labels, environment,
                                    host_config_kwargs, exposed_ports, platform, unconfine_system_paths=False):
        config = dict(host_config_kwargs)
        size = config.pop('avatar_disk_bytes', None)
        if size is None:
            raise HTTPException(400, '缺少容器磁盘配额')
        mounts = []
        wheels = self.root / 'wheelhouse'
        if wheels.exists() or wheels.is_symlink():
            if (wheels.is_symlink() or not wheels.is_dir() or wheels.stat().st_uid != os.getuid()
                    or wheels.stat().st_mode & 0o022):
                raise HTTPException(503, '离线软件包目录的路径、权限或归属无效')
            mounts.append({'Type': 'bind', 'Source': str(wheels), 'Target': '/opt/wheelhouse', 'ReadOnly': True,
                           'BindOptions': {'NonRecursive': True}})
        if self.baked:
            # With deny-only egress the guest needs none of the sidecar's mutable CA/runtime files.
            upstream = f'opensandbox-runtime-{sandbox_id}:{OPENSANDBOX_DIR}:rw'
            config['binds'] = [value for value in config.get('binds', ()) if value != upstream]
            if self.execd_image == 'opensandbox/execd:release-1.3.0':
                # This execd version otherwise delays each completed command's output stream.
                environment = [entry for entry in environment if entry.partition('=')[0] != 'EXECD_API_GRACE_SHUTDOWN']
                environment.append('EXECD_API_GRACE_SHUTDOWN=5ms')
        account = labels.get('avatar-account', '') + labels.get('avatar-account-suffix', '')
        try:
            parent, hit = self.disks.allocate(sandbox_id, account, size)
            logger.info('sandbox=%s | workspace disk pool hit=%s', sandbox_id, hit)
        except ValueError as exc:
            raise HTTPException(400, '沙箱磁盘归属或配额无效') from exc
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise HTTPException(507, '宿主磁盘空间不足，暂时不能创建沙箱') from exc
            raise
        mounts.append({'Type': 'bind', 'Source': str(parent), 'Target': '/mnt/avatar-disk', 'ReadOnly': True,
                       'BindOptions': {'ReadOnlyNonRecursive': True}})
        config['mounts'] = mounts
        try:
            if account != '0' * 64:
                run = labels.get('avatar-run', '')
                if not re.fullmatch('[0-9a-f]{48}', run):
                    run = sha256(run.encode()).hexdigest()[:48]
                self.disks.claim(sandbox_id, account, run)
            self._metadata_store.patch(sandbox_id, labels, {})
            return super()._create_and_start_container(sandbox_id, self.image_id, bootstrap_command, labels,
                    environment, config, exposed_ports, platform, unconfine_system_paths)
        except BaseException:
            # A failed Docker removal can leave a live guest. Keep its disk for startup recovery.
            try:
                self.docker_client.containers.get('sandbox-' + sandbox_id)
            except NotFound:
                self.disks.release(sandbox_id)
            raise

    def _prepare_sandbox_runtime(self, container, sandbox_id, platform=None):
        if not self.baked:
            super()._prepare_sandbox_runtime(container, sandbox_id, platform)
        pending = getattr(self.provision, 'sidecar', None)
        if pending:
            # Upstream calls this hook immediately before starting the guest. Its authenticated
            # egress readiness handshake must succeed even when Docker created both concurrently.
            sidecar = pending.ready.result()
            if (sidecar.name != pending.id or sidecar.labels.get(EGRESS_SIDECAR_LABEL) != sandbox_id
                    or not self.docker_client.api.owns(sidecar.labels)):
                raise RuntimeError('沙箱网络未绑定至本次执行的隔离容器')

    def _cleanup_managed_volumes(self, sandbox_id, volume_names):
        super()._cleanup_managed_volumes(sandbox_id, volume_names)
        if sandbox_id in self.disks.runs:
            try:
                self.docker_client.containers.get('sandbox-' + sandbox_id)
            except NotFound:
                self.disks.release(sandbox_id)

    def _ensure_directory(self, container, path, sandbox_id=None):
        # The legacy egress runtime volume provides this mountpoint before upstream injects execd.
        if path != OPENSANDBOX_DIR:
            super()._ensure_directory(container, path, sandbox_id)


def serve():
    parser = argparse.ArgumentParser(description='启动平台托管的 OpenSandbox Docker 控制端')
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    os.environ[cli.CONFIG_ENV_VAR] = args.config
    config = cli.load_config()
    logs = cli.configure_logging(config.log)
    factory.DockerSandboxService = AvatarDockerService
    # The upstream app constructs the configured service on import.
    from opensandbox_server.main import app
    from opensandbox_server.api.lifecycle import sandbox_service
    app.add_api_route('/v1/sandboxes/{sandbox_id}/avatar-lease', sandbox_service.claim_lease,
                      methods=['PUT'], response_class=Response, status_code=204)
    app.add_api_route('/v1/sandboxes/{sandbox_id}/avatar-code/{nonce}/{kind}', sandbox_service.write_code,
                      methods=['PUT'], response_class=Response, status_code=204)
    upstream_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        try:
            async with upstream_lifespan(application) as state:
                sandbox_service.disks.start(int(os.environ.get('AVATAR_SANDBOX_STORAGE_MIB', 5120)) * 1024**2)
                yield state
        finally:
            if sandbox_service.sidecars:
                await asyncio.to_thread(sandbox_service.sidecars.shutdown, wait=True)
            await asyncio.to_thread(sandbox_service.disks.close)

    app.router.lifespan_context = lifespan
    server = config.server
    uvicorn.run(app, host=server.host, port=server.port, log_config=logs, loop=server.loop,
                http=server.http, date_header=False, backlog=server.backlog,
                limit_concurrency=server.limit_concurrency, timeout_keep_alive=server.timeout_keep_alive,
                timeout_graceful_shutdown=server.timeout_graceful_shutdown)


if __name__ == '__main__':
    serve()
