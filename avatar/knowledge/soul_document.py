"""Fields and public projection of a saved Soul document."""
import json
from datetime import UTC, datetime

from avatar.knowledge.repository import approved_style_row

FIELDS = ('voice','personality','expression','appearance','boundaries','examples','uncertainties')
LABELS = {'voice':'语气与声音表达','personality':'互动风格','expression':'措辞与表达习惯',
          'appearance':'形象呈现偏好','boundaries':'表达边界','examples':'表达示例','uncertainties':'待确认事项'}


def utc_stamp(value):
    return value.astimezone(UTC).isoformat() if isinstance(value, datetime) else value


def matches_revision(current, revision):
    if current == revision:
        return True
    try:
        current = datetime.fromisoformat(current) if isinstance(current,str) else current
        expected = datetime.fromisoformat(revision) if isinstance(revision,str) else revision
    except (TypeError, ValueError):
        return False
    return current == expected


def decode_build(row):
    value={key:utc_stamp(value) for key,value in dict(row).items()}
    for key in ('asset_ids','profile_snapshot','notes','document','interview','observations','asset_captions','question_plan','interview_observations','bank_answers','memory_tree','chat_samples'):value[key]=json.loads(value[key])
    return value


def approved_style(db, user_id, *, build_id=None):
    row = approved_style_row(db,user_id,build_id)
    return row['style'] if row is not None else None
