"""Typed projections accept deterministic notes, never potentially model-turn work."""
import json
from types import SimpleNamespace

import pytest

from gateway.session_local_recovery import require_local_note_head
from persistence.core.errors import AuthorityRefusal


@pytest.mark.parametrize('producer', ['cron', 'plugin-card', 'completion', 'async_delegation', 'watch_match', 'watch_disabled'])
@pytest.mark.parametrize('flag', [None, 'wakes_parent', 'resumes_parent', 'reasoning', 'workspace'])
def test_typed_head_is_always_note(producer, flag):
    descriptor = {'identity': json.dumps([producer, 'fixture'])}
    if flag in ('wakes_parent', 'resumes_parent'):
        descriptor[flag] = True
    row = {'payload': {'local_automation_v1': descriptor}}
    live = SimpleNamespace(relational_typed=True, subscribers={'viewer': object()},
        pending_reasoning='high' if flag == 'reasoning' else None,
        pending_workspace='/workspace' if flag == 'workspace' else None)
    if producer in ('cron', 'plugin-card') and flag is None:
        assert require_local_note_head(live, row) is True
    else:
        with pytest.raises(AuthorityRefusal):
            require_local_note_head(live, row)
