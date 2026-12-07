"""Batch the full paired-session list while preserving the detail API projection."""
import json
from collections import defaultdict

from avatar.conversation.collaboration import session_repository as store
from avatar.conversation.collaboration.transport import current_protocol


def full_page(service, db, user, ids):
    if not ids:
        return []
    owner = user['id']
    pairs = store.full_pairs(db, owner, ids)
    messages = store.full_messages(db, owner, ids)
    tasks = store.full_tasks(db, owner, ids, {r['dialogue_id'] for r in messages})
    views = {item['id']:item for item in service.views(db,tasks,user)}
    lists, tails, message_tasks = defaultdict(list), defaultdict(list), defaultdict(dict)
    chats, totals = {}, {}
    for row in tasks:
        sid = row['session_id']
        if row['rank'] is not None:
            totals[sid] = row['total']
            if row['rank'] <= 10:
                lists[sid].append(views[row['id']])
        if row['latest_chat']:
            chats[sid] = views[row['id']]
    for message in service.project_messages(db,messages,user,set()):
        task = views[message['dialogue_id']]
        sid = task['session_id']
        tails[sid].append(message)
        message_tasks[sid][task['id']] = task
    result = []
    acps = getattr(service.transport(),'acps',None)
    for pair in pairs:
        sid = pair['id']
        protocol = current_protocol(pair['own_aic'],pair['aic'],ready=bool(acps and acps.ready(owner,pair['peer']))) if pair['own_aic'] else ''
        result.append({
            'session_id':sid,'id':sid,'viewer_user_id':owner,'accepted':bool(pair['accepted']),'can_accept':False,
            'auto_accept':pair['auto_accept'],'auto_accept_available':pair['has_task'],'current_transport_mode':protocol,
            'embedding_status':{'configured':pair['own_embedded'],'peerConfigured':pair['embedded']},
            'resource_conversation_id':pair['workspace'],'settings_conversation_id':pair['settings'],
            'peer_aic':pair['aic'],'peer_name':json.loads(pair['profile']).get('avatar_name','分身'),
            'messages':tails[sid],'has_more':len(tails[sid])==10,'chat':chats.get(sid),
            'message_tasks':list(message_tasks[sid].values()),'tasks':lists[sid],'task_total':totals.get(sid,0),
            'summary_through':pair['summary_through'] if pair['summary_through']>pair['cleared_through'] else 0,
        })
    return result
