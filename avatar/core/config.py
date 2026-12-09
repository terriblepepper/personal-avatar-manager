# 模块说明：启动配置：统一读取运行目录、网络、会话 Cookie 及记忆预算的环境参数。
import os
import ipaddress
import json
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from avatar.core.platform_settings import normalized_base_domain
from avatar.core.yaml_config import (
    ROOT, SOURCE_ROOT, ModelBaseUrlsConfig, config_environment, config_value, yaml_environment,
)

# Installed packages are read-only resources; mutable state stays outside site-packages.
DEFAULT_DATA_DIR = (SOURCE_ROOT / 'data' if ROOT == SOURCE_ROOT else
                    Path(os.getenv('XDG_DATA_HOME', str(Path.home() / '.local/share'))) / 'personal-avatar-manager')


def public_url():
    return (config_value('AVATAR_PUBLIC_URL') or f"http://127.0.0.1:{os.getenv('AVATAR_PORT', '18080')}").rstrip('/')


def aip_public_url():
    env = config_environment()
    return env.get('AVATAR_SYSTEM_AIP_PUBLIC_URL') or f"https://127.0.0.1:{env.get('AVATAR_SYSTEM_AIP_PORT', '10000')}/aip/rpc"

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
    value = config_value('AVATAR_AIP_PORT_REUSE_ENABLED', 'false').strip().lower()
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
    enable_api_docs: bool = field(default_factory=lambda: config_value('AVATAR_ENABLE_API_DOCS') in ('1', 'true'))
    trusted_proxies: tuple = field(default_factory=lambda: tuple(
        ipaddress.ip_network(item.strip(), strict=False)
        for item in config_value('AVATAR_TRUSTED_PROXIES').split(',') if item.strip()))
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
    pg_pool_min: int = 1
    pg_pool_max: int = 10
    pg_pool_timeout: float = 30.0
    iconify_host: str = field(default_factory=lambda: config_value('AVATAR_ICONIFY_HOST', 'api.iconify.design'))
    siliconflow_catalog_url: str = field(default_factory=lambda: config_value(
        'AVATAR_SILICONFLOW_CATALOG_URL', 'https://www.siliconflow.cn/models'))
    model_base_urls: dict[str, str] = field(default_factory=lambda: provider_base_urls(config_environment()))
    model_http_allowlist: tuple[str, ...] = field(default_factory=lambda: csv_values(config_value('AVATAR_MODEL_HTTP_ALLOWLIST')))
    model_https_allowlist: tuple[str, ...] = field(default_factory=lambda: csv_values(config_value('AVATAR_MODEL_HTTPS_ALLOWLIST')))
    sandbox_https_resources: dict[str, str] = field(default_factory=lambda: json.loads(config_value('AVATAR_SANDBOX_HTTPS_RESOURCES', '{}')))
    sandbox_offline: bool = False
    wit_registry_url: str = ''
    wit_ca_url: str = ''
    wit_registry_mtls_url: str = ''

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
    def sandbox_options(env=None):
        env = config_environment() if env is None else env
        managed = flag(env.get('AVATAR_SANDBOX_MANAGED', '0'))
        return dict(
            sandbox_managed=managed,
            sandbox_enabled=flag(env.get('AVATAR_SANDBOX_ENABLED', '1' if managed or env.get('AVATAR_SANDBOX_URL') else '0')),
            sandbox_url=env.get('AVATAR_SANDBOX_URL') or 'http://127.0.0.1:8090',
            sandbox_api_key=env.get('AVATAR_SANDBOX_API_KEY', ''),
            sandbox_data_dir=env.get('AVATAR_SANDBOX_DATA_DIR') or None,
            sandbox_image=env.get('AVATAR_SANDBOX_IMAGE', 'avatar-sandbox:2.0'),
            sandbox_use_server_proxy=flag(env.get('AVATAR_SANDBOX_USE_SERVER_PROXY', '0')),
            sandbox_network_policy=env.get('AVATAR_SANDBOX_NETWORK_POLICY', 'deny'),
            sandbox_cpu=env.get('AVATAR_SANDBOX_CPU', '1'),
            sandbox_memory=env.get('AVATAR_SANDBOX_MEMORY', '512Mi'),
            sandbox_pids_limit=int(env.get('AVATAR_SANDBOX_PIDS_LIMIT', '128')),
            sandbox_timeout=float(env.get('AVATAR_SANDBOX_TIMEOUT', '60')),
            sandbox_concurrency=int(env.get('AVATAR_SANDBOX_CONCURRENCY', '4')),
            sandbox_storage_mib=int(env.get('AVATAR_SANDBOX_STORAGE_MIB', '5120')),
            sandbox_per_user=int(env.get('AVATAR_SANDBOX_PER_USER', '1')),
            sandbox_pool_enabled=flag(env.get('AVATAR_SANDBOX_POOL_ENABLED', '1')),
            sandbox_pool_min_warm=int(env.get('AVATAR_SANDBOX_POOL_MIN_WARM', '2')),
            sandbox_pool_max_warm=int(env.get('AVATAR_SANDBOX_POOL_MAX_WARM', '12')),
            sandbox_pool_idle_ttl=float(env.get('AVATAR_SANDBOX_POOL_IDLE_TTL', '600')),
            sandbox_pool_scale_window=float(env.get('AVATAR_SANDBOX_POOL_SCALE_WINDOW', '300')),
            sandbox_ready_timeout=float(env.get('AVATAR_SANDBOX_READY_TIMEOUT', '45')),
            sandbox_https_resources=json.loads(env.get('AVATAR_SANDBOX_HTTPS_RESOURCES', '{}')),
            sandbox_offline=flag(env.get('AVATAR_SANDBOX_OFFLINE', '0')),
        )

    @classmethod
    def from_env(cls):
        env = config_environment()
        get = env.get
        bootstrap = get('AVATAR_KAFKA_BOOTSTRAP', '127.0.0.1:19092').strip()
        amp_name = 'AVATAR_AMP_KAFKA_BROKERS'
        if amp_name in os.environ:
            amp = os.environ[amp_name].strip() or bootstrap
        else:
            amp = get(amp_name, bootstrap).strip()
        interval_name = 'AVATAR_AMP_HEARTBEAT_INTERVAL'
        interval = get(interval_name, '').strip()
        if not interval or (interval_name not in os.environ and 'AVATAR_AMP_SAMPLE_INTERVAL' in os.environ):
            legacy = float(os.getenv('AVATAR_AMP_SAMPLE_INTERVAL', '').strip() or 0)
            interval = legacy if legacy > 0 else (interval or 30)
        return cls(
            data_dir=Path(get('AVATAR_DATA_DIR', str(DEFAULT_DATA_DIR))).expanduser().resolve(),
            secure_cookie=flag(get('AVATAR_SECURE_COOKIE', '0')),
            provider=get('AVATAR_PROVIDER', 'demo'),
            model_proxy=get('AVATAR_MODEL_PROXY') or None,
            model_dns_aliases=json.loads(get('AVATAR_MODEL_DNS_ALIASES', '{}')),
            memory_recent_messages=int(get('AVATAR_MEMORY_RECENT_MESSAGES', '6')),
            oidc_enabled=flag(get('AVATAR_OIDC_ENABLED', '0')),
            oidc_issuer=get('AVATAR_OIDC_ISSUER', '').rstrip('/'),
            oidc_client_id=get('AVATAR_OIDC_CLIENT_ID', 'personal-avatar'),
            oidc_client_secret=get('AVATAR_OIDC_CLIENT_SECRET', ''),
            oidc_public_url=public_url(),
            system_aip_enabled=flag(get('AVATAR_SYSTEM_AIP_ENABLED', '0')),
            system_aip_aic=get('AVATAR_SYSTEM_AIP_AIC', ''),
            system_aip_bind_address=get('AVATAR_SYSTEM_AIP_HOST', '0.0.0.0'),
            system_aip_port=int(get('AVATAR_SYSTEM_AIP_PORT', '10000')),
            system_aip_public_url=aip_public_url(),
            system_atr_enabled=flag(get('AVATAR_SYSTEM_ATR_ENABLED', '0')),
            registry_username=get('WIT_REGISTRY_USERNAME', ''),
            registry_password=get('WIT_REGISTRY_PASSWORD', ''),
            system_atr_poll_interval=max(3600.0, float(get('AVATAR_SYSTEM_ATR_POLL_INTERVAL', '3600'))),
            system_atr_call_timeout=float(get('AVATAR_SYSTEM_ATR_CALL_TIMEOUT', '60')),
            entity_aip_enabled=flag(get('AVATAR_ENTITY_AIP_ENABLED', '0')),
            entity_aip_port=int(get('AVATAR_ENTITY_AIP_PORT', '10001')),
            entity_aip_port_end=int(get('AVATAR_ENTITY_AIP_PORT_END', '10442')),
            public_visitor_enabled=flag(get('AVATAR_PUBLIC_VISITOR_ENABLED', '0')),
            visitor_oidc_issuer=get('AVATAR_VISITOR_OIDC_ISSUER', '').rstrip('/'),
            visitor_oidc_audiences=csv_values(get('AVATAR_VISITOR_OIDC_AUDIENCES', '')),
            visitor_oidc_client_id=get('AVATAR_VISITOR_OIDC_CLIENT_ID', '').strip(),
            visitor_gateway_concurrency=int(get('AVATAR_VISITOR_GATEWAY_CONCURRENCY') or 4),
            database_url=require_database_url(get('DATABASE_URL')),
            database_service_url=get('AVATAR_PG_SERVICE_URL', ''),
            redis_socket=get('AVATAR_REDIS_SOCKET', 'redis/redis.sock').strip(),
            kafka_bootstrap=bootstrap,
            amp_heartbeat_interval=float(interval),
            amp_heartbeat_log_max_bytes=int(get('AVATAR_AMP_HEARTBEAT_LOG_MAX_BYTES', '10485760')),
            amp_heartbeat_log_backups=int(get('AVATAR_AMP_HEARTBEAT_LOG_BACKUPS', '3')),
            amp_kafka_brokers=broker_values(amp, 'AMP Kafka'),
            amp_heartbeat_kafka_brokers=broker_values(get('AVATAR_AMP_HEARTBEAT_KAFKA_BROKERS', '').strip(), 'AMP 心跳 Kafka'),
            log_retention_days=int(get('AVATAR_LOG_RETENTION_DAYS', '30')),
            aip_port_reuse_enabled=read_port_reuse(),
            web_app_base_domain=get('AVATAR_WEB_APP_BASE_DOMAIN', ''),
            aip_endpoint_base_domain=get('AVATAR_AIP_ENDPOINT_BASE_DOMAIN', ''),
            aip_domain_bind_port=int(get('AVATAR_AIP_DOMAIN_PORT', '10443')),
            aip_domain_public_port=int(get('AVATAR_AIP_DOMAIN_PUBLIC_PORT', '443')),
            aip_proxy_protocol=flag(get('AVATAR_AIP_PROXY_PROTOCOL', '0')),
            system_aip_domain_url=get('AVATAR_SYSTEM_AIP_DOMAIN_URL', '').strip(),
            pg_pool_min=int(get('AVATAR_PG_POOL_MIN', '1')),
            pg_pool_max=int(get('AVATAR_PG_POOL_MAX', '10')),
            pg_pool_timeout=float(get('AVATAR_PG_POOL_TIMEOUT', '30')),
            wit_registry_url=get('WIT_REGISTRY_URL', ''),
            wit_ca_url=get('WIT_CA_URL', ''),
            wit_registry_mtls_url=get('WIT_REGISTRY_MTLS_URL', ''),
            **cls.sandbox_options(env),
        )


def flag(value):
    return value.strip().lower() in ('1', 'true')


def csv_values(value):
    return tuple(part.strip() for part in value.split(',') if part.strip())


def broker_values(value, label):
    brokers = csv_values(value)
    if value and not brokers:
        raise ValueError(f'{label} broker 列表不能为空')
    return brokers


def provider_base_urls(env):
    names = {provider: f'AVATAR_{provider.upper()}_BASE_URL' for provider in ModelBaseUrlsConfig.model_fields}
    return {provider: env[key] for provider, key in names.items() if key in env}


SHELL_VARIABLES = {
    'AVATAR_PUBLIC_URL', 'AVATAR_REDIS_SOCKET', 'AVATAR_KAFKA_MANAGED', 'AVATAR_KAFKA_BOOTSTRAP',
    'AVATAR_KAFKA_PORT', 'AVATAR_KAFKA_CONTROLLER_PORT', 'AVATAR_KAFKA_IMAGE', 'AVATAR_SANDBOX_MANAGED',
    'AVATAR_SANDBOX_ENABLED', 'AVATAR_SANDBOX_URL', 'AVATAR_SANDBOX_DATA_DIR', 'AVATAR_SANDBOX_IMAGE',
    'AVATAR_SANDBOX_STORAGE_MIB', 'AVATAR_SANDBOX_OFFLINE', 'AVATAR_SYSTEM_AIP_DOMAIN_URL',
}


def main():
    import argparse

    parser = argparse.ArgumentParser()
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument('--check', action='store_true')
    actions.add_argument('--export-shell', action='store_true')
    options = parser.parse_args()
    try:
        values = yaml_environment()
        if options.export_shell:
            lines = []
            for key in sorted(SHELL_VARIABLES & values.keys()):
                value = values[key]
                if any(char in value for char in ('\n', '\r', '\0')):
                    raise ValueError(f'{key} 不能包含换行或 NUL')
                lines.append(f'{key}={value}')
            if lines:
                print('\n'.join(lines))
    except (OSError, ValueError) as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
