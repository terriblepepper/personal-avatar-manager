"""Typed deployment configuration shared by Python and the startup scripts."""
import json
import logging
import os
from collections import ChainMap
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


SOURCE_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_ROOT = SOURCE_ROOT / 'avatar'
ROOT = PACKAGE_ROOT / '_resources' if (PACKAGE_ROOT / '_resources').is_dir() else SOURCE_ROOT


class ConfigSection(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True, allow_inf_nan=False,
                              hide_input_in_errors=True)


def env_field(default, name):
    return Field(default, json_schema_extra={'env': name})


class AppConfig(ConfigSection):
    provider: Literal['demo','acps-direct'] = env_field('demo', 'AVATAR_PROVIDER')
    public_url: str = env_field("", 'AVATAR_PUBLIC_URL')
    secure_cookie: bool = env_field(False, 'AVATAR_SECURE_COOKIE')
    enable_api_docs: bool = env_field(False, 'AVATAR_ENABLE_API_DOCS')
    trusted_proxies: list[str] = env_field([], 'AVATAR_TRUSTED_PROXIES')
    log_retention_days: int = env_field(30, 'AVATAR_LOG_RETENTION_DAYS')
    memory_recent_messages: int = env_field(6, 'AVATAR_MEMORY_RECENT_MESSAGES')
    iconify_host: str = env_field('api.iconify.design', 'AVATAR_ICONIFY_HOST')


class PoolConfig(ConfigSection):
    min_size: int = env_field(1, 'AVATAR_PG_POOL_MIN')
    max_size: int = env_field(10, 'AVATAR_PG_POOL_MAX')
    timeout: float = env_field(30.0, 'AVATAR_PG_POOL_TIMEOUT')


class DatabaseConfig(ConfigSection):
    pool: PoolConfig = Field(default_factory=PoolConfig)


class RedisConfig(ConfigSection):
    socket: str = env_field('redis/redis.sock', 'AVATAR_REDIS_SOCKET')


class AmpKafkaConfig(ConfigSection):
    brokers: list[str] | None = env_field(None, 'AVATAR_AMP_KAFKA_BROKERS')
    heartbeat_brokers: list[str] = env_field([], 'AVATAR_AMP_HEARTBEAT_KAFKA_BROKERS')
    heartbeat_interval: float = env_field(30.0, 'AVATAR_AMP_HEARTBEAT_INTERVAL')
    heartbeat_log_max_bytes: int = env_field(10485760, 'AVATAR_AMP_HEARTBEAT_LOG_MAX_BYTES')
    heartbeat_log_backups: int = env_field(3, 'AVATAR_AMP_HEARTBEAT_LOG_BACKUPS')


class KafkaConfig(ConfigSection):
    managed: bool = env_field(True, 'AVATAR_KAFKA_MANAGED')
    bootstrap: str = env_field('127.0.0.1:19092', 'AVATAR_KAFKA_BOOTSTRAP')
    port: int = env_field(19092, 'AVATAR_KAFKA_PORT')
    controller_port: int = env_field(19093, 'AVATAR_KAFKA_CONTROLLER_PORT')
    image: str = env_field("", 'AVATAR_KAFKA_IMAGE')
    amp: AmpKafkaConfig = Field(default_factory=AmpKafkaConfig)


class OidcConfig(ConfigSection):
    enabled: bool = env_field(False, 'AVATAR_OIDC_ENABLED')
    issuer: str = env_field("", 'AVATAR_OIDC_ISSUER')
    client_id: str = env_field('personal-avatar', 'AVATAR_OIDC_CLIENT_ID')


class VisitorOidcConfig(ConfigSection):
    issuer: str = env_field("", 'AVATAR_VISITOR_OIDC_ISSUER')
    client_id: str = env_field("", 'AVATAR_VISITOR_OIDC_CLIENT_ID')
    audiences: list[str] = env_field([], 'AVATAR_VISITOR_OIDC_AUDIENCES')


class VisitorConfig(ConfigSection):
    enabled: bool = env_field(False, 'AVATAR_PUBLIC_VISITOR_ENABLED')
    gateway_concurrency: int = env_field(4, 'AVATAR_VISITOR_GATEWAY_CONCURRENCY')
    oidc: VisitorOidcConfig = Field(default_factory=VisitorOidcConfig)


class WitConfig(ConfigSection):
    registry_url: str = env_field("", 'WIT_REGISTRY_URL')
    ca_url: str = env_field("", 'WIT_CA_URL')
    registry_mtls_url: str = env_field("", 'WIT_REGISTRY_MTLS_URL')


class SystemAipConfig(ConfigSection):
    aip_enabled: bool = env_field(False, 'AVATAR_SYSTEM_AIP_ENABLED')
    aic: str = env_field("", 'AVATAR_SYSTEM_AIP_AIC')
    host: str = env_field('0.0.0.0', 'AVATAR_SYSTEM_AIP_HOST')
    port: int = env_field(10000, 'AVATAR_SYSTEM_AIP_PORT')
    public_url: str = env_field("", 'AVATAR_SYSTEM_AIP_PUBLIC_URL')
    domain_url: str = env_field("", 'AVATAR_SYSTEM_AIP_DOMAIN_URL')
    atr_enabled: bool = env_field(False, 'AVATAR_SYSTEM_ATR_ENABLED')
    atr_poll_interval: float = env_field(3600.0, 'AVATAR_SYSTEM_ATR_POLL_INTERVAL')
    atr_call_timeout: float = env_field(60.0, 'AVATAR_SYSTEM_ATR_CALL_TIMEOUT')


class EntityAipConfig(ConfigSection):
    aip_enabled: bool = env_field(False, 'AVATAR_ENTITY_AIP_ENABLED')
    port_start: int = env_field(10001, 'AVATAR_ENTITY_AIP_PORT')
    port_end: int = env_field(10442, 'AVATAR_ENTITY_AIP_PORT_END')


class AipConfig(ConfigSection):
    web_app_base_domain: str = env_field("", 'AVATAR_WEB_APP_BASE_DOMAIN')
    endpoint_base_domain: str = env_field("", 'AVATAR_AIP_ENDPOINT_BASE_DOMAIN')
    port_reuse_enabled: bool = env_field(False, 'AVATAR_AIP_PORT_REUSE_ENABLED')
    domain_port: int = env_field(10443, 'AVATAR_AIP_DOMAIN_PORT')
    domain_public_port: int = env_field(443, 'AVATAR_AIP_DOMAIN_PUBLIC_PORT')
    proxy_protocol: bool = env_field(False, 'AVATAR_AIP_PROXY_PROTOCOL')
    system: SystemAipConfig = Field(default_factory=SystemAipConfig)
    entity: EntityAipConfig = Field(default_factory=EntityAipConfig)


class ModelBaseUrlsConfig(ConfigSection):
    openai: str = env_field('https://api.openai.com/v1', 'AVATAR_OPENAI_BASE_URL')
    deepseek: str = env_field('https://api.deepseek.com/v1', 'AVATAR_DEEPSEEK_BASE_URL')
    qwen: str = env_field('https://dashscope.aliyuncs.com/compatible-mode/v1', 'AVATAR_QWEN_BASE_URL')
    moonshot: str = env_field('https://api.moonshot.cn/v1', 'AVATAR_MOONSHOT_BASE_URL')
    glm: str = env_field('https://open.bigmodel.cn/api/paas/v4', 'AVATAR_GLM_BASE_URL')
    siliconflow: str = env_field('https://api.siliconflow.cn/v1', 'AVATAR_SILICONFLOW_BASE_URL')
    openrouter: str = env_field('https://openrouter.ai/api/v1', 'AVATAR_OPENROUTER_BASE_URL')
    anthropic: str = env_field('https://api.anthropic.com/v1', 'AVATAR_ANTHROPIC_BASE_URL')
    gemini: str = env_field('https://generativelanguage.googleapis.com/v1beta', 'AVATAR_GEMINI_BASE_URL')


class ModelsConfig(ConfigSection):
    proxy: str = env_field("", 'AVATAR_MODEL_PROXY')
    dns_aliases: dict[str, str] = env_field({}, 'AVATAR_MODEL_DNS_ALIASES')
    http_allowlist: list[str] = env_field([], 'AVATAR_MODEL_HTTP_ALLOWLIST')
    https_allowlist: list[str] = env_field([], 'AVATAR_MODEL_HTTPS_ALLOWLIST')
    https_insecure_endpoints: list[str] = env_field([], 'AVATAR_MODEL_HTTPS_INSECURE_ENDPOINTS')
    siliconflow_catalog_url: str = env_field('https://www.siliconflow.cn/models', 'AVATAR_SILICONFLOW_CATALOG_URL')
    base_urls: ModelBaseUrlsConfig = Field(default_factory=ModelBaseUrlsConfig)

    @field_validator('http_allowlist', 'https_allowlist', 'https_insecure_endpoints', mode='before')
    @classmethod
    def allowlist_entries(cls, value, info):
        entries = value if isinstance(value, list) else [value]
        valid = []
        for index, entry in enumerate(entries, 1):
            if isinstance(entry, str):
                valid.append(entry)
            else:
                logging.getLogger(__name__).warning('models.%s 第 %d 项不是字符串，已忽略', info.field_name, index)
        return valid


class SandboxPoolConfig(ConfigSection):
    enabled: bool = env_field(True, 'AVATAR_SANDBOX_POOL_ENABLED')
    min_warm: int = env_field(2, 'AVATAR_SANDBOX_POOL_MIN_WARM')
    max_warm: int = env_field(12, 'AVATAR_SANDBOX_POOL_MAX_WARM')
    idle_ttl: float = env_field(600.0, 'AVATAR_SANDBOX_POOL_IDLE_TTL')
    scale_window: float = env_field(300.0, 'AVATAR_SANDBOX_POOL_SCALE_WINDOW')


class SandboxConfig(ConfigSection):
    enabled: bool = env_field(False, 'AVATAR_SANDBOX_ENABLED')
    offline: bool = env_field(False, 'AVATAR_SANDBOX_OFFLINE')
    data_dir: str | None = env_field(None, 'AVATAR_SANDBOX_DATA_DIR')
    image: str = env_field('avatar-sandbox:1.7.1', 'AVATAR_SANDBOX_IMAGE')
    network_policy: str = env_field('deny', 'AVATAR_SANDBOX_NETWORK_POLICY')
    cpu: str = env_field('1', 'AVATAR_SANDBOX_CPU')
    memory: str = env_field('512Mi', 'AVATAR_SANDBOX_MEMORY')
    pids_limit: int = env_field(128, 'AVATAR_SANDBOX_PIDS_LIMIT')
    timeout: float = env_field(60.0, 'AVATAR_SANDBOX_TIMEOUT')
    ready_timeout: float = env_field(45.0, 'AVATAR_SANDBOX_READY_TIMEOUT')
    storage_mib: int = env_field(5120, 'AVATAR_SANDBOX_STORAGE_MIB')
    concurrency: int = env_field(4, 'AVATAR_SANDBOX_CONCURRENCY')
    per_user: int = env_field(1, 'AVATAR_SANDBOX_PER_USER')
    pool: SandboxPoolConfig = Field(default_factory=SandboxPoolConfig)
    https_resources: dict[str, str] = env_field({}, 'AVATAR_SANDBOX_HTTPS_RESOURCES')


class YamlConfigModel(ConfigSection):
    app: AppConfig = Field(default_factory=AppConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    redis: RedisConfig = Field(default_factory=RedisConfig)
    kafka: KafkaConfig = Field(default_factory=KafkaConfig)
    oidc: OidcConfig = Field(default_factory=OidcConfig)
    visitor: VisitorConfig = Field(default_factory=VisitorConfig)
    wit: WitConfig = Field(default_factory=WitConfig)
    aip: AipConfig = Field(default_factory=AipConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)

    @model_validator(mode='before')
    @classmethod
    def credentials_belong_in_env(cls, value):
        private = {
            'database_url', 'database_service_url', 'pg_service_url', 'pg_migration_url',
            'oidc_client_secret', 'client_secret', 'registry_username', 'registry_password', 'sandbox_api_key',
            'api_key', 'password', 'secret', 'token', 'dsn',
            'avatar_pg_service_url', 'avatar_pg_migration_url', 'avatar_oidc_client_secret',
            'wit_registry_username', 'wit_registry_password', 'avatar_sandbox_api_key',
        }
        stack, seen = [value], set()
        while stack:
            item = stack.pop()
            if id(item) in seen:
                continue
            seen.add(id(item))
            if isinstance(item, dict):
                if any(isinstance(k, str) and k.lower() in private for k in item):
                    raise ValueError('凭据与数据库 DSN 须保存在 .env 中')
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
        return value


def resolve_config_path(explicit=None):
    chosen = explicit if explicit is not None else os.environ.get('AVATAR_CONFIG_FILE')
    if chosen is not None:
        if not str(chosen).strip():
            return None
        path = Path(chosen).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f'找不到 AVATAR_CONFIG_FILE: {path}')
        if not path.is_file():
            raise ValueError(f'AVATAR_CONFIG_FILE 必须是普通文件: {path}')
        return path
    candidates = [Path.cwd() / 'config.yaml']
    if ROOT == SOURCE_ROOT:
        candidates.append(SOURCE_ROOT / 'config.yaml')
    for path in candidates:
        if path.exists():
            if not path.is_file():
                raise ValueError(f'配置路径必须是普通文件: {path}')
            return path.resolve()
    return None


def load_yaml_config(path=None):
    path = resolve_config_path(path)
    if path is None:
        return YamlConfigModel()
    try:
        content = path.read_text(encoding='utf-8')
        document = yaml.safe_load(content)
    except yaml.YAMLError as exc:
        mark = getattr(exc, 'problem_mark', None)
        location = f'第 {mark.line + 1} 行' if mark is not None else '未知位置'
        raise ValueError(f'YAML 配置格式无效（{location}）: {path}') from None
    if document is None and yaml.compose(content, Loader=yaml.SafeLoader) is None:
        document = {}
    if not isinstance(document, dict):
        raise ValueError('config.yaml 顶层必须是键值映射对象')
    return YamlConfigModel.model_validate(document)


def config_fields(section, prefix=(), *, explicit=True):
    for field, info in type(section).model_fields.items():
        if explicit and field not in section.model_fields_set:
            continue
        value = getattr(section, field)
        path = (*prefix, field)
        if isinstance(value, ConfigSection):
            yield from config_fields(value, path, explicit=explicit)
        else:
            yield path, info.json_schema_extra['env'], value


def shell_value(path, value):
    if isinstance(value, bool):
        if path == ('aip', 'port_reuse_enabled'):
            return 'true' if value else 'false'
        return '1' if value else '0'
    if isinstance(value, list):
        return ','.join(value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


@lru_cache(maxsize=8)
def _yaml_env(path, stamp):
    return {name: shell_value(keys, value) for keys, name, value in config_fields(load_yaml_config(path))
            if value is not None}


def yaml_environment():
    path = resolve_config_path()
    if path is None:
        return {}
    stat = path.stat()
    stamp = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino, stat.st_size)
    return _yaml_env(path, stamp)


def config_environment():
    aliases = {
        'AVATAR_PUBLIC_VISITOR_ENABLED': 'AVATAR_TOWN_PUBLIC_ENABLED',
        'AVATAR_VISITOR_GATEWAY_CONCURRENCY': 'AVATAR_TOWN_GATEWAY_CONCURRENCY',
        'AVATAR_VISITOR_OIDC_ISSUER': 'AVATAR_TOWN_OIDC_ISSUER',
        'AVATAR_VISITOR_OIDC_CLIENT_ID': 'AVATAR_TOWN_OIDC_CLIENT_ID',
        'AVATAR_VISITOR_OIDC_AUDIENCES': 'AVATAR_TOWN_OIDC_AUDIENCES',
    }
    overrides = {name: os.environ[alias] for name, alias in aliases.items() if alias in os.environ}
    return ChainMap(os.environ, overrides, yaml_environment())


def config_value(name, default=''):
    return config_environment().get(name, default)
