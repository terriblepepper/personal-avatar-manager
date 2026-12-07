"""Protocol policies for running a temporary conversation."""
from avatar.protocols.tasks.guest_maintenance import guest_cutoff
from avatar.protocols.tasks.store import ManagementTaskError


def _guest_expired():
    return ManagementTaskError(-32001, '访客会话已过期，请使用新会话')


async def answer_temporary(execution, chat, files, target, context, session, **options):
    return await execution.run_temporary_turn(
        chat, files, target, context, session, guest_cutoff=guest_cutoff,
        guest_expired=_guest_expired, **options,
    )
