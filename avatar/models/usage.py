"""Account-scoped model metering for asynchronous callers."""
from avatar.core.db import dump, now


def insert_usage(db, owner, provider, model, usage, stamp, *, purpose='answer', caller_id=None, conversation_id=None):
    db.raw.execute("""INSERT INTO model_calls(user_id,provider,model,usage,created_at,purpose,caller_id,conversation_id)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (owner, provider, model, usage, stamp, purpose, caller_id, conversation_id))


def record_usage(database, owner, config, usage, purpose):
    with database.connect(write=True, account_scope=owner) as db:
        insert_usage(db, owner, config['provider'], config['model'], dump(usage), now(), purpose=purpose, caller_id=owner)
