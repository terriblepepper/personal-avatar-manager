"""Conversation leases and historical references to a replaced personal AIC."""
from avatar.contracts.db import StatementSpec


_OWNER_LEASE = StatementSpec('conversation.identity.owner_lease', """
    SELECT 1 FROM chat_conversations WHERE user_id=%s AND lease_until>%s LIMIT 1
""")
_IDENTITY_LEASE = StatementSpec('conversation.identity.active_lease', """
    SELECT 1 FROM chat_conversations
    WHERE (target_aic=%s OR selected_aic=%s) AND lease_until>%s LIMIT 1
""")
_CONVERSATION_OWNERS = StatementSpec('conversation.identity.referencing_conversations', """
    SELECT user_id FROM chat_conversations WHERE target_aic=%s
    UNION SELECT user_id FROM chat_conversations WHERE selected_aic=%s
    ORDER BY user_id
""")
_REMAP_CONVERSATIONS = StatementSpec('conversation.identity.remap_conversations', """
    UPDATE chat_conversations
    SET target_aic=CASE WHEN target_aic=%s THEN %s ELSE target_aic END,
        selected_aic=CASE WHEN selected_aic=%s THEN %s ELSE selected_aic END
    WHERE user_id=%s AND (target_aic=%s OR selected_aic=%s)
""")
_MESSAGE_OWNERS = StatementSpec('conversation.identity.referencing_messages', """
    SELECT DISTINCT user_id FROM chat_messages WHERE responder_aic=%s ORDER BY user_id
""")
_REMAP_MESSAGES = StatementSpec('conversation.identity.remap_messages', """
    UPDATE chat_messages SET responder_aic=%s WHERE user_id=%s AND responder_aic=%s
""")
_REMAP_OWN_AIC = StatementSpec('conversation.identity.remap_initiator', """
    UPDATE agent_dialogues SET own_aic=%s WHERE user_id=%s AND own_aic=%s
""")
_REMAP_TARGET_AIC = StatementSpec('conversation.identity.remap_peer', """
    UPDATE agent_dialogues SET target_aic=%s WHERE target_user_id=%s AND target_aic=%s
""")
_REMAP_SPEAKER_AIC = StatementSpec('conversation.identity.remap_speaker', """
    UPDATE agent_dialogue_messages SET speaker_aic=%s
    WHERE speaker_aic=%s AND (speaker_user_id=%s OR speaker_user_id IS NULL)
""")


class ConversationIdentityRepository:
    @staticmethod
    def has_conversation_lease(db, user_id, timestamp):
        return db.query_one(_OWNER_LEASE, (user_id, timestamp)) is not None

    @staticmethod
    def active_identity_conversation(db, aic, timestamp):
        return db.query_one(_IDENTITY_LEASE, (aic, aic, timestamp)) is not None

    @staticmethod
    def remap_participant_aic(db, user_id, old_aic, new_aic):
        if old_aic == new_aic:
            return
        for row in db.query_all(_CONVERSATION_OWNERS, (old_aic, old_aic)):
            db.execute(_REMAP_CONVERSATIONS,
                       (old_aic, new_aic, old_aic, new_aic, row['user_id'], old_aic, old_aic))
        for row in db.query_all(_MESSAGE_OWNERS, (old_aic,)):
            db.execute(_REMAP_MESSAGES, (new_aic, row['user_id'], old_aic))
        db.execute(_REMAP_OWN_AIC, (new_aic, user_id, old_aic))
        db.execute(_REMAP_TARGET_AIC, (new_aic, user_id, old_aic))
        db.execute(_REMAP_SPEAKER_AIC, (new_aic, old_aic, user_id))
