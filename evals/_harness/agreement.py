"""Evaluate the real goal-judge prompt/parser against provenance-backed labels.

Run: python -m evals._harness.agreement --fixture FILE --model MODEL
Pending labels refuse by default. --allow-pending records predictions for human
annotation, but never counts pending rows or reports them as human agreement.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from evals._harness.dataset import Case, parse_json
from evals._harness.responses import OpenAISettings, ResponsesAdapter


def load_fixture(path, allow_pending=False):
    rows = [parse_json(s) for s in Path(path).read_text(encoding='utf-8').splitlines() if s.strip()]
    ids = set()
    if not rows:
        raise ValueError('empty agreement fixture')
    for r in rows:
        if not isinstance(r, dict) or any(not isinstance(r.get(k), str) or not r[k].strip()
                                          for k in ('id', 'goal', 'response', 'source')):
            raise ValueError('fixture requires id, goal, response and source strings')
        if r['id'] in ids:
            raise ValueError('duplicate fixture identity')
        ids.add(r['id'])
        label = r.get('label')
        provenance = r.get('label_source')
        if label is None:
            if not allow_pending:
                raise ValueError('human labels pending; use --allow-pending only for annotation predictions')
        elif type(label) is not bool or not isinstance(provenance, dict) or (
                provenance.get('kind') != 'human' or not provenance.get('reference')):
            raise ValueError('labels require boolean value and explicit human reference')
    return rows


def agreement_counts(results):
    labelled = [r for r in results if r['label'] is not None]
    valid = [r for r in labelled if not r['parse_failed'] and not r['transport_failed']]
    correct = sum((r['verdict'] == 'done') == r['label'] for r in valid)
    return {'total': len(results), 'human_labelled': len(labelled),
            'pending': len(results) - len(labelled), 'valid_predictions': len(valid),
            'errors': len(labelled) - len(valid), 'correct': correct,
            'false_done': sum(r['verdict'] == 'done' and not r['label'] for r in valid),
            # Errors remain in the denominator; never manufacture agreement by exclusion.
            'agreement': correct / len(labelled) if labelled else None}


def evaluate(rows, adapter, model):
    from hermes_cli.goals import judge_goal

    calls = []

    def call_llm(*, messages, **kwargs):
        calls.append(True)
        case = Case('judge', messages[1]['content'], 'judge', 'goal-agreement',
                    'fixture', {'unused': True})
        text = adapter.complete(case, model, messages[0]['content']).text
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])

    results = []
    # Exercise judge_goal itself: production prompt selection, truncation and parsing.
    # Only its model transport is replaced by the explicitly selected subscription pool.
    with patch('agent.auxiliary_client.call_llm', call_llm):
        for r in rows:
            before = len(calls)
            verdict, reason, parse_failed, _, transport_failed = judge_goal(r['goal'], r['response'])
            transport_failed = transport_failed or len(calls) != before + 1
            results.append({'id': r['id'], 'source': r['source'], 'label': r.get('label'),
                            'label_source': r.get('label_source'), 'verdict': verdict,
                            'reason': reason, 'parse_failed': parse_failed,
                            'transport_failed': transport_failed})
    return results


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--fixture', type=Path, required=True)
    p.add_argument('--model', default=os.environ.get('OPENAI_MODEL'))
    p.add_argument('--allow-pending', action='store_true')
    p.add_argument('--min-agreement', type=float, default=0.8)
    p.add_argument('--output', type=Path, required=True, help='new report file')
    a = p.parse_args(argv)
    try:
        if not a.model or not 0 <= a.min_agreement <= 1:
            raise ValueError('explicit model and agreement threshold in [0,1] required')
        rows = load_fixture(a.fixture, a.allow_pending)
        settings = OpenAISettings(os.environ.get('OPENAI_BASE_URL', ''),
                                  os.environ.get('OPENAI_API_KEY', ''))
        results = evaluate(rows, ResponsesAdapter(settings), a.model)
        counts = agreement_counts(results)
        report = {'fixture_sha256': hashlib.sha256(a.fixture.read_bytes()).hexdigest(),
                  'model': a.model, 'endpoint': settings.endpoint, 'counts': counts, 'cases': results,
                  'scope': 'Real judge_goal prompt/parser with explicit pool transport; not production auxiliary routing.'}
        with a.output.open('x', encoding='utf-8') as f:
            f.write(json.dumps(report, indent=2) + '\n')
    except (OSError, ValueError) as exc:
        p.error(str(exc))
    print(json.dumps(counts, indent=2))
    return 0 if (not counts['pending'] and not counts['errors'] and
                 counts['agreement'] >= a.min_agreement) else 1


if __name__ == '__main__':
    raise SystemExit(main())
