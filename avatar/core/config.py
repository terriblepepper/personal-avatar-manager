# 模块说明：启动配置：统一读取运行目录、网络、会话 Cookie 及记忆预算的环境参数。
import os
import ipaddress
import json
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from avatar.core.platform_settings import normalized_base_domain

SOURCE_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_ROOT = Path(__file__).resolve().parents[1]
ROOT = PACKAGE_ROOT / '_resources' if (PACKAGE_ROOT / '_resources').is_dir() else SOURCE_ROOT
# Installed packages are read-only resources; mutable state stays outside site-packages.
DEFAULT_DATA_DIR = (SOURCE_ROOT / 'data' if ROOT == SOURCE_ROOT else
                    Path(os.getenv('XDG_DATA_HOME', str(Path.home() / '.local/share'))) / 'personal-avatar-manager')


def public_url():
    return (os.getenv('AVATAR_PUBLIC_URL') or f"http://127.0.0.1:{os.getenv('AVATAR_PORT', '18080')}").rstrip('/')


def aip_public_url():
    return os.getenv('AVATAR_SYSTEM_AIP_PUBLIC_URL') or f"https://127.0.0.1:{os.getenv('AVATAR_SYSTEM_AIP_PORT', '10000')}/aip/rpc"


def require_database_url(value):
    from psycopg import ProgrammingError
    from psycopg.conninfo import conninfo_to_dict

    if not value or not value.strip():
        raise ValueError('必须配置 PostgreSQL DATABASE_URL')
    try:
        conninfo_to_dict(value)
    except ProgrammingError:
        raise ValueError('DATABASE_URL 必须是有效的 PostgreSQL DSN') from None
    return value


def read_port_reuse():
    value = os.getenv('AVATAR_AIP_PORT_REUSE_ENABLED', 'false').strip().lower()
    if value not in ('true', 'false'):
        raise ValueError('AVATAR_AIP_PORT_REUSE_ENABLED 须为 true 或 false')
    return value == 'true'


def application_version():
    """部署环境优先；源码读取项目元数据，安装包读取发行元数据。"""
    configured = os.getenv('AVATAR_VERSION', '').strip()
    if configured:
        return configured
    project = SOURCE_ROOT / 'pyproject.toml'
    if project.is_file():
        import tomllib
        return tomllib.loads(project.read_text())['project']['version']
    from importlib.metadata import version
    return version('personal-avatar-manager')


def runtime_environment(settings, provider):
    """Describe this startup from the active adapter, configuration and installed resources."""
    from importlib.metadata import PackageNotFoundError, version
    frameworks = {}
    for package in ('wit', 'acps-sdk'):
        try:
            frameworks[package] = version(package)
        except PackageNotFoundError:
            frameworks[package] = None
    manual = ROOT / 'docs' / '操作手册.md'
    personal = {'name': '个人分身 mTLS AIP', 'value': None, 'aip_port_reuse_enabled': settings.aip_port_reuse_enabled,
                'aip_domain_port': settings.aip_domain_bind_port,
                'aip_domain_public_port': settings.aip_domain_public_port,
                'entity_aip_port': settings.entity_aip_port, 'entity_aip_port_end': settings.entity_aip_port_end}
    if settings.entity_aip_enabled:
        fixed = f'{settings.entity_aip_port}-{settings.entity_aip_port_end}'
        domain = f'域名入口 {settings.aip_domain_public_port}（监听 {settings.aip_domain_bind_port}）'
        personal['value'] = domain if settings.aip_port_reuse_enabled else fixed
    return {
        'registration_adapter': type(provider).__name__,
        'registration_mode': getattr(provider, 'mode', settings.provider),
        'communication': [
            {'name': 'Web', 'value': settings.oidc_public_url},
            {'name': '系统 mTLS AIP', 'value': settings.system_aip_public_url if settings.system_aip_enabled else None},
            personal,
        ],
        'framework_versions': frameworks,
        'sandbox': {'backend': 'OpenSandbox', 'enabled': settings.sandbox_enabled,
                    'managed': settings.sandbox_managed},
        'manual_path': str(manual.resolve()) if manual.is_file() else None,
    }


# 职责：保存应用启动配置的不可变数据对象。
# 输入：包含数据目录、Cookie、注册适配器、模型网络、记忆、OIDC 及系统 AIP、管理/个人本体独立注册开关。
# 结果与约束：默认使用根目录 data、demo 注册器并关闭系统 AIP；协议身份与模型凭据独立，冻结对象防止运行期误改。
@dataclass(frozen=True)
class Settings:
    data_dir: Path = DEFAULT_DATA_DIR
    secure_cookie: bool = False
    provider: str = "demo"
    model_proxy: str | None = None
    model_dns_aliases: dict[str, str] = field(default_factory=dict)
    memory_recent_messages: int = 6
    oidc_enabled: bool = False
    oidc_issuer: str = ""
    oidc_client_id: str = "personal-avatar"
    oidc_client_secret: str = field(default="", repr=False)
    oidc_public_url: str = field(default_factory=public_url)
    system_aip_enabled: bool = False
    system_aip_aic: str = ''
    system_aip_bind_address: str = '0.0.0.0'
    system_aip_port: int = 10000
    system_aip_public_url: str = field(default_factory=aip_public_url)
    system_atr_enabled: bool = False
    registry_username: str = field(default='', repr=False)
    registry_password: str = field(default='', repr=False)
    system_atr_poll_interval: float = 3600.0
    system_atr_call_timeout: float = 60.0
    entity_aip_enabled: bool = False
    entity_aip_port: int = 10001
    entity_aip_port_end: int = 10442

    public_visitor_enabled: bool = False
    visitor_oidc_issuer: str = ''
    visitor_oidc_audiences: tuple[str, ...] = ()
    database_url: str = field(default="", repr=False)
    redis_socket: str = ""
    visitor_oidc_client_id: str = ""
    kafka_bootstrap: str = ""
    enable_api_docs: bool = field(default_factory=lambda: os.getenv("AVATAR_ENABLE_API_DOCS") == "1")
    trusted_proxies: tuple = field(default_factory=lambda: tuple(
        ipaddress.ip_network(item.strip(), strict=False)
        for item in os.getenv("AVATAR_TRUSTED_PROXIES", "").split(",") if item.strip()))
    amp_heartbeat_interval: float = 30
    amp_heartbeat_log_max_bytes: int = 10 * 1024 * 1024
    amp_heartbeat_log_backups: int = 3
    amp_kafka_brokers: tuple[str, ...] = ()


    sandbox_enabled: bool = False
    sandbox_managed: bool = False
    sandbox_url: str = 'http://127.0.0.1:8090'
    sandbox_api_key: str = field(default='', repr=False)
    sandbox_data_dir: Path | None = None
    sandbox_image: str = 'avatar-sandbox:2.0'
    sandbox_use_server_proxy: bool = False
    sandbox_network_policy: str = 'deny'
    sandbox_cpu: str = '1'
    sandbox_memory: str = '512Mi'
    sandbox_pids_limit: int = 128
    sandbox_timeout: float = 60
    sandbox_concurrency: int = 4
    sandbox_storage_mib: int = 5120
    sandbox_per_user: int = 1
    sandbox_pool_enabled: bool = True
    sandbox_pool_min_warm: int = 2
    sandbox_pool_max_warm: int = 12
    sandbox_pool_idle_ttl: float = 600
    sandbox_pool_scale_window: float = 300
    sandbox_ready_timeout: float = 45

    visitor_gateway_concurrency: int = 4
    amp_heartbeat_kafka_brokers: tuple[str, ...] = ()
    database_service_url: str = field(default="", repr=False)
    log_retention_days: int = 30
    aip_port_reuse_enabled: bool = False
    web_app_base_domain: str = ''
    aip_endpoint_base_domain: str = ''
    aip_domain_bind_port: int = 10443
    aip_domain_public_port: int = 443
    aip_proxy_protocol: bool = False
    system_aip_domain_url: str = ''

    @property
    def system_aip_shares_domain_port(self):
        return self.system_aip_port == self.aip_domain_bind_port

    def __post_init__(self):
        web_app_domain = normalized_base_domain(self.web_app_base_domain, 'AVATAR_WEB_APP_BASE_DOMAIN')
        endpoint_domain = normalized_base_domain(self.aip_endpoint_base_domain, 'AVATAR_AIP_ENDPOINT_BASE_DOMAIN')
        if self.provider == 'acps-direct' and not web_app_domain:
            raise ValueError('正式个人注册必须配置 AVATAR_WEB_APP_BASE_DOMAIN')
        if self.aip_port_reuse_enabled and not endpoint_domain:
            raise ValueError('AIP 端口复用必须配置 AVATAR_AIP_ENDPOINT_BASE_DOMAIN')
        object.__setattr__(self, 'web_app_base_domain', web_app_domain)
        object.__setattr__(self, 'aip_endpoint_base_domain', endpoint_domain)
        web = urlsplit(self.oidc_public_url)
        web_ports = (int(os.getenv('AVATAR_PORT', '18080')), web.port or (443 if web.scheme == 'https' else 80))
        if (not 1024 <= self.aip_domain_bind_port <= 65535
                or self.entity_aip_port <= self.aip_domain_bind_port <= self.entity_aip_port_end
                or self.aip_domain_bind_port in web_ports):
            raise ValueError('AVATAR_AIP_DOMAIN_PORT 须为 1024 至 65535，且不可与 Web 或个人固定端口段重叠')
        if not 1 <= self.aip_domain_public_port <= 65535:
            raise ValueError('AVATAR_AIP_DOMAIN_PUBLIC_PORT 须为 1 至 65535')
        if not 1 <= self.log_retention_days <= 3650:
            raise ValueError('AVATAR_LOG_RETENTION_DAYS 须为 1 至 3650')
        if not 1 <= self.visitor_gateway_concurrency <= 8:
            raise ValueError('访客匿名网关并发须为 1 至 8')
        if self.amp_heartbeat_interval != 0 and not 5 <= self.amp_heartbeat_interval <= 300:
            raise ValueError('AMP 心跳周期须为 0 或 5 至 300 秒')
        if self.amp_heartbeat_log_max_bytes < 1 or not 0 <= self.amp_heartbeat_log_backups <= 100:
            raise ValueError('AMP 心跳日志大小须为正数，轮转备份数须在 0 至 100 之间')
        root = self.data_dir.resolve() / 'sandbox'
        if root.is_symlink() or (self.sandbox_data_dir is not None
                                and Path(self.sandbox_data_dir).absolute() != root):
            raise ValueError('沙箱数据目录必须为当前数据目录下的 sandbox')
        object.__setattr__(self, 'sandbox_data_dir', root)

    @staticmethod
    def sandbox_options():
        env = os.environ
        managed = env.get('AVATAR_SANDBOX_MANAGED', '0') == '1'
        return dict(
            sandbox_managed=managed,
            sandbox_enabled=env.get('AVATAR_SANDBOX_ENABLED', '1' if managed or env.get('AVATAR_SANDBOX_URL') else '0') == '1',
            sandbox_url=env.get('AVATAR_SANDBOX_URL') or 'http://127.0.0.1:8090',
            sandbox_api_key=env.get('AVATAR_SANDBOX_API_KEY', ''),
            sandbox_data_dir=env.get('AVATAR_SANDBOX_DATA_DIR') or None,
            sandbox_image=env.get('AVATAR_SANDBOX_IMAGE', 'avatar-sandbox:2.0'),
            sandbox_use_server_proxy=env.get('AVATAR_SANDBOX_USE_SERVER_PROXY', '0') == '1',
            sandbox_network_policy=env.get('AVATAR_SANDBOX_NETWORK_POLICY', 'deny'),
            sandbox_cpu=env.get('AVATAR_SANDBOX_CPU', '1'),
            sandbox_memory=env.get('AVATAR_SANDBOX_MEMORY', '512Mi'),
            sandbox_pids_limit=int(env.get('AVATAR_SANDBOX_PIDS_LIMIT', '128')),
            sandbox_timeout=float(env.get('AVATAR_SANDBOX_TIMEOUT', '60')),
            sandbox_concurrency=int(env.get('AVATAR_SANDBOX_CONCURRENCY', '4')),
            sandbox_storage_mib=int(env.get('AVATAR_SANDBOX_STORAGE_MIB', '5120')),
            sandbox_per_user=int(env.get('AVATAR_SANDBOX_PER_USER', '1')),
            sandbox_pool_enabled=env.get('AVATAR_SANDBOX_POOL_ENABLED', '1') == '1',
            sandbox_pool_min_warm=int(env.get('AVATAR_SANDBOX_POOL_MIN_WARM', '2')),
            sandbox_pool_max_warm=int(env.get('AVATAR_SANDBOX_POOL_MAX_WARM', '12')),
            sandbox_pool_idle_ttl=float(env.get('AVATAR_SANDBOX_POOL_IDLE_TTL', '600')),
            sandbox_pool_scale_window=float(env.get('AVATAR_SANDBOX_POOL_SCALE_WINDOW', '300')),
            sandbox_ready_timeout=float(env.get('AVATAR_SANDBOX_READY_TIMEOUT', '45')),
        )

    # 职责：从环境变量构建启动配置。
    # 输入：cls 为配置类型；读取 AVATAR_DATA_DIR、模型、记忆、OIDC 和 AVATAR_SYSTEM_AIP_* 环境变量。
    # 结果与约束：返回 Settings；DNS 别名解析为 JSON，数值转为整数，错误配置直接抛出异常，不静默替换。
    @classmethod
    def from_env(cls):
        bootstrap = os.getenv('AVATAR_KAFKA_BOOTSTRAP', '').strip()
        amp = os.getenv('AVATAR_AMP_KAFKA_BROKERS', '').strip() or bootstrap
        if not amp and not {'AVATAR_AMP_KAFKA_BROKERS', 'AVATAR_KAFKA_BOOTSTRAP'} <= os.environ.keys():
            amp = '127.0.0.1:19092'
        interval = os.getenv('AVATAR_AMP_HEARTBEAT_INTERVAL', '').strip()
        if not interval:
            legacy = float(os.getenv('AVATAR_AMP_SAMPLE_INTERVAL', '').strip() or 0)
            interval = legacy if legacy > 0 else 30
        brokers = tuple(value.strip() for value in amp.split(',') if value.strip())
        if amp and not brokers:
            raise ValueError('AMP Kafka broker 列表不能为空')
        monitor = os.getenv('AVATAR_AMP_HEARTBEAT_KAFKA_BROKERS', '').strip()
        heartbeat_brokers = tuple(value.strip() for value in monitor.split(',') if value.strip())
        if monitor and not heartbeat_brokers:
            raise ValueError('AMP 心跳 Kafka broker 列表不能为空')
        return cls(Path(os.getenv("AVATAR_DATA_DIR", str(DEFAULT_DATA_DIR))).expanduser().resolve(),
                   os.getenv("AVATAR_SECURE_COOKIE", "0") == "1",
                   os.getenv("AVATAR_PROVIDER", "demo"),
                   os.getenv("AVATAR_MODEL_PROXY") or None,
                   json.loads(os.getenv("AVATAR_MODEL_DNS_ALIASES", "{}")),
                   int(os.getenv('AVATAR_MEMORY_RECENT_MESSAGES', '6')),
                   os.getenv('AVATAR_OIDC_ENABLED', '0') == '1',
                   os.getenv('AVATAR_OIDC_ISSUER', '').rstrip('/'),
                   os.getenv('AVATAR_OIDC_CLIENT_ID', 'personal-avatar'),
                   os.getenv('AVATAR_OIDC_CLIENT_SECRET', ''),
                   public_url(),
                   os.getenv('AVATAR_SYSTEM_AIP_ENABLED', '0') == '1',
                   os.getenv('AVATAR_SYSTEM_AIP_AIC', ''),
                   os.getenv('AVATAR_SYSTEM_AIP_HOST', '0.0.0.0'),
                   int(os.getenv('AVATAR_SYSTEM_AIP_PORT', '10000')),
                   aip_public_url(),
                   os.getenv('AVATAR_SYSTEM_ATR_ENABLED', '0') == '1',
                   os.getenv('WIT_REGISTRY_USERNAME', ''),
                   os.getenv('WIT_REGISTRY_PASSWORD', ''),
                   max(3600.0, float(os.getenv('AVATAR_SYSTEM_ATR_POLL_INTERVAL', '3600'))),
                   float(os.getenv('AVATAR_SYSTEM_ATR_CALL_TIMEOUT', '60')),
                   os.getenv('AVATAR_ENTITY_AIP_ENABLED', '0') == '1',
                   int(os.getenv('AVATAR_ENTITY_AIP_PORT', '10001')),
                   int(os.getenv('AVATAR_ENTITY_AIP_PORT_END', '10442')),
                   os.getenv('AVATAR_PUBLIC_VISITOR_ENABLED', os.getenv('AVATAR_TOWN_PUBLIC_ENABLED', '0')) == '1',
                   os.getenv('AVATAR_VISITOR_OIDC_ISSUER', os.getenv('AVATAR_TOWN_OIDC_ISSUER', '')).rstrip('/'),
                   tuple(v.strip() for v in os.getenv('AVATAR_VISITOR_OIDC_AUDIENCES', os.getenv('AVATAR_TOWN_OIDC_AUDIENCES', '')).split(',') if v.strip()),
                   require_database_url(os.getenv('DATABASE_URL')),
                   os.getenv('AVATAR_REDIS_SOCKET', 'redis/redis.sock').strip(),
                   os.getenv('AVATAR_VISITOR_OIDC_CLIENT_ID', os.getenv('AVATAR_TOWN_OIDC_CLIENT_ID', '')).strip(),
                   bootstrap,
                   **cls.sandbox_options(),
                   amp_heartbeat_interval=float(interval),
                   amp_heartbeat_log_max_bytes=int(os.getenv('AVATAR_AMP_HEARTBEAT_LOG_MAX_BYTES', '10485760')),
                   amp_heartbeat_log_backups=int(os.getenv('AVATAR_AMP_HEARTBEAT_LOG_BACKUPS', '3')),
                   log_retention_days=int(os.getenv('AVATAR_LOG_RETENTION_DAYS', '30')),
                   aip_port_reuse_enabled=read_port_reuse(),
                   web_app_base_domain=os.getenv('AVATAR_WEB_APP_BASE_DOMAIN', ''),
                   aip_endpoint_base_domain=os.getenv('AVATAR_AIP_ENDPOINT_BASE_DOMAIN', ''),
                   aip_domain_bind_port=int(os.getenv('AVATAR_AIP_DOMAIN_PORT', '10443')),
                   aip_domain_public_port=int(os.getenv('AVATAR_AIP_DOMAIN_PUBLIC_PORT', '443')),
                   aip_proxy_protocol=os.getenv('AVATAR_AIP_PROXY_PROTOCOL', '0') == '1',
                   system_aip_domain_url=os.getenv('AVATAR_SYSTEM_AIP_DOMAIN_URL', '').strip(),
                   amp_kafka_brokers=brokers,
                   amp_heartbeat_kafka_brokers=heartbeat_brokers,
                   database_service_url=os.getenv("AVATAR_PG_SERVICE_URL", ""),
                   visitor_gateway_concurrency=int(os.getenv('AVATAR_VISITOR_GATEWAY_CONCURRENCY', os.getenv('AVATAR_TOWN_GATEWAY_CONCURRENCY')) or 4))
