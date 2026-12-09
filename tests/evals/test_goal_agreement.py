"""Human-provenance and real goal-judge boundary controls (no live inference)."""
import json
from types import SimpleNamespace

import pytest

from evals._harness import agreement


def row(label=None):
    return {'id': 'fixture-1', 'goal': 'Produce report', 'response': 'Report is ready',
            'source': 'fixture:unit', 'label': label,
            'label_source': {'kind': 'human', 'reference': 'fixture:unit-label'}}


def test_pending_refuses_before_inference(tmp_path):
    path = tmp_path / 'labels.jsonl'
    path.write_text(json.dumps(row()) + '\n')
    with pytest.raises(ValueError, match='pending'):
        agreement.load_fixture(path)
    assert agreement.load_fixture(path, True)[0]['label'] is None


@pytest.mark.parametrize('label,source', [(1, {'kind': 'human', 'reference': 'x'}),
                                        (True, {'kind': 'agent', 'reference': 'x'}),
                                        (False, {'kind': 'human'})])
def test_false_human_labels_refused(tmp_path, label, source):
    r = row(label)
    r['label_source'] = source
    path = tmp_path / 'labels.jsonl'
    path.write_text(json.dumps(r))
    with pytest.raises(ValueError, match='human reference'):
        agreement.load_fixture(path)


def test_error_denominator_and_false_done():
    def result(label, verdict, error=False):
        return {'label': label, 'verdict': verdict, 'parse_failed': error, 'transport_failed': False}
    c = agreement.agreement_counts([result(True, 'done'), result(False, 'done'),
                                    result(False, 'continue', True), result(None, 'done')])
    assert c == {'total': 4, 'human_labelled': 3, 'pending': 1, 'valid_predictions': 2,
                 'errors': 1, 'correct': 1, 'false_done': 1, 'agreement': 1 / 3}
    assert agreement.agreement_counts([result(None, 'done')])['agreement'] is None


def test_real_goal_judge_prompt_and_parser():
    from hermes_cli.goals import JUDGE_SYSTEM_PROMPT
    calls = []

    class Adapter:
        def complete(self, case, model, system):
            calls.append((case, model, system))
            return SimpleNamespace(text='{"verdict":"done","reason":"report exists"}')

    r = agreement.evaluate([row(True)], Adapter(), 'test-model')[0]
    assert len(calls) == 1
    assert calls[0][2] == JUDGE_SYSTEM_PROMPT
    assert 'Produce report' in calls[0][0].prompt
    assert 'Report is ready' in calls[0][0].prompt
    assert r['verdict'] == 'done' and not r['parse_failed'] and not r['transport_failed']


def test_transport_failure_is_not_correct_negative():
    class Adapter:
        def complete(self, *args):
            raise OSError('controlled unavailable')

    result = agreement.evaluate([row(False)], Adapter(), 'test-model')
    c = agreement.agreement_counts(result)
    assert c['errors'] == 1 and c['correct'] == 0 and c['agreement'] == 0


def test_no_call_is_not_a_correct_negative(monkeypatch):
    import hermes_cli.goals
    monkeypatch.setattr(hermes_cli.goals, 'judge_goal',
                        lambda *a: ('continue', 'import unavailable', False, None, False))
    result = agreement.evaluate([row(False)], object(), 'test-model')
    assert result[0]['transport_failed']
