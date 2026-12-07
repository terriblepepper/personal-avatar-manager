"""Per-account daily admission limits for public visitor conversations."""
import time
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from avatar.core.db import now
from avatar.protocols.repository import PersonalTaskRepository, save_visitor_limits, visitor_limits
from avatar.protocols.tasks.store import ManagementTaskError


DailyLimit = Annotated[int, Field(strict=True, ge=0, le=2**53-1)]


class VisitorAccessLimits(BaseModel):
    model_config = ConfigDict(extra='forbid')

    visitor_daily_limit: DailyLimit | None
    total_daily_limit: DailyLimit | None


def get_limits(db, owner):
    row = visitor_limits(db, owner)
    if row:
        return VisitorAccessLimits(**dict(row))
    return VisitorAccessLimits(visitor_daily_limit=None, total_daily_limit=None)


def save_limits(db, owner, limits):
    save_visitor_limits(db, owner, limits)


def check_quota(db, owner, visitor, day):
    limits = get_limits(db, owner)
    visitor_limit, total_limit = limits.visitor_daily_limit, limits.total_daily_limit
    if visitor_limit is None and total_limit is None:
        return
    if 0 in (visitor_limit,total_limit):
        raise ManagementTaskError(-32010, '今日公开对话额度已用完')
    usage = PersonalTaskRepository.visitor_usage(db, owner, visitor, day)
    if ((visitor_limit is not None and usage['visitor']>=visitor_limit)
            or (total_limit is not None and usage['total']>=total_limit)):
        raise ManagementTaskError(-32010, '今日公开对话额度已用完')



def charge_visitor(db, owner, aic, scope_peer, visitor, session, max_concurrent):
    timestamp = now()
    check_quota(db, owner, visitor, timestamp[:10])
    if visitor_busy(db, owner, aic, scope_peer, session, max_concurrent):
        raise ManagementTaskError(-32010, '该访客已有请求正在处理')
    PersonalTaskRepository.add_visit(db, owner, visitor, timestamp)


def visitor_busy(db, owner, aic, peer, session, max_concurrent):
    # Admission already holds the owner's PostgreSQL write lock across the check and insert.
    return PersonalTaskRepository.visitor_busy(db, owner, aic, peer, session, max_concurrent, time.time())
