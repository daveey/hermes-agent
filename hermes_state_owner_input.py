"""Read-only input attestation for an already authenticated native execution.

The admission, not a worker's transcript write or an is_bot flag, proves who
submitted the action. Observation runs inside the fresh lease read transaction.
"""
import json


def current(session_id):
    """Fresh local in-process admission observation; background work has no custody."""
    from gateway.session_ingress import owner_input_admission
    context = owner_input_admission.get()
    if context is None:
        return None
    authority, ref, admission_id = context
    if authority.physical_target(ref) != session_id:
        return None
    with authority.db._read_ctx() as conn:
        from hermes_state_runtime import _epoch
        _epoch(conn, authority.epoch)
        admission = conn.execute('SELECT a.* FROM session_admissions a JOIN sessions s '
            'ON s.id=a.target_session_id WHERE a.admission_id=? AND a.status=\'started\' '
            'AND a.generation=s.runtime_generation AND a.owner_epoch=?', (admission_id, authority.epoch)).fetchone()
        return observe(conn, session_id, admission)


def directive(admission):
    """An authenticated viewer's unmodified interactive input, never a producer envelope."""
    from gateway.session_operator import is_viewer_input
    if admission is None:
        return None
    payload = (admission['payload'] if isinstance(admission, dict) and 'payload' in admission
               else json.loads(admission['payload_json']))
    if (not is_viewer_input({'request_id': admission['request_id'], 'payload': payload})
            or payload.get('finite') or payload.get('unattended')
            or payload.get('display_v1') or payload.get('cli_turn_v1', {}).get('turn_author')
            or not isinstance(payload.get('text'), str)
            or payload['text'].lstrip().startswith('[Message from another Hermes session')):
        return None
    return payload['text']


def observe(conn, session_id, admission):
    """Newest durable input of one started viewer admission, or no authority."""
    text = directive(admission)
    if text is None:
        return None
    # A newer accepted input revokes the old directive even before it runs.
    if conn.execute("SELECT 1 FROM session_admissions WHERE target_session_id=? AND seq>? "
                    "AND status IN ('queued','started','unknown') LIMIT 1",
                    (admission['target_session_id'], admission['seq'])).fetchone():
        return None
    row = conn.execute("SELECT id,timestamp,message_uid,content,display_kind FROM messages "
                       "WHERE session_id=? AND role='user' AND COALESCE(_compressed_summary,0)=0 "
                       "ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
    if row is None or row['display_kind'] or row['content'] != text or not row['message_uid']:
        return None
    return {'message_id': row['id'], 'at': row['timestamp'], 'message_uid': row['message_uid'],
            'directive': row['content']}
