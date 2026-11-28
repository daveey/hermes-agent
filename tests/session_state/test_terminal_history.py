"""Completed history is collected without changing v1 active obligations. [daveey]"""
import pytest

from hermes_cli import kanban_db as kb, kanban_session_activity as activity
from hermes_session_state_collect import collect


@pytest.mark.parametrize('status', ['done', 'archived'])
def test_terminal_linked_history_and_foreign_exclusion(db, board, store, status):
    own = kb.create_task(board, title='Own history', assignee='worker', session_id='chat')
    other = kb.create_task(board, title='Other chat', assignee='worker', session_id='another')
    board.execute('UPDATE tasks SET status=? WHERE id IN (?,?)', (status, own, other))
    board.commit()
    inputs = collect(db, 'chat')
    assert inputs['parts']['card_rows'] == []
    assert set(inputs['dependency_graph']['rows']) == {'default/' + own}
    state = store.recompute('chat')
    assert [r['id'] for r in state['sections']['done']] == [own]
    assert state['cards']['default/' + own]['red'] is False
    assert store.get('chat') == state
    assert store.recompute('chat')['rev'] == state['rev']


def test_history_read_failure_withdraws_completion_then_recovers(db, board, store, monkeypatch):
    db.append_message('chat', role='user', content='Finish work')
    db.append_message('chat', role='assistant', content='Finished and verified')
    tid = kb.create_task(board, title='Completed', assignee='worker', session_id='chat')
    board.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    board.commit()
    original = activity.session_outcome_tasks

    def unavailable(ids, statuses, **kwargs):
        if statuses == ('done', 'archived'):
            raise OSError('history unavailable')
        return original(ids, statuses, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(activity, 'session_outcome_tasks', unavailable)
        unknown = store.recompute('chat')
    assert unknown['sources']['card_history']['coverage'] == 'unknown'
    assert unknown['header']['status'] == 'unknown'
    recovered = store.recompute('chat')
    assert 'card_history' not in recovered['sources']
    assert recovered['header']['status'] == 'done'
    assert recovered['rev'] > unknown['rev']
    assert recovered['cards']['default/' + tid]['section'] == 'done'
