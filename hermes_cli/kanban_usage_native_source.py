"""Reserved SELECT-only native custom-choice evidence for usage disposition. [daveey]

Private adapter for the reviewed disposition writer, not an approval command.
Expected coordinates MUST come from its validated fixed policy, never CLI flags.
Acquisition order: this native reservation, board writer, board COMMIT, close.
No native initialization, schema/journal changes, DML, or stale-snapshot fallback.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import re
import sqlite3

from hermes_cli.kanban_selfwork_local_source import digest
from hermes_cli.kanban_selfwork_exception import Refused, _strict


class Withdrawn(Refused):
    """Validated identical native evidence, now withdrawn; never write authority."""

    def __init__(self, binding_sha256):
        super().__init__('native_request_revision_changed')
        self.binding_sha256 = binding_sha256


class Evidence(dict):
    """Keep the reservation alive and recheck file identity immediately before commit."""

    def __init__(self, value, conn, path, identity):
        super().__init__(value)
        self._conn, self._path, self._identity = conn, path, identity

    def validate_identity(self):
        try:
            stat = self._path.stat()
            if (not self._conn.in_transaction or (stat.st_dev, stat.st_ino) != self._identity):
                raise Refused('native_source_identity_changed')
            self._conn.execute('SELECT 1').fetchone()
        except (OSError, sqlite3.Error):
            raise Refused('native_source_identity_changed') from None


def _open(path):
    conn = None
    try:
        stat = path.stat()
        conn = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=0.1)  # noqa: kanban-lockguard
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('PRAGMA query_only=ON')
        if conn.execute('PRAGMA journal_mode').fetchone()[0].lower() not in ('wal', 'delete'):
            raise Refused('native_source_journal_unsupported')
        return conn, (stat.st_dev, stat.st_ino)
    except (OSError, sqlite3.Error, Refused):
        if conn is not None:
            conn.close()
        raise


@contextmanager
def reservation(*, operation_id, task, choice_value, fingerprint, binding):
    """Runtime-derived source only; yielded evidence remains reserved until scope exit.

    The board issuer must call validate_identity just before COMMIT. An exception
    after a board commit does not undo that commit: recover by exact event readback.
    This API itself never issues a disposition or touches a board database.
    """
    from hermes_cli.kanban_card_answer_runtime import _profile
    from hermes_cli.install_identity import get_install_id
    if not isinstance(operation_id, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,200}', operation_id):
        raise Refused('native_operation_id_invalid')
    profile, home = _profile()
    install = get_install_id()
    if profile != 'default' or not install:
        raise Refused('native_source_install_profile_unavailable')
    path = home / 'user-steps/actions.sqlite3'
    conn = None
    try:
        conn, identity = _open(path)
        namespace = json.dumps(['install:' + install, profile], separators=(',', ':'), ensure_ascii=False)
        value = _read(conn, namespace, operation_id, profile, install, task, choice_value, fingerprint, binding)
        evidence = Evidence(value, conn, path, identity)
        evidence.validate_identity()
    except (OSError, sqlite3.OperationalError):
        if conn is not None:
            conn.close()
        raise Refused('native_authority_reservation_unavailable') from None
    except Refused:
        if conn is not None:
            conn.close()
        raise
    except (sqlite3.DatabaseError, KeyError, TypeError, ValueError, AttributeError, IndexError, UnicodeError):
        if conn is not None:
            conn.close()
        raise Refused('native_source_malformed') from None
    try:
        yield evidence
    finally:
        conn.close()  # ROLLBACK releases the writer reservation; no source writes occurred.


def _one(conn, sql, args, code):
    rows = conn.execute(sql, args).fetchall()
    if len(rows) != 1:
        raise Refused(code)
    return rows[0]


def _read(conn, namespace, oid, profile, install, task, choice_value, fingerprint, binding):
    row = _one(conn, 'SELECT * FROM operations WHERE namespace=? AND id=?',
               (namespace, oid), 'native_operation_missing_or_ambiguous')
    op = _strict(row['body'].encode())
    owner = dict(gatewayId='install:' + install, profile=profile, storedSessionId=row['session'])
    if (op.get('owner') != owner or op.get('operationId') != oid or not row['session']
            or not isinstance(op.get('recordedAt'), str) or not op['recordedAt']
            or op.get('dispatchState') != 'delivered' or op.get('retired') or op.get('provenance')):
        raise Refused('native_operation_mismatch')
    projection = _one(conn, 'SELECT * FROM kanban_projections WHERE namespace=? AND session=? AND request_id=?',
                      (namespace, row['session'], op['requestId']), 'native_projection_missing_or_ambiguous')
    frozen = _strict(projection['request'].encode())
    snapshot = _strict(projection['snapshot'].encode())
    if (projection['board'] != 'default' or projection['task'] != task or snapshot.get('task') != task
            or snapshot.get('session') != row['session'] or type(snapshot.get('generation')) is not int
            or not isinstance(snapshot.get('ask'), dict) or 'remote' in snapshot):
        raise Refused('native_projection_target_mismatch')
    intent, decision = op['intent'], op['decision']
    if (frozen.get('kind') != 'choice' or frozen.get('owner') != owner or intent.get('request') != frozen
            or type(frozen.get('revision')) is not int or frozen['revision'] < 1
            or type(op.get('revision')) is not int or type(decision.get('expectedRevision')) is not int
            or op['revision'] != frozen['revision'] or decision['expectedRevision'] != frozen['revision']
            or op['requestId'] != frozen.get('requestId') or decision.get('requestId') != frozen['requestId']
            or intent.get('effect') != 'answer' or intent.get('executionAuthorized') is not False
            or intent.get('permissionGrants') != [] or not op.get('idempotencyKey')
            or op['idempotencyKey'] != decision.get('idempotencyKey')):
        raise Refused('native_operation_intent_mismatch')
    _choice(frozen, snapshot, intent, decision, choice_value)
    if (digest([intent, decision]) != fingerprint or op.get('binding') != binding
            or not isinstance(binding, dict) or set(binding) != {'digest', 'questionKey', 'scopeDigest'}
            or not all(isinstance(v, str) and v for v in binding.values())):
        raise Refused('native_operation_binding_mismatch')
    receipt = dict(destination='kanban_ask', board='default', task=task, operationId=oid, value=choice_value,
                   executionStarted=False, fingerprint=fingerprint)
    if op.get('receipt') != receipt:
        raise Refused('native_operation_receipt_mismatch')
    immutable = {k: op.get(k) for k in ('operationId', 'owner', 'requestId', 'revision', 'idempotencyKey',
                                       'decision', 'recordedAt', 'intent', 'provenance', 'binding')}
    evidence = dict(operation=op, snapshot=snapshot, receipt=receipt,
                binding_sha256=digest(dict(operation=immutable, projection=dict(projection))),
                source=dict(install=install, profile=profile, session=row['session'],
                            requestId=op['requestId'], revision=op['revision']))
    if _current(conn, namespace, row['session'], op, frozen):
        raise Withdrawn(evidence['binding_sha256'])
    return evidence


def _choice(frozen, snapshot, intent, decision, value):
    choices = frozen.get('choices')
    asks = snapshot['ask'].get('choices')
    if (not isinstance(choices, list) or not choices or not isinstance(asks, list)
            or len(choices) != len(asks)):
        raise Refused('native_choice_mapping_mismatch')
    selected = None
    for index, (choice, ask) in enumerate(zip(choices, asks)):
        if (not isinstance(choice, dict) or not isinstance(ask, dict)
                or choice != dict(effect='answer', id=f'card-{index}', label=ask.get('label'))
                or not isinstance(ask.get('label'), str) or not ask['label']
                or not isinstance(ask.get('value'), str) or not ask['value']):
            raise Refused('native_choice_mapping_mismatch')
        if choice['id'] == decision.get('choiceId'):
            selected = ask
    if (selected is None or selected['value'] != value or intent.get('revisionText') != selected['label']
            or decision.get('revisionText') != selected['label']):
        raise Refused('native_choice_mismatch')


def _current(conn, namespace, session, op, frozen):
    current = _one(conn, 'SELECT * FROM requests WHERE namespace=? AND session=? AND id=?',
                   (namespace, session, op['requestId']), 'native_request_missing_or_ambiguous')
    revision = _one(conn, 'SELECT body FROM revisions WHERE namespace=? AND id=? AND revision=?',
                    (namespace, op['requestId'], op['revision']), 'native_revision_missing_or_ambiguous')
    resolution = dict(choiceId=op['decision']['choiceId'], operationId=op['operationId'],
                      revision=op['revision'], recordedAt=op['recordedAt'])
    if (current['revision'] != op['revision']
            or _strict((current['resolution'] or 'null').encode()) != resolution
            or _strict(revision[0].encode()) != frozen):
        raise Refused('native_request_revision_changed')
    return current['state'] == 'withdrawn'
