"""Native-choice discovery for one validated selection; never caller proof. [daveey]

Discovery is only a lookup. The existing reserved adapter revalidates the exact
operation/current revision through the board commit. No native rows are written.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import sqlite3

from hermes_cli.kanban_selfwork_exception import Refused, TARGET, _strict
from hermes_cli.kanban_selfwork_local_source import digest, encoded
from hermes_cli import kanban_usage_native_source as native
from hermes_cli import kanban_usage_selection as selection

_DECISION_TASK = 't_01a21547847a07d1'
_BASE = dict(operation_id=selection.DECISION, task=_DECISION_TASK,
             choice_value='authorize_scoped_unknown_policy',
             fingerprint='70be2f8e27f3b0cd2c59dadb79143b81e80f7d00e547abd624472e2147f8a3b1',
             binding=dict(digest='028241dd4854d61ad93b1adb6e94a983a13173fa0060b55513b8bca227bfab50',
                          questionKey='69ddceb9a799c53d9a821c38f04ffc5df6d18844547f23ae38679329c3c41319',
                          scopeDigest='c9df1b68c9336d43af8d001884f6b25db07293f901e68c20ee1c6725632cc812'))
_CHOICES = [dict(label='Ratify this exact UNKNOWN selection', value='ratify_scoped_unknown'),
            dict(label='Keep accounting pending', value='keep_accounting_pending')]


def proposal(value):
    selected = selection.validate(value)
    return dict(version=1, authority_kind=selected['authority_kind'], request=selection.REQUEST,
                original_intent_sha256=TARGET.intent_sha256, original_rejection_sha256=TARGET.rejection_sha256,
                selected_sha256=selection.selected_digest(selected), selected=selected,
                expires_at=selection.EXPIRES, usage_remains_unknown=True,
                independent_holds_preserved=True, additional_budget=False)


def ask_scope(value):
    return encoded(proposal(value))


def binding(frozen):
    """ActionRequest v2 question_binding contract, not a plugin import in core.

    Producer: user-steps ActionStore.question_binding/scope_digest. State and
    resolution are mutable projections, excluded by that native contract.
    """
    choices = [dict(id=c['id'], label=c['label']) for c in frozen['choices']]
    normalize = lambda text: ' '.join(str(text or '').split()).casefold()
    body = dict(schemaVersion=1, owner=frozen['owner'], requestId=frozen['requestId'],
                revision=frozen['revision'], source=dict(type='action_request'),
                questions=[dict(question=frozen['title'], choices=choices)],
                questionKey=digest(dict(question=normalize(frozen['title']),
                                        choices=[normalize(c['label']) for c in choices])),
                scopeDigest=digest({k: v for k, v in frozen.items()
                                    if k not in ('state', 'resolution', 'createdAt', 'withdrawal')}))
    return dict(questionKey=body['questionKey'], scopeDigest=body['scopeDigest'], digest=digest(body))


def _reason(value, suffix):
    prefix = ('modern_amendment' if value['authority_kind'] == 'modern_failed_native_choice_v1'
              else 'amendment')
    return prefix + '_exact_native_ratification_' + suffix


def _discover(value):
    from hermes_cli.kanban_card_answer_runtime import _profile
    from hermes_cli.install_identity import get_install_id
    profile, home = _profile()
    install = get_install_id()
    if profile != 'default' or not install:
        raise Refused('native_source_install_profile_unavailable')
    namespace = encoded(['install:' + install, profile])
    path = home / 'user-steps/actions.sqlite3'
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.1)) as conn:  # noqa: kanban-lockguard
            conn.execute('PRAGMA query_only=ON')
            rows = conn.execute(
                "SELECT o.id,o.body,p.snapshot,p.request FROM operations o JOIN kanban_projections p "
                "ON p.namespace=o.namespace AND p.session=o.session "
                "WHERE o.namespace=? AND p.board='default' AND p.task=? AND json_valid(o.body) "
                "AND json_valid(p.snapshot) AND json_extract(o.body,'$.requestId')=p.request_id "
                "AND json_extract(p.snapshot,'$.ask.scope')=? LIMIT 2",
                (namespace, TARGET.owner_task, ask_scope(value))).fetchall()
    except (OSError, sqlite3.Error):
        raise Refused(_reason(value, 'missing')) from None
    if len(rows) != 1:
        raise Refused(_reason(value, 'missing'))
    try:
        oid, raw, snapshot, frozen = rows[0]
        op, snap, request = _strict(raw.encode()), _strict(snapshot.encode()), _strict(frozen.encode())
        if snap['ask']['choices'] != _CHOICES or op['binding'] != binding(request) or oid == selection.DECISION:
            raise Refused(_reason(value, 'mismatch'))
        return dict(operation_id=oid, task=TARGET.owner_task, choice_value='ratify_scoped_unknown',
                    fingerprint=digest([op['intent'], op['decision']]), binding=op['binding'])
    except Refused:
        raise
    except (ValueError, TypeError, KeyError, AttributeError):
        raise Refused(_reason(value, 'mismatch')) from None


@contextmanager
def reservation(value):
    selected = selection.validate(value)
    base = selected['authority_kind'] == 'historical_native_choice_v1'
    expected = _BASE if base else _discover(selected)
    with native.reservation(**expected) as evidence:
        if not base:
            snap = evidence['snapshot']
            request = evidence['operation']['intent']['request']
            if (snap['ask'].get('scope') != ask_scope(selected) or snap['ask'].get('choices') != _CHOICES
                    or evidence['operation'].get('binding') != binding(request)):
                raise Refused(_reason(value, 'mismatch'))
        yield evidence
