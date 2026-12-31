"""Managed dynamic option dictionaries backed by injected system_settings storage."""
from __future__ import annotations

import json
import re
import unicodedata

from fastapi import HTTPException

from avatar.contracts.db import ServiceScope
from avatar.core.db import dump, event, now

DICTIONARY_SETTING_KEY = 'profile_option_dictionaries'
MANAGED_DICTIONARIES = {
    'teacher_team': {'label': '所属教师团队', 'max_items': 200, 'max_length': 60},
}


def _canonical_key(value: str) -> str:
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', value)).casefold()


def _normalize_value(raw: str, max_length: int) -> str:
    if not isinstance(raw, str):
        raise HTTPException(422, '选项名称必须是文本')
    if any(unicodedata.category(ch)[0] == 'C' for ch in raw):
        raise HTTPException(422, '选项名称不能包含换行或控制字符')
    normalized = unicodedata.normalize('NFKC', raw).strip()
    if not normalized:
        raise HTTPException(422, '选项名称不能为空')
    if len(normalized) > max_length:
        raise HTTPException(422, f'选项名称长度不能超过 {max_length} 个字符')
    return normalized


class DataDictionaries:
    """Read and mutate admin-managed profile dropdown dictionaries via system_settings."""

    def __init__(self, database, system_settings):
        self.database = database
        self.system_settings = system_settings

    def _spec(self, key: str) -> dict:
        spec = MANAGED_DICTIONARIES.get(key)
        if spec is None:
            raise HTTPException(404, '字典不存在')
        return spec

    @staticmethod
    def _decode(raw: str | None) -> dict:
        if not raw:
            return {'version': 1}
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return {'version': 1}
        return data if isinstance(data, dict) else {'version': 1}

    def _format(self, key: str, payload: dict) -> dict:
        spec = self._spec(key)
        raw_items = payload.get(key)
        items = [item for item in raw_items if isinstance(item, dict) and isinstance(item.get('value'), str)] if isinstance(raw_items, list) else []
        return {
            'key': key,
            'label': spec['label'],
            'max_items': spec['max_items'],
            'max_length': spec['max_length'],
            'items': items,
        }

    def enabled_options(self, key: str = 'teacher_team') -> list[str]:
        self._spec(key)
        if self.system_settings is None:
            return []
        payload = self._decode(self.system_settings.setting(DICTIONARY_SETTING_KEY))
        return [item['value'] for item in self._format(key, payload)['items'] if item.get('enabled', True)]

    def list_dictionaries(self) -> dict:
        payload = self._decode(self.system_settings.setting(DICTIONARY_SETTING_KEY)) if self.system_settings else {'version': 1}
        return {'dictionaries': [self._format(key, payload) for key in MANAGED_DICTIONARIES]}

    def add_item(self, user: dict, key: str, raw_value: str) -> dict:
        spec = self._spec(key)
        value = _normalize_value(raw_value, spec['max_length'])
        canonical = _canonical_key(value)
        with self.database.write(
            ServiceScope('Update profile option dictionaries'),
            advisory_lock_key='setting:' + DICTIONARY_SETTING_KEY,
        ) as db:
            payload = self._decode(self.system_settings.setting_in(db, DICTIONARY_SETTING_KEY))
            items = list(self._format(key, payload)['items'])
            if any(_canonical_key(item['value']) == canonical for item in items):
                raise HTTPException(409, '该选项已存在（含已停用项）')
            if len(items) >= spec['max_items']:
                raise HTTPException(422, f'选项数量不能超过 {spec["max_items"]} 个')
            items.append({
                'value': value,
                'enabled': True,
                'created_at': now(),
                'created_by': user['id'],
            })
            payload['version'] = 1
            payload[key] = items
            self.system_settings.save_setting_in(db, DICTIONARY_SETTING_KEY, dump(payload))
            event(db, user['id'], user['username'], '新增字典选项', f'{spec["label"]}：{value}', actor_id=user['id'])
        return self._format(key, payload)

    def set_item_enabled(self, user: dict, key: str, raw_value: str, enabled: bool) -> dict:
        spec = self._spec(key)
        value = _normalize_value(raw_value, spec['max_length'])
        canonical = _canonical_key(value)
        with self.database.write(
            ServiceScope('Toggle profile option dictionary item'),
            advisory_lock_key='setting:' + DICTIONARY_SETTING_KEY,
        ) as db:
            payload = self._decode(self.system_settings.setting_in(db, DICTIONARY_SETTING_KEY))
            items = list(self._format(key, payload)['items'])
            target = next((item for item in items if _canonical_key(item['value']) == canonical), None)
            if target is None:
                raise HTTPException(404, '字典选项不存在')
            target['enabled'] = bool(enabled)
            target['updated_at'] = now()
            target['updated_by'] = user['id']
            payload['version'] = 1
            payload[key] = items
            self.system_settings.save_setting_in(db, DICTIONARY_SETTING_KEY, dump(payload))
            action = '启用字典选项' if enabled else '停用字典选项'
            event(db, user['id'], user['username'], action, f'{spec["label"]}：{target["value"]}', actor_id=user['id'])
        return self._format(key, payload)

    @staticmethod
    def validate_teacher_team(value: str, enabled_options, preserved=()) -> None:
        if not value:
            return
        if value in enabled_options or value in preserved:
            return
        raise HTTPException(422, '所属教师团队不在可选列表中，请从下拉列表选择')
