"""Resolve an identity-only URL from the platform suffix and one user label."""
import re
import unicodedata
from itertools import count
from urllib.parse import urlsplit

from pypinyin import Style, lazy_pinyin

from avatar.core.platform_settings import DNS_LABEL


def web_app_host(url):
    if not url:
        return ''
    try:
        return urlsplit(url if '://' in url else f'//{url}').hostname or ''
    except ValueError:
        return ''


def registry_web_app_url(value, base_domain):
    host = web_app_host(value)
    label, _, suffix = host.partition('.')
    if not base_domain or suffix != base_domain or not DNS_LABEL.fullmatch(label):
        return ''
    return f'https://{host}'


def resolve_web_app_url(template, name, prefix, reserved):
    """Return the URL and any field error. None selects automatic generation."""
    if not template:
        return '', '请联系管理员设置根域名'
    limit = min(63, 252 - len(template))
    if prefix is not None:
        prefix = prefix.lower()
        if not prefix:
            return '', '请填写 Web App URL 前缀'
        if not prefix.isascii() or len(prefix) > limit or not DNS_LABEL.fullmatch(prefix):
            return '', f'前缀须为 1–{limit} 个英文字母、数字或连字符，首尾须为字母或数字'
        host = f'{prefix}.{template}'
        if host in reserved:
            return '', '此 Web App URL 已被占用'
        return host, ''
    if not name.strip():
        return '', '请先填写姓名，或手动填写 Web App URL 前缀'
    initials = ''.join(lazy_pinyin(name, style=Style.FIRST_LETTER))
    ascii_name = ''.join(char for char in unicodedata.normalize('NFKD', initials)
                         if not unicodedata.combining(char))
    base = re.sub(r'[^a-z0-9]+', '-', ascii_name.lower()).strip('-') or 'avatar'
    for number in count(1):
        suffix = '' if number == 1 else f'-{number}'
        room = limit - len(suffix)
        if room < 1:
            return '', '可生成的前缀已用尽，请手动填写 Web App URL 前缀'
        host = f"{base[:room].rstrip('-')}{suffix}.{template}"
        if host not in reserved:
            return host, ''
