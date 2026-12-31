"""Shared avatar directory query, matching, sanitization, and natural-language rendering."""
from __future__ import annotations

import re
import unicodedata
from typing import Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from avatar.contracts.profile_fields import GENDER_OPTIONS

COMPOUND_SURNAMES = tuple(sorted(set((
    '欧阳', '司马', '上官', '诸葛', '东方', '皇甫', '尉迟', '慕容', '令狐',
    '长孙', '宇文', '司徒', '司空', '端木', '公孙', '轩辕', '独孤', '南宫',
    '申屠', '太史', '鲜于', '闾丘', '濮阳', '淳于', '单于', '钟离', '赫连',
    '澹台', '夏侯', '呼延', '拓跋', '闻人', '宗政', '百里', '东郭', '西门',
    '东门', '仲孙', '漆雕', '乐正', '壤驷', '公良', '宰父', '谷梁', '左丘',
    '夹谷', '范姜', '欧侯', '梁丘', '羊舌', '微生', '巫马', '第五',
)), key=len, reverse=True))

DIRECTORY_FILTER_GUIDANCE = (
    '支持结构化筛选字段：query（姓名、常用称呼、分身名、AIC、研究方向、机构或关键词）、'
    'surname（姓氏，支持复姓如“欧阳”“司马”）、gender（男/女/其他/不愿透露）、'
    'teacher_team（所属教师团队）、person_type（student/teacher）、offset（分页偏移）。'
    '查询特定姓氏/性别/团队时优先填入对应结构化字段，不要把整句提问放进 query。'
)

_PREFIX_RE = re.compile(
    r'^(?:请(?:问|帮我)?|麻烦(?:帮我)?|帮我找|帮我查|帮我|我想找|想找|寻找|查一下|找一下|查找|搜索|检索|查看|查询|有没有叫|有没有|找|查|叫)\s*'
)
_SUFFIX_RE = re.compile(
    r'(?:的?(?:公开)?分身(?:名称)?|分身|同学|老师|副教授|教授|讲师|副研究员|研究员|导师|教师|博士后|博士|硕士|先生|女士|小姐)+$'
)
_BROWSE_ONLY_RE = re.compile(
    r'^(?:所有|全部|公开|平台|目前|现在|当前|哪些|哪几位|哪位|几个|有哪些|有哪几位|都有谁|名单|列表|目录|列出|查看|查一下|查询|看看|介绍|一下|分身|老师|教师|学生|同学|的|吗|呢|啊|吧|\s|[？?。！!，,、:：])+$'
)
_SURNAME_CLAUSE_RE = re.compile(r'姓\s*(' + '|'.join(COMPOUND_SURNAMES) + r'|[\u4e00-\u9fff]|[A-Za-z]+)')
_DISPLAY_FIELDS = (
    'aic', 'name', 'avatar_name', 'preferred_name', 'person_type',
    'teacher_team', 'gender', 'organization', 'specialty', 'bio', 'match_kind',
)
_TRUNCATED_FIELDS = frozenset({'bio', 'organization', 'specialty', 'teacher_team'})


class AvatarDirectoryQuery(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    query: str = Field(default='', max_length=200)
    surname: str = Field(default='', max_length=10)
    gender: Literal['', '男', '女', '其他', '不愿透露'] = ''
    teacher_team: str = Field(default='', max_length=60)
    person_type: Literal['', 'student', 'teacher'] = ''
    offset: int = Field(default=0, ge=0, le=2**31 - 1)
    limit: int = Field(default=10, ge=1, le=50)


class DirectoryMatch(NamedTuple):
    items: list[dict]
    total: int
    offset: int
    limit: int
    fuzzy: bool
    resolved_team: str


def normalize_text(value: str | None) -> str:
    if not value:
        return ''
    text = unicodedata.normalize('NFKC', str(value)).casefold()
    return re.sub(r'\s+', ' ', text).strip()


def _compact(value: str | None) -> str:
    return re.sub(r'[\s，,。！!？?、:：;；“”"\'（）()《》【】\[\]]+', '', normalize_text(value))


def strip_search_affixes(text: str | None) -> str:
    cleaned = _compact(text)
    if not cleaned:
        return ''
    previous = None
    while cleaned and cleaned != previous:
        previous = cleaned
        candidate = _PREFIX_RE.sub('', cleaned).strip()
        if candidate:
            cleaned = candidate
    previous = None
    while cleaned and cleaned != previous:
        previous = cleaned
        candidate = _SUFFIX_RE.sub('', cleaned).strip()
        if candidate:
            cleaned = candidate
    return cleaned


def extract_surname(name: str | None) -> str:
    text = normalize_text(name)
    if not text:
        return ''
    for compound in COMPOUND_SURNAMES:
        if text.startswith(compound.casefold()):
            return compound.casefold()
    return text[0]


def normalize_gender(value: str | None) -> str:
    text = normalize_text(value)
    if not text:
        return ''
    if text in GENDER_OPTIONS:
        return text
    if '不愿透露' in text:
        return '不愿透露'
    if '其他' in text:
        return '其他'
    if re.search(r'^(?:女|女性|女生|女老师|女教授|女教师|女同学|女士)$', text):
        return '女'
    if re.search(r'^(?:男|男性|男生|男老师|男教授|男教师|男同学|先生)$', text):
        return '男'
    return ''


def resolve_team_filter(raw_team: str | None, enabled_teams: tuple[str, ...] | list[str] = ()) -> str:
    needle = _compact(raw_team)
    if not needle:
        return ''
    needle_core = needle[:-2] if needle.endswith('团队') and len(needle) > 2 else needle
    exact = [team for team in enabled_teams if _compact(team) == needle]
    if len(exact) == 1:
        return exact[0]
    contains = [
        team for team in enabled_teams
        if needle in _compact(team) or (len(needle_core) >= 2 and needle_core in _compact(team))
    ]
    if len(contains) == 1:
        return contains[0]
    return ''


def _match_team_in_text(text: str, enabled_teams: tuple[str, ...] | list[str]) -> tuple[str, str]:
    compact_text = _compact(text)
    if not compact_text or not enabled_teams:
        return '', text
    for team in sorted(enabled_teams, key=len, reverse=True):
        pattern = re.escape(team)
        if re.search(pattern, text, re.I):
            return team, re.sub(pattern, ' ', text, count=1, flags=re.I)
    shorthand = re.search(r'([\u4e00-\u9fffA-Za-z0-9]{2,20})团队', text)
    if shorthand:
        token = _compact(shorthand.group(1))
        if token and token not in ('教师', '所属', '所属教师', '哪些', '什么', '哪个'):
            matches = [team for team in enabled_teams if token in _compact(team)]
            if len(matches) == 1:
                return matches[0], text[:shorthand.start()] + ' ' + text[shorthand.end():]
    return '', text


def parse_directory_rule(text: str, enabled_teams: tuple[str, ...] | list[str] = ()) -> dict[str, str]:
    """Extract structured directory filters from natural Chinese text without an LLM."""
    result = {'query': '', 'surname': '', 'gender': '', 'teacher_team': '', 'person_type': ''}
    working = (text or '').strip()
    if not working:
        return result

    team, working = _match_team_in_text(working, enabled_teams)
    if team:
        result['teacher_team'] = team

    if re.search(r'女(?:性|生|老师|教授|副教授|讲师|教师|博士|同学)?', working):
        result['gender'] = '女'
        working = re.sub(r'女(?=性|生|老师|教授|副教授|讲师|教师|博士|同学)', '', working)
        working = re.sub(r'女性|女生', ' ', working)
    elif re.search(r'男(?:性|生|老师|教授|副教授|讲师|教师|博士|同学)?', working):
        result['gender'] = '男'
        working = re.sub(r'男(?=性|生|老师|教授|副教授|讲师|教师|博士|同学)', '', working)
        working = re.sub(r'男性|男生', ' ', working)
    elif '不愿透露' in working:
        result['gender'] = '不愿透露'
        working = working.replace('不愿透露', ' ')

    has_teacher_word = bool(re.search(r'老师|教师|教授|副教授|讲师|导师|研究员|副研究员', working))
    has_student_word = bool(re.search(r'学生|同学|本科生|硕士生|研究生', working))
    if has_teacher_word or team:
        result['person_type'] = 'teacher'
    elif has_student_word:
        result['person_type'] = 'student'

    surname_match = _SURNAME_CLAUSE_RE.search(working)
    if surname_match:
        result['surname'] = surname_match.group(1)
        working = working[:surname_match.start()] + ' ' + working[surname_match.end():]

    leftover = re.sub(
        r'请问|请帮我|麻烦|帮我|我想找|想找|寻找|查一下|找一下|查找|搜索|检索|查看|查询|有没有叫|有没有|有哪些|有哪几位|哪几位|哪位|都有谁|哪些|所有|全部|公开|平台|分身目录|分身列表|列表|目录|列出|名单|研究|方向的|方向|的|啊|呢|吗|吧|叫',
        ' ',
        working,
    )
    cleaned = strip_search_affixes(leftover)
    if not cleaned or _BROWSE_ONLY_RE.fullmatch(working) or _BROWSE_ONLY_RE.fullmatch(cleaned):
        return result

    if not result['surname'] and (has_teacher_word or has_student_word):
        if cleaned in COMPOUND_SURNAMES or (len(cleaned) == 1 and re.fullmatch(r'[\u4e00-\u9fff]', cleaned)):
            result['surname'] = cleaned
            return result

    if re.fullmatch(r'(?:公开)?(?:分身|老师|教师|学生|同学)?', cleaned):
        return result
    if cleaned not in ('的', '了', '中', '里', '内', '有', '在'):
        result['query'] = cleaned[:200]
    return result


def _levenshtein(left: str, right: str) -> int:
    if left == right:
        return 0
    if abs(len(left) - len(right)) > 1:
        return 2
    if len(left) > len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for i, ch_l in enumerate(left, 1):
        current = [i]
        row_min = i
        for j, ch_r in enumerate(right, 1):
            cost = 0 if ch_l == ch_r else 1
            val = min(current[j - 1] + 1, previous[j] + 1, previous[j - 1] + cost)
            current.append(val)
            if val < row_min:
                row_min = val
        if row_min > 1:
            return 2
        previous = current
    return previous[-1]


def _common_prefix_len(left: str, right: str) -> int:
    count = 0
    for a, b in zip(left, right):
        if a != b:
            break
        count += 1
    return count


def _tokens_match(tokens: list[str], haystack: str) -> bool:
    return bool(tokens) and all(token in haystack for token in tokens)


def _passes_hard_filters(row: dict, query: AvatarDirectoryQuery, resolved_team: str, exclude_aic: str) -> bool:
    if exclude_aic and row.get('aic') == exclude_aic:
        return False
    effective_person = query.person_type or ('teacher' if query.teacher_team else '')
    if effective_person and (row.get('person_type') or '') != effective_person:
        return False
    if query.gender and (row.get('gender') or '') != query.gender:
        return False
    if query.teacher_team:
        row_team = row.get('teacher_team') or ''
        if not row_team:
            return False
        if resolved_team:
            if _compact(row_team) != _compact(resolved_team):
                return False
        elif _compact(query.teacher_team) not in _compact(row_team):
            return False
    if query.surname:
        wanted = normalize_text(query.surname)
        name_surname = extract_surname(row.get('name'))
        preferred = normalize_text(row.get('preferred_name'))
        if name_surname != wanted and not (preferred and extract_surname(preferred) == wanted):
            return False
    return True


def _score_exact_or_token(row: dict, raw_q: str, clean_q: str, raw_tokens: list[str], clean_tokens: list[str]) -> int:
    aic = normalize_text(row.get('aic'))
    name = normalize_text(row.get('name'))
    preferred = normalize_text(row.get('preferred_name'))
    avatar_name = normalize_text(row.get('avatar_name'))
    stripped_avatar = normalize_text(strip_search_affixes(avatar_name))
    names = [val for val in (name, preferred, avatar_name, stripped_avatar) if val]
    if raw_q == aic or clean_q == aic:
        return 100
    if any(clean_q == val or raw_q == val for val in names):
        return 90
    if any(val.startswith(clean_q) or val.startswith(raw_q) for val in names):
        return 80
    if any(clean_q in val or raw_q in val for val in names) or (len(clean_q) >= 3 and clean_q in aic):
        return 70
    haystack = ' '.join(
        normalize_text(row.get(field))
        for field in ('name', 'preferred_name', 'avatar_name', 'aic', 'teacher_team', 'organization', 'specialty', 'bio')
    )
    if _tokens_match(clean_tokens, haystack) or _tokens_match(raw_tokens, haystack):
        return 60
    return 0


def _pinyin_key(value: str) -> str:
    if not value:
        return ''
    if value.isascii():
        return value
    from pypinyin import lazy_pinyin
    return ''.join(lazy_pinyin(value)).casefold()


def _fuzzy_score(row: dict, compact_q: str, query_pinyin: str) -> tuple[int, int, int] | None:
    candidates = [
        _compact(row.get('name')),
        _compact(row.get('preferred_name')),
        _compact(strip_search_affixes(row.get('avatar_name'))),
    ]
    best = None
    for candidate in candidates:
        if not candidate:
            continue
        if query_pinyin and _pinyin_key(candidate) == query_pinyin:
            rank = (0, _levenshtein(compact_q, candidate), -_common_prefix_len(compact_q, candidate))
        else:
            dist = _levenshtein(compact_q, candidate)
            if dist > 1:
                continue
            rank = (1, dist, -_common_prefix_len(compact_q, candidate))
        if best is None or rank < best:
            best = rank
    return best


def match_directory(
    rows: list[dict],
    query: AvatarDirectoryQuery,
    *,
    enabled_teams: tuple[str, ...] | list[str] = (),
    exclude_aic: str = '',
) -> DirectoryMatch:
    resolved_team = resolve_team_filter(query.teacher_team, enabled_teams)
    filtered = [row for row in rows if _passes_hard_filters(row, query, resolved_team, exclude_aic)]
    raw_q = normalize_text(query.query)
    clean_q = normalize_text(strip_search_affixes(query.query)) or raw_q
    compact_q = _compact(clean_q)
    raw_tokens = [tok for tok in raw_q.split() if tok]
    clean_tokens = [tok for tok in clean_q.split() if tok]

    fuzzy = False
    ranked: list[tuple[tuple, dict]] = []
    if not raw_q:
        for row in filtered:
            ranked.append(((0, normalize_text(row.get('name')), normalize_text(row.get('aic'))), {**row, 'match_kind': 'exact'}))
    else:
        for row in filtered:
            score = _score_exact_or_token(row, raw_q, clean_q, raw_tokens, clean_tokens)
            if score > 0:
                ranked.append(((-score, normalize_text(row.get('name')), normalize_text(row.get('aic'))), {**row, 'match_kind': 'exact'}))
        if not ranked and 2 <= len(compact_q) <= 8:
            query_pinyin = _pinyin_key(compact_q)
            for row in filtered:
                fscore = _fuzzy_score(row, compact_q, query_pinyin)
                if fscore is not None:
                    ranked.append(((fscore[0], fscore[1], fscore[2], normalize_text(row.get('name')), normalize_text(row.get('aic'))), {**row, 'match_kind': 'fuzzy'}))
            if any(entry[0][0] == 0 for entry in ranked):
                ranked = [entry for entry in ranked if entry[0][0] == 0]
            fuzzy = bool(ranked)

    ranked.sort(key=lambda pair: pair[0])
    matched = [pair[1] for pair in ranked]
    total = len(matched)
    offset = 0 if total == 0 else min(query.offset, ((total - 1) // query.limit) * query.limit)
    page = matched[offset:offset + query.limit]
    return DirectoryMatch(items=page, total=total, offset=offset, limit=query.limit, fuzzy=fuzzy, resolved_team=resolved_team)


def present_directory_result(item: dict) -> dict:
    output = {}
    for key in _DISPLAY_FIELDS:
        value = item.get(key)
        if value is None or value == '':
            continue
        if isinstance(value, str) and key in _TRUNCATED_FIELDS:
            value = value[:500]
        output[key] = value
    return output


def applied_filters(query: AvatarDirectoryQuery, resolved_team: str = '') -> dict[str, str]:
    result: dict[str, str] = {}
    if query.query:
        result['query'] = query.query
    if query.surname:
        result['surname'] = query.surname
    if query.gender:
        result['gender'] = query.gender
    team = resolved_team or query.teacher_team
    if team:
        result['teacher_team'] = team
    if query.person_type:
        result['person_type'] = query.person_type
    return result


def format_directory_data(
    page_items: list[dict],
    total: int,
    query: AvatarDirectoryQuery,
    *,
    offset: int = 0,
    resolved_team: str = '',
) -> dict:
    return {
        'count': len(page_items),
        'total': total,
        'has_more': total > offset + len(page_items),
        'applied_filters': applied_filters(query, resolved_team),
    }


def _describe_filters(query: AvatarDirectoryQuery, resolved_team: str = '') -> str:
    parts = []
    if query.surname:
        parts.append(f'姓{query.surname}')
    if query.gender:
        gender_label = {'男': '男性', '女': '女性'}.get(query.gender, f'性别：{query.gender}')
        parts.append(gender_label)
    team = resolved_team or query.teacher_team
    if team:
        parts.append(f'所属教师团队：{team}')
    if query.person_type:
        parts.append('教师' if query.person_type == 'teacher' else '学生')
    if query.query:
        parts.append(f'关键词“{query.query}”')
    return '、'.join(parts)


def _describe_item(item: dict) -> str:
    name = item.get('name') or item.get('avatar_name') or '未命名分身'
    details = []
    avatar_name = item.get('avatar_name')
    if avatar_name and avatar_name != name:
        details.append(f'分身名：{avatar_name}')
    if item.get('teacher_team'):
        details.append(item['teacher_team'])
    if item.get('organization'):
        details.append(item['organization'])
    if item.get('specialty'):
        details.append(f'研究方向为{item["specialty"][:80]}')
    if item.get('aic'):
        details.append(f'AIC：{item["aic"]}')
    return f'{name}（{"，".join(details)}）' if details else name


def format_directory_reply(
    items: list[dict],
    total: int,
    query: AvatarDirectoryQuery,
    *,
    offset: int = 0,
    limit: int = 10,
    resolved_team: str = '',
    fuzzy: bool = False,
) -> str:
    filter_text = _describe_filters(query, resolved_team)
    if not items or total == 0:
        lead = f'目前没有找到符合“{filter_text}”条件的公开分身。' if filter_text else '目前平台还没有已上线的公开分身。'
        if query.gender or query.teacher_team:
            lead += '注：部分老师可能未公开性别或所属团队，你可以尝试只按姓氏、姓名或研究方向重新查询。'
        elif filter_text:
            lead += '你可以尝试换用更简短的姓名、研究方向或机构关键词重新查询。'
        return lead

    described = '；'.join(f'{idx}. {_describe_item(item)}' for idx, item in enumerate(items, start=offset + 1))
    if fuzzy:
        keyword = query.query or filter_text
        lead = f'暂时没有找到完全名为“{keyword}”的公开分身，不过找到 {total} 位名称相近的公开分身：{described}。请确认是否是你要找的对象。'
    elif total == 1 and offset == 0:
        prefix = f'根据你的筛选条件（{filter_text}），找到 1 位公开分身：' if filter_text else '目前找到 1 位公开分身：'
        lead = f'{prefix}{_describe_item(items[0])}。如需进一步了解或切换对话，可以告诉我具体需求。'
    else:
        prefix = f'根据你的筛选条件（{filter_text}），共找到 {total} 位公开分身：' if filter_text else f'平台目前共找到 {total} 位公开分身：'
        lead = f'{prefix}{described}。'
        if total > offset + len(items):
            lead += f'当前展示第 {offset + 1} 至 {offset + len(items)} 位（共找到 {total} 位），可以补充姓氏、团队或研究方向缩小范围，或继续翻页查看。'
        else:
            lead += '如需直接对话或进一步筛选，可以告诉我具体姓名或研究方向。'
    return lead
