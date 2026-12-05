"""Independently read BB evidence before any canonical write reservation.

Board authenticates gateways, NOT profiles. The configured source profile pins
only the proof destination endpoint; B's installed producer owns native enrollment
and explicit person/node ownership. A scheduling client's booleans prove nothing.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from uuid import UUID

from hermes_cli.aurora_bb_binding.records import Records, name
from hermes_cli.aurora_bb_binding.runtime import checked_binding, configured_source
from hermes_cli.profiles import get_active_profile_name


@dataclass(frozen=True)
class Verified:
    """Detached correlation, not write authority; never carries private actor data."""

    choice_request_id: str
    proof_request_id: str
    args_json: str
    scope_json: str
    task: str


def require(ok):
    if not ok:
        # Malformed/missing/terminal courier evidence is UNKNOWN, not owner refusal.
        raise OSError('bb_choice_evidence_unavailable')


def canonical(value):
    text = json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    text.encode('utf-8')
    return text


def exact(value, fields):
    require(type(value) is dict and set(value) == set(fields.split()))
    return value


def request_id(value):
    require(type(value) is str and re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,199}', value) is not None)
    return value


def uuid4(value):
    require(type(value) is str)
    parsed = UUID(value)
    require(str(parsed) == value and parsed.version == 4)


def read(records, identity):
    # Detach the returned mapping so no later reader can mutate earlier evidence.
    record = json.loads(canonical(records.read(request_id(identity))))
    exact(record, 'id from to_gw coll key action args base_version state claims result created_at done_at')
    require(record['id'] == identity and record['base_version'] is None)
    for key in ('claims', 'created_at'):
        require(type(record[key]) is int and record[key] >= 0)
    return record


def route(record, sender, destination, key, action):
    require(record['from'] == 'gw:' + sender and record['to_gw'] == destination
            and record['coll'] == 'tasks' and record['key'] == key and record['action'] == action)


def done(record):
    require(record['state'] == 'done' and type(record['done_at']) is int and record['done_at'] >= 0)


def verify(choice_request_id, proof_request_id):
    """IDs ONLY; authenticated Records reads every record. No write, transport send or config mutation.

    Only a first application is qualified here. Terminal originals must instead
    read their already committed exact canonical receipt; absence stays unknown.
    Waiting progress results are diagnostic and deliberately ignored.
    """
    request_id(choice_request_id)
    request_id(proof_request_id)
    require(choice_request_id != proof_request_id)
    source, records, profile = configured_source(), Records(), get_active_profile_name()
    require(name(records.gateway) and name(profile) and profile != 'custom')
    choice = read(records, choice_request_id)
    args = exact(choice['args'], 'version operation_id response_ref binding_request_id binding choice')
    require(type(args['version']) is int and args['version'] == 1)
    uuid4(args['operation_id'])
    uuid4(args['response_ref'])
    binding_id = request_id(args['binding_request_id'])
    require(binding_id not in (choice_request_id, proof_request_id))
    binding = args['binding']
    require(type(binding) is dict)
    scope = dict(gateway=records.gateway, profile=profile, board=binding.get('board'))
    require(name(scope['board']))
    task = binding.get('task')
    require(type(task) is str and re.fullmatch(r't_[A-Za-z0-9_-]{1,100}', task) is not None)
    checked_binding(dict(binding=binding), scope, task)
    for pair in binding['choices']:
        require(len(pair['label']) <= 60 and len(pair['value']) <= 120)
    pair = exact(args['choice'], 'label value')
    require(any(canonical(pair) == canonical(item) for item in binding['choices']))
    owner_key = '/'.join((profile, scope['board'], task))
    route(choice, source['gateway'], records.gateway, owner_key, 'bb-owner-choice')
    require(choice['state'] in ('leased', 'waiting') and choice['done_at'] is None)
    original_binding = read(records, binding_id)
    route(original_binding, source['gateway'], records.gateway, owner_key, 'bb-owner-binding')
    require(original_binding['args'] == {})
    done(original_binding)
    require(canonical(original_binding['result']) == canonical(binding))
    proof = read(records, proof_request_id)
    route(proof, records.gateway, source['gateway'], source['profile'] + '/' + args['operation_id'],
          'bb-owner-choice-proof')
    require(canonical(proof['args']) == canonical(dict(version=1, choice_request_id=choice_request_id)))
    done(proof)
    result = exact(proof['result'], 'version provenance choice_request_id operation_id response_ref '
                   'binding_request_id binding choice actor recorded')
    actor = exact(result['actor'], 'node person')
    require(name(actor['node']) and name(actor['person']))
    expected = dict(args, provenance='recorded_bb_owner_choice', choice_request_id=choice_request_id,
                    actor=actor, recorded=True)
    require(canonical(result) == canonical(expected))
    return Verified(choice_request_id, proof_request_id, canonical(args), canonical(scope), task)
