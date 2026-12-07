"""Conversation execution operations exposed to protocol adapters."""
import time

from fastapi import HTTPException

from avatar.contracts.ports import RunConflict
from avatar.conversation.loop.runtime import prepare_checkpoint, resume_safe
from avatar.conversation.loop.store import RunStore
from avatar.conversation.loop.temporary_tools import bind_temporary_tools
from avatar.conversation.loop.temporary_turn import answer_temporary
from avatar.conversation.repository import ConversationRepository
from avatar.conversation.tools.reply_artifacts import without_source_footer


class TurnExecution:
    prepare_checkpoint = staticmethod(prepare_checkpoint)
    resume_safe = staticmethod(resume_safe)
    bind_temporary_tools = staticmethod(bind_temporary_tools)
    run_temporary_turn = staticmethod(answer_temporary)
    open_run = staticmethod(RunStore)
    inspect_run = staticmethod(RunStore.inspect_in)
    archive_reader = staticmethod(RunStore.archive_reader_in)
    clear_run = staticmethod(RunStore.clear_in)
    without_source_footer = staticmethod(without_source_footer)

    @staticmethod
    def clear_conversation_lease(db, run):
        if lease := run.pop('lease', None):
            conversation_id, deadline = lease
            ConversationRepository.release_lease(db, run['owner'], conversation_id, deadline)

    @staticmethod
    def verify_conversation_lease(db, owner, lease):
        if not ConversationRepository.has_lease(db, owner, *lease):
            raise RunConflict('原任务的会话执行权已变更')

    @staticmethod
    def renew_conversation_lease(db, saved, owner, conversation_id, until):
        if conversation_id:
            if not ConversationRepository.claim_lease(db, owner, conversation_id, until, time.time()):
                raise HTTPException(409, '本会话上一条消息仍在处理，请等待完成')
        elif saved.get('lease'):
            conversation_id, previous = saved['lease']
            if not ConversationRepository.renew_lease(db, owner, conversation_id, until, previous):
                raise RunConflict('原任务的会话执行权已变更')
        if conversation_id:
            saved.update(lease=[conversation_id, until], claimed=True)
