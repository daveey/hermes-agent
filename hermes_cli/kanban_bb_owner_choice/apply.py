"""ID-only bridge from independent BB proof reads to the canonical input transaction.

The installed distinct principal grants only record/receipt, never generic CP or
publication authority. A transport failure is unknown; this module never retries.
"""
from __future__ import annotations

import json

from agent.secret_scope import get_secret_str
from hermes_cli.control_plane import ControlPlaneClient
from .verify import canonical, exact, require, verify


def checked_receipt(result, args):
    """Only the persisted, exact public receipt may leave the private adapter."""
    exact(result, 'receipt')
    binding = args['binding']
    expected = {key: value for key, value in binding.items() if key not in ('version', 'choices')}
    expected.update(version=1, provenance='recorded_bb_owner_choice', operation_id=args['operation_id'],
                    choice=args['choice'], execution_started=False)
    require(canonical(result['receipt']) == canonical(expected))
    return json.loads(canonical(result['receipt']))


def apply(choice_request_id, proof_request_id):
    """Authenticate every record before sending IDs + frozen args, never caller proof.

    Terminal originals refuse in verify; receipt recovery must use its separate
    read-only endpoint. Repeating live IDs uses CP's immutable operation CAS.
    """
    evidence = verify(choice_request_id, proof_request_id)
    args = json.loads(evidence.args_json)
    token = get_secret_str('HERMES_CP_BB_OWNER_CHOICE_TOKEN')
    require(type(token) is str and bool(token.strip()))
    result = ControlPlaneClient(token=token).request('POST', '/v1/private/bb-owner-choice/record',
        body=dict(task=evidence.task, args=args, choice_request_id=evidence.choice_request_id,
                  proof_request_id=evidence.proof_request_id))
    return checked_receipt(result, args)
