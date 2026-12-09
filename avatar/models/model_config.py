# 模块说明：模型配置与凭据保护：平台建议、配置脱敏及本地主密钥加密，与可公开个人资料分离。
"""Model configuration and encrypted credentials, separate from personal profiles."""
import hashlib
import hmac
import json
import os
from pathlib import Path
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from avatar.contracts.db import AccountScope, ServiceScope
from avatar.core.database_access import database_access
from avatar.core.config import provider_base_urls
from avatar.core.yaml_config import config_environment
from avatar.models.effort import levels
from avatar.models.limits import limits, validate
from avatar.models.repository import account_configuration, default_configuration, default_reference, encrypted_model_exists

PROVIDERS = {
    "openai": ("OpenAI", "openai", "https://api.openai.com/v1"),
    "deepseek": ("DeepSeek", "openai", "https://api.deepseek.com/v1"),
    "qwen": ("通义千问 / 百炼", "openai", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    "moonshot": ("Kimi / Moonshot", "openai", "https://api.moonshot.cn/v1"),
    "glm": ("智谱 GLM", "openai", "https://open.bigmodel.cn/api/paas/v4"),
    "siliconflow": ("硅基流动", "openai", "https://api.siliconflow.cn/v1"),
    "openrouter": ("OpenRouter", "openai", "https://openrouter.ai/api/v1"),
    "anthropic": ("Anthropic / Claude", "anthropic", "https://api.anthropic.com/v1"),
    "gemini": ("Google Gemini", "gemini", "https://generativelanguage.googleapis.com/v1beta"),
    "custom": ("自定义平台 / 网关", "openai", ""),
}


# 预设平台只连接固定官方地址，自定义网关必须显式选择 custom。
def effective_providers(settings=None):
    overrides = settings.model_base_urls if settings is not None else provider_base_urls(config_environment())
    return {name: (label, api, overrides.get(name, url).rstrip('/'))
            for name, (label, api, url) in PROVIDERS.items()}


def provider_base_url(provider, value, *, settings=None, base_urls=None):
    urls = effective_providers(settings) if base_urls is None else None
    default = urls[provider][2] if urls is not None else base_urls.get(provider, PROVIDERS[provider][2]).rstrip('/')
    if provider!='custom' and value and value.rstrip('/')!=default:
        raise HTTPException(422,'预设平台的 API 地址固定；使用其他地址请选择自定义平台 / 网关')
    return value.rstrip('/') if provider=='custom' else default


# 模型名称为可编辑建议，实际可用性由上游账户决定。
MODEL_PRESETS = {
    "openai": ["gpt-4.1-mini", "gpt-4.1", "gpt-4o"],
    "deepseek": ["deepseek-v4-flash", "deepseek-v4-pro"],
    "qwen": ["qwen-plus", "qwen-turbo", "qwen-max"],
    "moonshot": ["moonshot-v1-8k", "moonshot-v1-32k"],
    "glm": ["glm-4-plus", "glm-4-flash"],
    "siliconflow": ["deepseek-ai/DeepSeek-V3", "Qwen/Qwen2.5-72B-Instruct"],
    "openrouter": ["openai/gpt-4.1-mini", "google/gemini-2.5-flash"],
    "anthropic": ["claude-sonnet-4-5", "claude-haiku-4-5"],
    "gemini": ["gemini-2.5-flash", "gemini-2.5-pro"],
    "custom": [],
}

# 职责：组织前端可选择的平台与模型预设目录。
# 输入：使用 PROVIDERS 与 MODEL_PRESETS 常量，无需网络请求。
# 结果与约束：返回平台 ID、名称、接口格式、默认根地址和模型建议；实际可用性由上游账户决定。
def catalog(settings=None):
    return [{"id": k, "name": v[0], "api_format": v[1], "base_url": v[2], "models": MODEL_PRESETS[k], "model_limits": {model: limits(k,model) for model in MODEL_PRESETS[k] if limits(k,model)}} for k, v in effective_providers(settings).items()]


# 职责：提取可向前端展示的模型配置并隐藏凭据。
# 输入：config 为可能包含 encrypted_key 的配置字典。
# 结果与约束：仅返回平台、格式、地址、模型、输出上限及 key_configured 标志，不返回明文或密文 Key。
def public_config(config):
    return {k: config[k] for k in ("provider", "api_format", "base_url", "model", "max_tokens", "vision_enabled", "audio_enabled", "context_tokens", "compression_ratio", "reasoning_effort", "capability_status", "capability_source") if k in config} | {
        "key_configured": bool(config.get("encrypted_key"))}


_PLATFORM_KEY_PREFIX = 'avatar-platform:'


def model_key(vault, config):
    value = config['encrypted_key']
    if value.startswith(_PLATFORM_KEY_PREFIX):
        return vault.platform_key(value, config)
    return vault.decrypt(value)


# 职责：管理模型 API Key 的本地加密主密钥及配置合并。
# 输入：使用数据目录中的 model-secrets.key 和 Fernet 对称加密。
# 结果与约束：与个人资料公开字段分离；数据库和主密钥须配套备份，已有密文时禁止重新生成替代密钥。
class SecretVault:
    # 职责：加载或首次生成模型凭据加密主密钥。
    # 输入：data_dir 为受保护数据目录，database 用于检查是否已有加密配置。
    # 结果与约束：已有密文但主密钥缺失时启动失败；首次创建使用排他写入、0600 权限和 fsync，随后初始化加密器。
    def __init__(self, data_dir: Path, database, *, base_urls=None):
        self.database = database
        self.base_urls = base_urls
        path = data_dir / "model-secrets.key"
        if not path.exists():
            with database.read(ServiceScope('Check stored model keys before creating the vault')) as db:
                existing = encrypted_model_exists(db)
            if existing:
                raise RuntimeError("模型加密主密钥缺失，请恢复 data/model-secrets.key，禁止生成新密钥覆盖")
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "wb") as out:
                    out.write(Fernet.generate_key())
                    out.flush()
                    os.fsync(out.fileno())
            except FileExistsError:
                pass
        path.chmod(0o600)
        self.cipher = Fernet(path.read_bytes())

    # 职责：加密准备保存的模型 API Key。
    # 输入：value 为明文字符串，仅在服务端处理。
    # 结果与约束：返回 Fernet 密文字符串；调用者负责保存，不应记录明文日志。
    def encrypt(self, value):
        return self.cipher.encrypt(value.encode()).decode()

    # 职责：解密调用上游模型所需的 API Key。
    # 输入：value 为数据库中保存的 Fernet 密文。
    # 结果与约束：返回明文供模型请求使用；密文或主密钥不匹配返回 503，提示恢复主密钥，不自动覆盖。
    def decrypt(self, value):
        try:
            return self.cipher.decrypt(value.encode()).decode()
        except (InvalidToken, ValueError):
            raise HTTPException(503, "模型密钥无法解密，请联系管理员恢复加密主密钥")

    def platform_key(self, reference, config):
        try:
            _, kind, account_token, version, digest = reference.split(':')
            if not reference.isascii():
                raise ValueError('Non-ASCII credential reference')
            account = bytes.fromhex(account_token).decode()
        except (ValueError, UnicodeError):
            raise HTTPException(409, '平台默认模型已变化，请刷新后重试') from None
        if kind not in ('llm', 'embedding') or not account:
            raise HTTPException(409, '平台默认模型已变化，请刷新后重试')

        identity, service_access = database_access()
        if not service_access:
            if identity is None:
                raise HTTPException(403, '无权使用该账户的平台模型配置')
            with self.database.read(AccountScope(identity)) as db:
                allowed = default_reference(db, account, kind).get('encrypted_key', '')
            if not hmac.compare_digest(allowed, reference):
                raise HTTPException(409, '平台默认模型已变化或当前请求无权使用，请刷新后重试')

        with self.database.read(ServiceScope('Resolve the approved model credential for one request'),
                                repeatable_read=True) as db:
            row = default_configuration(db, kind)
            custom = account_configuration(db, kind, account)
        if not row or not row['is_complete'] or custom and custom['is_complete']:
            raise HTTPException(409, '平台默认模型已变化，请刷新后重试')
        expected = hashlib.sha256('\x1f'.join((account, kind, str(row['version']), row['config'])).encode()).hexdigest()
        actual = json.loads(row['config'])
        if (version != str(row['version']) or not hmac.compare_digest(digest, expected)
                or any(config.get(field) != actual.get(field) for field in ('provider','api_format','base_url','model'))):
            raise HTTPException(409, '平台默认模型已变化，请刷新后重试')
        return self.decrypt(actual['encrypted_key'])

    # 职责：将本次模型配置输入与已有配置合并。
    # 输入：request 为可选 ModelConfigInput，previous 为含旧密文的配置字典。
    # 结果与约束：未提交配置时保留原值；新 Key 加密保存，只有平台、格式和地址均未变化才可沿用旧 Key，避免泄露到新端点。
    def resolve(self, request, previous, *, base_urls=None):
        if request is None:
            return previous
        data = request.model_dump(exclude={"api_key"})
        _, api_format, _ = PROVIDERS[request.provider]
        data["api_format"] = api_format if request.provider != "custom" else request.api_format
        data["base_url"] = provider_base_url(request.provider, request.base_url, base_urls=self.base_urls if base_urls is None else base_urls)
        key = request.api_key.get_secret_value().strip() if request.api_key else ""
        # 平台、地址或格式变化时禁止自动携带旧 Key；新目标必须由用户明确提供凭据。
        same_target = all(previous.get(k) == data[k] for k in ("provider", "api_format", "base_url"))
        if same_target and previous.get('model')==data['model']:
            for name in ('vision_enabled','audio_enabled'):
                if name not in request.model_fields_set:data[name]=previous.get(name,False)
            if 'reasoning_effort' not in request.model_fields_set:
                data['reasoning_effort'] = previous.get('reasoning_effort')
        if data.get('reasoning_effort') and data['reasoning_effort'] not in levels(data):
            raise HTTPException(422, '当前接口和模型不支持所选推理强度，请选择模型默认或受支持的等级')
        data['context_tokens']=data.get('context_tokens') or (limits(data['provider'],data['model']) or {}).get('context_tokens',128000)
        validate(data)
        data["encrypted_key"] = self.encrypt(key) if key else previous.get("encrypted_key", "") if same_target else ""
        return data


# 职责：检查提交审核或模型调用所需配置是否齐全。
# 输入：config 为已解析模型配置，要求模型、根地址和 encrypted_key 均非空。
# 结果与约束：检查通过无返回值；缺项返回 422，本方法不验证上游 Key 权限或余额。
def complete(config):
    return all(config.get(k) for k in ("model", "base_url", "encrypted_key"))


def require_complete(config):
    if not complete(config):
        raise HTTPException(422, "请配置模型平台、模型名称、API 地址和 API Key 后提交审核")
