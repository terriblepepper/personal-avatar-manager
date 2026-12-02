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
from tempfile import NamedTemporaryFile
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


# Files from the audited amd64 opensandbox/execd@sha256:98b148fd299dd1b806692a9fcedc489e6ce1eaf69bf6e55d41b79cf4f6a52167.
IPC_EXECD = {
    'execd': (37166949, 'cf186134bce746736efc5e5edbc4b5a2ce2861ba471ea4eed7963abc18a6bbc7'),
    'bootstrap.sh': (36487, '2bfc53a3aa2498d6c8e55b487eb5be72dd032821acdf3cf5e565af1c0b1745c7'),
    'bwrap': (734864, '2eac825be98626a3a7e8daf17afdedcb65560951cb26ffaecea261f5686acb28'),
    'opensandbox-session-gate': (22144, '97a994a475d688f7cc1da69fe019b7ad66a0093b56cbf9cc81abd481ecac0d9b'),
    'opensandbox-launcher': (55176, '2be98de3191baec1e9fbda225c1a525d2a0f720279462a1753257c916a1e9e4e'),
}
IPC_COMMAND = ['/bin/sh', '-ec', 'umask 077; mkdir -p /tmp/sandbox-home /tmp/matplotlib; '
               'ln -s /opt/avatar/mpl-cache/fontlist-v*.json /tmp/matplotlib/; exec sleep infinity']
IPC_ENV = {'MPLBACKEND=Agg', 'HOME=/tmp/sandbox-home', 'PYTHONDONTWRITEBYTECODE=1', 'TMPDIR=/tmp',
           'OPENBLAS_NUM_THREADS=1', 'EXECD_INIT=1', 'EXECD_API_GRACE_SHUTDOWN=5ms'}
IPC_IMAGE_ENV = {'MPLBACKEND', 'HOME', 'PYTHONDONTWRITEBYTECODE', 'TMPDIR', 'PATH', 'LANG', 'GPG_KEY',
                 'PYTHON_VERSION', 'PYTHON_SHA256', 'MPLCONFIGDIR', 'PIP_NO_INDEX', 'PIP_FIND_LINKS',
                 'PIP_DISABLE_PIP_VERSION_CHECK', 'PIP_CACHE_DIR', 'PYTHONUSERBASE'}


def create_ipc_marker(root):
    target = root / 'managed-unix-ipc-v1'
    with NamedTemporaryFile(dir=root, prefix='.managed-ipc-', delete=False) as tmp:
        try:
            tmp.write(b'avatar-managed-unix-ipc-v1\n')
            tmp.flush()
            os.fchmod(tmp.fileno(), 0o444)
            os.replace(tmp.name, target)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return target


def private_ipc_config(identifier, command, environment, config):
    # An additional directory, runtime or environment hook changes the daemon's trust boundary.
    allowed = {'network_mode', 'security_opt', 'cap_drop', 'pids_limit', 'mem_limit', 'nano_cpus',
               'read_only', 'ipc_mode', 'binds', 'runtime'}
    expected = IPC_ENV | {'OPENSANDBOX_ID=' + identifier}
    return (command == IPC_COMMAND and len(environment) == len(expected) and set(environment) == expected
            and config.keys() <= allowed and not config.get('binds')
            and config.get('read_only') is True and config.get('ipc_mode') == 'none'
            and config.get('network_mode') == 'container:sandbox-egress-' + identifier
            and config.get('security_opt') == ['no-new-privileges=true'] and 'ALL' in config.get('cap_drop', ())
            and config.get('runtime') in (None, 'runc'))


def private_ipc_attached(attrs, image, identifier, disk, marker):
    host = attrs['HostConfig']
    expected = {'/mnt/avatar-disk': str(disk), '/run/avatar-managed-ipc-v1': str(marker)}
    mounts = attrs['Mounts']
    return (attrs['Image'] == image and host.get('Runtime') == 'runc' and host.get('ReadonlyRootfs') is True
            and host.get('IpcMode') == 'none' and not host.get('PidMode')
            and host.get('NetworkMode') == 'container:sandbox-egress-' + identifier
            and host.get('SecurityOpt') == ['no-new-privileges=true'] and 'ALL' in host.get('CapDrop', ())
            and host.get('MaskedPaths') and host.get('ReadonlyPaths')
            and not any(host.get(k) for k in ('Privileged', 'CapAdd', 'Devices', 'DeviceRequests', 'VolumesFrom', 'Binds'))
            and len(mounts) == len(expected)
            and {m.get('Destination'): m.get('Source') for m in mounts} == expected
            and all(m.get('Type') == 'bind' and m.get('Propagation') == 'rprivate' and m.get('RW') is False for m in mounts))


def image_file_matches(container, path, size, digest):
    try:
        chunks, info = container.get_archive(path)
    except NotFound:
        return False
    with BytesIO() as archive:
        try:
            if info['size'] != size:
                return False
            for chunk in chunks:
                if archive.tell() + len(chunk) > size + 32768:
                    return False
                archive.write(chunk)
        finally:
            chunks.close()
        archive.seek(0)
        with tarfile.open(fileobj=archive) as tar:
            members = tar.getmembers()
            if len(members) != 1:
                return False
            member = members[0]
            if not member.isfile() or member.name != Path(path).name or member.size != size:
                return False
            with tar.extractfile(member) as source:
                return file_digest(source, 'sha256').hexdigest() == digest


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
        self.baked = image.labels.get('avatar.execd.baked') == self.execd_image
        self.ipc_marker = self._verify_runner(image)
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
                if not image_file_matches(probe, '/opt/avatar/' + name, len(expected), sha256(expected).hexdigest()):
                    raise RuntimeError(f'沙箱镜像协议不匹配，请重建镜像（{name}）')
            config = image.attrs['Config']
            if (self.baked and self.execd_image == 'opensandbox/execd:release-1.3.0'
                    and not config.get('Volumes') and not config.get('Healthcheck')
                    and re.fullmatch(r'[1-9][0-9]*:[1-9][0-9]*', config.get('User', ''))
                    and {v.partition('=')[0] for v in config.get('Env', ())} <= IPC_IMAGE_ENV
                    and all(image_file_matches(probe, '/opt/opensandbox/' + name, size, digest)
                            for name, (size, digest) in IPC_EXECD.items())):
                return create_ipc_marker(self.root)
            return None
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
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    raise HTTPException(507, '宿主磁盘空间不足，暂时不能认领沙箱') from exc
                raise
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
        self.provision.ipc_disk = None
        if (self.ipc_marker is not None and getattr(self.provision, 'sidecar', None)
                and len(mounts) == 1 and not unconfine_system_paths
                and private_ipc_config(sandbox_id, bootstrap_command, environment, config)):
            self.provision.ipc_disk = parent
            config['runtime'] = 'runc'
            mounts.append({'Type': 'bind', 'Source': str(self.ipc_marker), 'Target': '/run/avatar-managed-ipc-v1',
                           'ReadOnly': True, 'BindOptions': {'NonRecursive': True}})
            # The trusted daemon must never load hooks or executables from the guest's writable home.
            environment = [entry for entry in environment if not entry.startswith(('HOME=', 'PATH='))]
            environment.extend(['HOME=/opt/opensandbox', 'PATH=/usr/local/bin:/usr/bin:/bin'])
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
        finally:
            self.provision.ipc_disk = None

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
            if disk := getattr(self.provision, 'ipc_disk', None):
                if (not private_ipc_attached(container.attrs, self.image_id, sandbox_id, disk, self.ipc_marker)
                        or any(m.get('Type') != 'volume' or m.get('Name') != 'opensandbox-runtime-' + sandbox_id
                               or m.get('Destination') != OPENSANDBOX_DIR for m in sidecar.attrs['Mounts'])):
                    raise RuntimeError('本地进程通信所需的独占挂载或命名空间未通过 Docker 核验')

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
