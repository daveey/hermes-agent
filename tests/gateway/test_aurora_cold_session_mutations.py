"""Cold Aurora metadata and delete controls authorize directly against the remote session row."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gateway.session_contract import SessionRef
from gateway.session_mutations import _authorize_control, mutate_session
from persistence.aurora._backend import CAPABILITIES as AURORA_CAPABILITIES
from persistence.authority.runtime import MutationOutcome
from persistence.core.context import ProfileScope
from persistence.core.errors import AuthorityRefusal


def _make_row(
    session_id: str = "20261203_010203_abcdef",
    *,
    source: str = "desktop",
    user_id: str | None = None,
    chat_id: str | None = None,
    session_key: str | None = None,
    profile_name: str | None = "default",
    runtime_revision: int = 1,
    runtime_generation: int = 0,
):
    return SimpleNamespace(
        session_id=session_id,
        source=source,
        user_id=user_id,
        chat_id=chat_id,
        session_key=session_key,
        profile_name=profile_name,
        runtime_revision=runtime_revision,
        runtime_generation=runtime_generation,
    )


def _make_actor(
    *,
    profile_id: str = "default",
    subject: str = "uid:1000",
    capabilities: frozenset[str] = frozenset({"session:read", "session:control", "session:create"}),
    transport_id: str = "t-1",
):
    return SimpleNamespace(
        profile_id=profile_id,
        subject=subject,
        capabilities=capabilities,
        transport_id=transport_id,
    )


def _make_authority(tmp_path: Path, row, *, remote: bool = True, profile: str = "default", retired: bool = False):
    caps = AURORA_CAPABILITIES if remote else SimpleNamespace(remote=False)
    mutated: list[dict] = []

    def _mutate(epoch, **kwargs):
        mutated.append({"epoch": epoch, **kwargs})
        op = kwargs["command"].operation
        result = {"session_id": kwargs["session_id"], "operation": op, "revision": kwargs["expected_revision"] + 1}
        if op == "delete":
            result["deleted_ids"] = [kwargs["session_id"]]
        return MutationOutcome(result=result, replayed=False, gone=None)

    store = SimpleNamespace(
        capabilities=caps,
        read_only=False,
        scope=ProfileScope(profile_dir=tmp_path, name=profile),
        sessions=SimpleNamespace(
            get=Mock(return_value=row),
            get_model_config_value=Mock(return_value=None),
        ),
        lineage=SimpleNamespace(resolve_resume_target=Mock(side_effect=lambda sid: sid)),
        bindings=SimpleNamespace(
            lineage_owner=Mock(side_effect=lambda sid: sid),
            authorize_history=Mock(return_value=False),
        ),
        runtime=SimpleNamespace(
            has_mutation_receipt=Mock(return_value=False),
            mutate=_mutate,
        ),
        admissions=SimpleNamespace(
            retired_candidates=Mock(return_value=[]),
            drop_retired_candidates=Mock(),
        ),
        state_meta=SimpleNamespace(get=Mock(return_value=None), set=Mock()),
    )

    authority = SimpleNamespace(
        profile_id=profile,
        instance_id="inst-1",
        epoch=7,
        retired=retired,
        sessions={},
        persistence=store,
        runner=SimpleNamespace(session_store=None),
        _require_admission_open=Mock(),
        authorize=Mock(side_effect=AuthorityRefusal("not_found")),
        _schedule=Mock(),
    )
    return authority, store, mutated


def _relational_bindings(tmp_path, *, failure=None, reply=None):
    from hermes_cli.control_plane import ControlPlaneError
    from persistence.aurora._transport import AuroraTransport
    from persistence.aurora.coordination_cp.relational_bindings import RelationalBindings
    from persistence.aurora.coordination_cp.transaction import Owner
    from persistence.aurora.coordination_cp.transport import PhysicalTransport

    owner = Owner('a' * 32, str(tmp_path))
    client = Mock()
    def request(method, path, **kwargs):
        if failure is not None:
            raise failure
        if reply is not None:
            return reply
        if path == '/v1/coordination/runtime/sessions/original-cells/records/conditional/read':
            from persistence.aurora.coordination_cp.typed_legacy_runtime import ENDPOINT, PROVENANCE
            sid = kwargs['body']['session_id']
            row = dict(id=sid, source='cron', started_at='2026-01-01T00:00:00+00:00',
                ended_at=None, coordination_install_id=owner.install_id,
                coordination_profile_home=owner.profile_home,
                metadata=dict(_cp_legacy_projection=dict(version=1, install_id=owner.install_id,
                    provenance=PROVENANCE, representation='typed_legacy')))
            value = dict(representation='typed_legacy', provenance=PROVENANCE,
                exact_originals_available=False, session=row, messages_endpoint=ENDPOINT)
            return dict(not_modified=False, token='fixture', value=value)
        assert method == 'GET' and '/state/session-receipts/' in path
        raise ControlPlaneError('missing', status=404)

    client.request.side_effect = request
    ctx = SimpleNamespace(transport=PhysicalTransport(AuroraTransport(client=client), owner),
                          coordination_owner=owner)
    bindings = RelationalBindings(SimpleNamespace(ensure_open=Mock(), client=SimpleNamespace(owner=owner)), ctx)
    bindings.authorize_history = Mock(return_value=False)
    return bindings


@pytest.mark.parametrize('source', ['desktop', 'cron'])
@pytest.mark.parametrize(
    ("operation", "payload"),
    [
        ("archive", {"archived": True}),
        ("sidebar", {"pinned": True}),
        ("rename", {"title": "Renamed cold chat"}),
        ("delete", {}),
    ],
)
def test_aurora_cold_owner_controls_succeed(tmp_path, operation, payload, source):
    sid = "20261203_041500_deadbeef"
    row = _make_row(sid, source=source, user_id=None, chat_id=None)
    authority, store, mutated = _make_authority(tmp_path, row, remote=True)
    # Exercise the typed receipt adapter: historical cold rows have no creation
    # receipt, unlike newly created canonical local sessions.
    store.bindings = _relational_bindings(tmp_path)
    actor = _make_actor()
    ref = SessionRef("default", sid)
    params = {
        "session_id": sid,
        "request_id": f"req-{operation}",
        "expected_revision": 1,
        "operation": operation,
        "payload": payload,
    }
    if operation == "delete":
        params["expected_generation"] = 0

    result = asyncio.run(mutate_session(authority, actor, ref, params))

    assert result["operation"] == operation
    assert result["session_id"] == sid
    assert len(mutated) == 1
    assert mutated[0]["command"].operation == operation
    authority.authorize.assert_not_called()
    store.bindings.authorize_history.assert_not_called()


@pytest.mark.parametrize('failure_kind', ['permission', 'conflict', 'unavailable', 'envelope', 'json'])
def test_relational_owner_lookup_failure_never_reaches_writer(tmp_path, failure_kind):
    from hermes_cli.control_plane import ControlPlaneError
    from persistence.core.errors import PersistenceError

    sid = 'cron_historical_run'
    authority, store, mutated = _make_authority(tmp_path, _make_row(sid, source='cron'))
    if failure_kind in {'envelope', 'json'}:
        store.bindings = _relational_bindings(tmp_path, reply={} if failure_kind == 'envelope' else {'receipt': '{bad'})
    else:
        status = {'permission': 401, 'conflict': 409, 'unavailable': 503}[failure_kind]
        store.bindings = _relational_bindings(tmp_path, failure=ControlPlaneError('refused', status=status))
    params = {'request_id': 'req-refused', 'expected_revision': 1, 'operation': 'archive', 'payload': {'archived': True}}
    with pytest.raises((PersistenceError, ValueError)):
        asyncio.run(mutate_session(authority, _make_actor(), SessionRef('default', sid), params))
    assert mutated == []


def test_optional_owner_lookup_does_not_authorize_receiptless_restore(tmp_path):
    sid = 'cron_historical_run'
    bindings = _relational_bindings(tmp_path)
    assert bindings.handoff_head(sid) == (None, sid)
    with pytest.raises(AuthorityRefusal, match='storage_unavailable'):
        bindings.relational_local_receipt(sid)


def test_aurora_cold_delete_allows_missing_row_for_receipt_replay(tmp_path):
    sid = "20261203_041500_deleted"
    authority, _store, _mutated = _make_authority(tmp_path, row=None, remote=True)
    actor = _make_actor()
    ref = SessionRef("default", sid)
    params = {
        "session_id": sid,
        "request_id": "req-del-replay",
        "expected_revision": 2,
        "expected_generation": 0,
        "operation": "delete",
        "payload": {},
    }

    assert _authorize_control(authority, actor, ref, params) is False


@pytest.mark.parametrize("operation", ["archive", "sidebar", "rename"])
def test_aurora_cold_metadata_refuses_missing_row(tmp_path, operation):
    sid = "20261203_041500_missing"
    authority, _store, _mutated = _make_authority(tmp_path, row=None, remote=True)
    actor = _make_actor()
    ref = SessionRef("default", sid)
    params = {"session_id": sid, "request_id": "req-miss", "expected_revision": 1, "operation": operation, "payload": {}}

    with pytest.raises(AuthorityRefusal) as exc:
        _authorize_control(authority, actor, ref, params)
    assert exc.value.reason == "not_found"


def test_aurora_cold_refuses_wrong_profile(tmp_path):
    sid = "20261203_041500_otherprof"
    row = _make_row(sid, profile_name="work")
    authority, _store, _mutated = _make_authority(tmp_path, row, remote=True, profile="default")
    actor = _make_actor(profile_id="default")
    ref = SessionRef("default", sid)
    params = {"session_id": sid, "request_id": "req-prof", "expected_revision": 1, "operation": "archive", "payload": {"archived": True}}

    with pytest.raises(AuthorityRefusal) as exc:
        _authorize_control(authority, actor, ref, params)
    assert exc.value.reason == "profile_mismatch"


def test_aurora_cold_refuses_foreign_local_owner(tmp_path):
    sid = "20261203_041500_foreign"
    row = _make_row(sid, source="desktop", user_id="uid:999999")
    authority, _store, _mutated = _make_authority(tmp_path, row, remote=True)
    actor = _make_actor(subject="uid:1000", capabilities=frozenset({"session:read", "session:control"}))
    ref = SessionRef("default", sid)
    params = {"session_id": sid, "request_id": "req-foreign", "expected_revision": 1, "operation": "archive", "payload": {"archived": True}}

    with pytest.raises(AuthorityRefusal) as exc:
        _authorize_control(authority, actor, ref, params)
    assert exc.value.reason == "permission_denied"


def test_aurora_cold_allows_operator_legacy_nous_and_messaging_rows(tmp_path):
    sid = "20261203_041500_ok"
    ref = SessionRef("default", sid)
    params = {"session_id": sid, "request_id": "req-ok", "expected_revision": 1, "operation": "archive", "payload": {"archived": True}}

    # Operator overrides foreign local owner
    auth_op, _, _ = _make_authority(tmp_path, _make_row(sid, source="desktop", user_id="uid:999999"), remote=True)
    op_actor = _make_actor(subject="uid:1000", capabilities=frozenset({"session:read", "session:control", "session:operator"}))
    assert _authorize_control(auth_op, op_actor, ref, params) is False

    # Legacy desktop nous: account label
    auth_nous, _, _ = _make_authority(tmp_path, _make_row(sid, source="desktop", user_id="nous:alice"), remote=True)
    assert _authorize_control(auth_nous, _make_actor(subject="uid:1000"), ref, params) is False

    # Messaging row with platform user_id
    auth_tg, _, _ = _make_authority(tmp_path, _make_row(sid, source="telegram", user_id="999999"), remote=True)
    assert _authorize_control(auth_tg, _make_actor(subject="uid:1000"), ref, params) is False


def test_aurora_cold_enforces_read_capability_and_serving(tmp_path):
    sid = "20261203_041500_caps"
    row = _make_row(sid, source="desktop")
    ref = SessionRef("default", sid)
    params = {"session_id": sid, "request_id": "req-caps", "expected_revision": 1, "operation": "archive", "payload": {"archived": True}}

    authority, _, _ = _make_authority(tmp_path, row, remote=True)
    no_read = _make_actor(capabilities=frozenset({"session:control"}))
    with pytest.raises(AuthorityRefusal) as exc:
        _authorize_control(authority, no_read, ref, params)
    assert exc.value.reason == "permission_denied"

    retired_auth, _, _ = _make_authority(tmp_path, row, remote=True, retired=True)
    with pytest.raises(AuthorityRefusal) as exc2:
        _authorize_control(retired_auth, _make_actor(), ref, params)
    assert exc2.value.reason == "runtime_retired"


def test_non_remote_store_keeps_standard_authorization_path(tmp_path):
    sid = "20261203_041500_sqlite"
    row = _make_row(sid, source="desktop")
    authority, store, _ = _make_authority(tmp_path, row, remote=False)
    actor = _make_actor()
    ref = SessionRef("default", sid)
    params = {"session_id": sid, "request_id": "req-sql", "expected_revision": 1, "operation": "archive", "payload": {"archived": True}}

    with pytest.raises(AuthorityRefusal) as exc:
        _authorize_control(authority, actor, ref, params)
    assert exc.value.reason == "not_found"
    store.bindings.authorize_history.assert_called_once()
    authority.authorize.assert_called_once()
