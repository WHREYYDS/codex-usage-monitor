"""Match a rollout's account evidence to the adjacent usage event, never to another turn."""
from .pricing import billing_record, funding
from .witness import GATEWAY_USAGE_ID


def same_scope(row,payload):
    """Explicit hints can veto a match, even for otherwise identical counters."""
    return all(not payload.get(key) or payload[key]==row.get(field)
               for field,key in (('thread_id','thread_id'),('thread_id','threadId'),
                                 ('turn_id','turn_id'),('turn_id','turnId')))


def advance_pending(state,kind,payload):
    """Expire a pending response at boundaries in both ingestion and recovery."""
    pending=state.get('billing_pending')
    if not pending:return
    # Old persisted cursors have no identity. Never upgrade them by guessing.
    if (not pending.get('thread_id') or not pending.get('turn_id')
            or kind in ('session_meta','token_usage_record')
            or kind=='event_msg' and payload.get('type') in ('task_started','task_complete','turn_aborted')
            or kind=='turn_context' and not payload.get('turn_id')
            or not same_scope(pending,payload)):
        state.pop('billing_pending')


def associate(pending, payload, at):
    mode=funding(payload.get('rate_limits'))
    if not pending or not mode or at is None:return None
    if not pending.get('thread_id') or not pending.get('turn_id') or not same_scope(pending,payload):return None
    previous=pending.get('at')
    if previous is None or not 0<=at-previous<=1:return None
    usage=(payload.get('info') or {}).get('last_token_usage') or {}
    if any(usage.get(k)!=pending.get(k) for k in ('input_tokens','cached_input_tokens','output_tokens','total_tokens')):
        return None
    return mode


def apply_evidence(db,pending,payload,at):
    mode=associate(pending,payload,at)
    if mode:billing_record(db,pending['id'],mode)


# Aliases u,w also used in wait_timing. Keep a single PK lookup for native
# responses. Legacy external witnesses use raw IDs plus thread and turn hints.
WITNESS_ON = f"""w.response_id=CASE WHEN u.kind='response' THEN u.response_id
    ELSE coalesce((SELECT response_id FROM response_witnesses
                   WHERE response_id='@usage:'||u.id),u.response_id) END
    AND CASE WHEN u.kind='response' THEN
        json_extract(w.payload,'$.source_app') IS NULL AND u.id={GATEWAY_USAGE_ID}
    ELSE json_extract(w.payload,'$.source_app') IS NOT NULL
        AND (json_extract(w.payload,'$.usage_id')=u.id OR
             (json_extract(w.payload,'$.usage_id') IS NULL
              AND json_extract(w.payload,'$.thread_id_hint')=u.thread_id
              AND json_extract(w.payload,'$.turn_id_hint')=u.turn_id)) END"""

BILLING_JOINS = f""" LEFT JOIN external_requests e ON e.request_key=(
        SELECT MIN(x.request_key) FROM external_requests x WHERE x.usage_id=u.id)
    LEFT JOIN response_witnesses w ON {WITNESS_ON}
    LEFT JOIN threads bt ON bt.id=u.thread_id
    LEFT JOIN usage_funding f ON f.usage_id=u.id
        AND NOT (f.mode='chatgpt' AND (
            coalesce(e.provider,bt.provider,'') IN ('api_key','openai_api','deepseek')
            OR coalesce(json_extract(w.payload,'$.upstream'),'') LIKE 'https://api.openai.com/%'))
    LEFT JOIN included_usage_confirmations fc ON fc.usage_id=u.id"""
