"""Account-scoped model metering for asynchronous callers."""
from avatar.contracts.db import AccountScope
from avatar.core.db import dump, now
from avatar.models.repository import add_usage


_UNSPECIFIED = object()


def insert_usage(db, owner, provider, model, usage, stamp, *, purpose='answer', caller_id=None,
                 caller_user_id=_UNSPECIFIED, conversation_id=None):
    local_caller = (owner if caller_id == owner else None) if caller_user_id is _UNSPECIFIED else caller_user_id
    add_usage(db, owner, provider, model, usage, stamp, purpose, caller_id, local_caller, conversation_id)


def record_usage(database, owner, config, usage, purpose):
    with database.write(AccountScope(owner)) as db:
        insert_usage(db, owner, config['provider'], config['model'], dump(usage), now(), purpose=purpose, caller_id=owner)
