"""Match explicit Codex question receipts without retaining answers."""
import json
from .witness import identifier

QUESTION='request_user_input_async'
OPEN='<send_user_message_question_reply>'
CLOSE='</send_user_message_question_reply>'


def reply_ids(payload):
    """A regular user message, even one quoting a question, is not a receipt."""
    if payload.get('type')!='message' or payload.get('role')!='user':return ()
    content=payload.get('content')
    if not isinstance(content,list) or len(content)!=1:return ()
    block=content[0]
    if not isinstance(block,dict) or block.get('type')!='input_text':return ()
    text=block.get('text')
    if not isinstance(text,str) or len(text)>65536:return ()
    text=text.strip()
    if not (text.startswith(OPEN) and text.endswith(CLOSE)):return ()
    try:
        replies=json.loads(text[len(OPEN):-len(CLOSE)])
        if not isinstance(replies,list):return ()
        ids=set()
        for row in replies:
            if not isinstance(row,dict) or 'answer' not in row:return ()
            key=json.loads(row['questionItemId'])
            if not isinstance(key,list) or len(key)!=3:return ()
            name,cid,index=key
            if name!=QUESTION or not identifier(cid) or type(index)!=int or index<0:return ()
            ids.add(cid)
        return tuple(sorted(ids))
    except (TypeError,ValueError,KeyError,RecursionError):
        return ()


def timing_scope(payload):
    """Reconcile explicit hints from a tool, result or receipt. Conflicts veto a match."""
    meta=payload.get('internal_chat_message_metadata_passthrough') or {}
    if not isinstance(meta,dict):return None
    turns=[v for v in (payload.get('turn_id'),payload.get('turnId'),meta.get('turn_id'),meta.get('turnId')) if v is not None]
    threads=[v for v in (payload.get('thread_id'),payload.get('threadId'),meta.get('thread_id'),meta.get('threadId')) if v is not None]
    for values in (turns,threads):
        if any(not identifier(v) or v!=values[0] for v in values):return None
    return {'turn_id':turns[0] if turns else None,'thread_id':threads[0] if threads else None}


def receipt(payload):
    """Project only the matching IDs, dropping the raw user message at parse time."""
    ids=reply_ids(payload)
    if not ids:return None
    scope=timing_scope(payload)
    return {**scope,'type':'question_reply','ids':ids} if scope is not None else None


def in_turn(meta,tid,turn):
    return bool(meta and tid and turn and meta.get('thread_id') in (None,tid)
                and meta.get('turn_id') in (None,turn))


def remember_reply(db,tid,turn,cid,at):
    """Same chat, turn and successful tool pairing only. Earliest valid reply wins."""
    if not tid or not turn or not identifier(cid) or at is None:return False
    return bool(db.execute("""INSERT INTO question_replies(thread_id,turn_id,call_id,replied_at)
        SELECT c.thread_id,c.turn_id,c.call_id,? FROM tool_calls c
        JOIN turns t ON t.thread_id=c.thread_id AND t.id=c.turn_id
        WHERE c.thread_id=? AND c.turn_id=? AND c.call_id=? AND c.tool_name=? AND c.conflict=0
          AND c.started_at>=t.started_at AND c.completed_at>=c.started_at AND ? > c.completed_at
          AND (t.completed_at IS NULL OR ? <= t.completed_at)
        ON CONFLICT(thread_id,turn_id,call_id) DO UPDATE SET replied_at=excluded.replied_at
        WHERE excluded.replied_at<question_replies.replied_at""",
        (at,tid,turn,cid,QUESTION,at,at)).rowcount)
